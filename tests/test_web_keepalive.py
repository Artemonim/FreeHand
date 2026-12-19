"""Real server API and Chrome coverage for manual and automatic prompt-cache keep-alive."""
from __future__ import annotations

import json
import socket
import ssl
import threading

import pytest

from browser_ui import click, key, review_screenshots
from fake_providers import FakeAnthropic, FakeChat, text as anthropic_text, tool_use
from fakes import FakeResponses, TEST_PRICING, call, say
from freehand import session
from freehand.runtime import auth, prompt_cache, providers
from repl_driver import wait_until
from test_cache_probe import OPENROUTER, VirtualClock
from test_keepalive import (ANTHROPIC_USAGE, CHAT_USAGE, RESPONSES_USAGE, SocketBarrier, assert_wire_prefix, canonical)
import test_subagent as delegation
import test_web_e2e as e2e
import test_workbench as wb
from test_web_workbench import start


client = wb.client
chrome_page = e2e.chrome_page
relay = delegation.relay
relay_gate = delegation.relay_gate
ENV = "FREEHAND_KEEPALIVE_TEST_KEY"


class SessionEvents:
    def __init__(self, controller):
        self.condition = threading.Condition()
        self.events = []
        controller.listeners.append(self.emit)

    def emit(self, event):
        with self.condition:
            self.events.append(event)
            self.condition.notify_all()

    def mark(self):
        with self.condition:
            return len(self.events)

    def wait(self, kind, *, after=0, predicate=None):
        with self.condition:
            def match():
                return next((event for event in reversed(self.events[after:]) if event.get("type") == kind
                             and (predicate is None or predicate(event))), None)
            assert self.condition.wait_for(lambda: match() is not None, timeout=15), (kind, self.events[after:])
            return match()


def configure(client, srv, clock, *, provider=providers.RESPONSES, model="gpt-6.1-sol", pricing=TEST_PRICING,
              options=None, profile=None, env_name=ENV, api_base=None):
    for key_name, value in [("provider", provider), ("model", model), ("api_base", api_base or srv.url),
                            ("auth", "api_key"),
                            ("api_key_env", env_name), ("reasoning_effort", "low"), ("pricing_per_token", pricing)]:
        session.save_setting(key_name, value)
    selected_profile = {"manual_ttl_s": 100, "sliding": True, "keepalive_max_tokens": 1,
                        "keepalive_effort": "minimal", "keepalive_effort_level": "low", "avg_latency_s": 0}
    selected_profile.update(profile or {})
    selected_options = {"min_context_tokens": 1000, "idle_max_duration_s": None, "idle_max_pings": 20}
    selected_options.update(options or {})
    session.save_setting("prompt_cache", {"profiles": {model: selected_profile}, "keepalive": selected_options})
    session.set_trust(client.hub.cwd, True)
    auth.Store().set_api_key(env_name, "fixture-old-key")
    sid = wb.create(client)
    controller = client.hub.controller(sid)
    config_path = controller.dir / "config.json"
    config = json.loads(config_path.read_text())
    config["pricing_per_token"] = pricing
    config_path.write_text(json.dumps(config, indent=1) + "\n")
    controller.agent.cfg["pricing_per_token"] = pricing
    controller.agent.keepalive.clock = clock
    events = SessionEvents(controller)
    return sid, controller, events


def complete_turn(client, events, sid, text):
    after = events.mark()
    assert client.request(f"/api/sessions/{sid}/message", {"text": text}) == (200, {"result": "started"})
    ended = events.wait("turn_end", after=after)
    assert ended["status"] == "replied", ended
    return events.wait("idle", after=after)["state"]


def warm(client, sid, turn, action="start"):
    return client.request(f"/api/sessions/{sid}/keepalive", {"turn": turn, "action": action})


def stop_if_active(client, controller, sid):
    state = controller.agent.keepalive.state()
    if state["active"] and state.get("turn"):
        warm(client, sid, state["turn"], "stop")


def close_keepalive(controller, clock):
    controller.agent.keepalive.close()
    clock.advance(0)


def wait_ping(events, count, *, after=0, active=None):
    def done(event):
        state = event["keepalive"]
        return (state.get("pings") == count and not state.get("in_flight")
                and (active is None or state["active"] is active))
    return events.wait("keepalive", after=after, predicate=done)["keepalive"]


def hold_response(gate, message, started=None):
    def respond(_body):
        if started is not None:
            started.set()
        assert gate.wait(20)
        return [say(message)]

    return respond


def test_idle_api_is_manual_current_turn_only_and_has_an_independent_ledger(client):
    srv = FakeResponses([[say("real answer")], [say("discard this ping")]], usage=RESPONSES_USAGE)
    clock = VirtualClock(paused=True)
    sid, controller, events = configure(client, srv, clock)
    try:
        state = complete_turn(client, events, sid, "hello")
        assert state["keepalive"]["eligible"] is True and state["keepalive"]["active"] is False
        assert len(srv.requests) == 1
        clock.advance(40)
        assert len(srv.requests) == 1, "idle keep-alive must never start automatically"
        turn = state["keepalive"]["turn"]
        stale = warm(client, sid, "0" * 32)
        assert stale[0] == 409 and stale[1]["code"] == "keepalive_stale_turn"
        before = (controller.dir / "transcript.json").read_bytes()
        meta_before = (controller.dir / ".state" / "meta.json").read_bytes()
        status, started = warm(client, sid, turn)
        assert status == 200 and started["keepalive"]["active"] is True
        assert started["keepalive"]["next_in_s"] == 40
        ping = client.request("/api/ping")[1]
        assert ping["warming"] is True and ping["busy"] is False
        after = events.mark()
        clock.advance(40)
        state = wait_ping(events, 1, after=after, active=True)
        assert len(srv.requests) == 2
        suffix = assert_wire_prefix(srv.requests[0], srv.requests[1], providers.RESPONSES)
        assert suffix[-1] == {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "."}]}
        assert (controller.dir / "transcript.json").read_bytes() == before
        assert (controller.dir / ".state" / "meta.json").read_bytes() == meta_before
        assert controller.agent.meta["input_tokens"] == 1000
        assert state["totals"]["input_tokens"] == 1000 and state["totals"]["pings"] == 1
        assert state["totals"]["cost_usd"] == pytest.approx(0.00195)
        assert state["budget_usd"] == pytest.approx(0.8 * 1000 * (1e-5 - 1e-6))
        rows = [json.loads(line) for line in (controller.dir / "log" / "journal.jsonl").read_text().splitlines()]
        row = next(row for row in rows if row.get("kind") == "keepalive" and row.get("dispatched"))
        assert row["mode"] == "idle" and row["completed_turn"] == turn and row["ping"] == 1
        assert row["cost_source"] == "estimated" and row["cost_usd"] == pytest.approx(0.00195)
        status, stopped = warm(client, sid, turn, "stop")
        assert status == 200 and stopped["keepalive"]["active"] is False
        assert client.request("/api/ping")[1]["warming"] is False
        clock.advance(1000)
        assert len(srv.requests) == 2
    finally:
        stop_if_active(client, controller, sid)
        close_keepalive(controller, clock)
        srv.close()


def test_idle_warming_keeps_daemon_alive_without_subscribers(client):
    """The idle shutdown clock must pause for warming even after every browser has disconnected."""
    srv = FakeResponses([[say("Ready to keep warm")]], usage=RESPONSES_USAGE)
    clock = VirtualClock(paused=True)
    sid, controller, events = configure(client, srv, clock)
    try:
        turn = complete_turn(client, events, sid, "Prepare background warming")["keepalive"]["turn"]
        controller.listeners.remove(events.emit)
        status, started = warm(client, sid, turn)
        assert status == 200 and started["keepalive"]["active"]
        client.hub.active -= 60
        assert client.hub.idle_for() == 0.0

        status, stopped = warm(client, sid, turn, "stop")
        assert status == 200 and not stopped["keepalive"]["active"]
        client.hub.active -= 60
        assert client.hub.idle_for() >= 60
    finally:
        stop_if_active(client, controller, sid)
        close_keepalive(controller, clock)
        srv.close()


@pytest.mark.parametrize("resolution", ["completion", "stop"])
def test_background_resolution_preserves_warming_of_the_parent_reply(client, relay, relay_gate, resolution):
    """A child's journal update or Stop after the reply must leave the same cache prefix warm."""
    models = {"review": {"provider": "Pi", "model": "test/review"}}
    session.save_setting("subagent", delegation.relay_config(relay.script, models, audit="off"))
    srv = FakeResponses([
        [call("subagent", 1, description="Background review", prompt="Read later", model="review", background=True)],
        [say("Warmable parent reply")],
        [say("Discard this ping")],
    ], usage=RESPONSES_USAGE)
    clock = VirtualClock(paused=True)
    sid, controller, events = configure(client, srv, clock, options={"auto_tools": False})
    try:
        state = complete_turn(client, events, sid, "Send an eligible reply with background work")
        child = relay_gate.next()
        job, = state["background_jobs"]
        turn = state["keepalive"]["turn"]
        status, started = warm(client, sid, turn)
        assert status == 200 and started["keepalive"]["active"]
        after = events.mark()
        if resolution == "stop":
            assert client.request(f"/api/sessions/{sid}/interrupt", {"target": "turn"}) == (200, {"ok": True})
        else:
            relay_gate.release(child["pid"])
        done = events.wait("subagent_job", after=after, predicate=lambda event: event["state"] == "terminal")
        assert done["job_id"] == job["job_id"] and done["status"] == ("cancelled" if resolution == "stop" else "ok")
        size = (controller.dir / "log" / "journal.jsonl").stat().st_size
        wait_until(lambda: controller.journal_size >= size, what="the controller to account for the child journal")
        clock.advance(started["keepalive"]["next_in_s"])
        warmed = wait_ping(events, 1, after=after, active=True)
        assert warmed["turn"] == turn and len(srv.requests) == 3
        assert_wire_prefix(srv.requests[1], srv.requests[2], providers.RESPONSES)
    finally:
        stop_if_active(client, controller, sid)
        close_keepalive(controller, clock)
        srv.close()


def test_openrouter_neon_idle_keepalive_keeps_the_authenticated_prefix(client, monkeypatch):
    model = "google/gemini-4-neon"
    env_name = "OPENROUTER_API_KEY"
    reasoning = [{"index": 0, "type": "reasoning.text", "text": "fixture reasoning"}]
    ping_cost = 0.00042
    srv = FakeChat([{"content": "first", "reasoning_details": reasoning}, {"content": "ping"}],
                   usage={**CHAT_USAGE, "cost": ping_cost})
    connect = socket.create_connection

    # * The configured host still selects OpenRouter's wire format; the test replaces only its network and TLS.
    def loopback(address, *args, **kwargs):
        if address == ("openrouter.ai", 443):
            address = srv.httpd.server_address
        assert address[0] == "127.0.0.1", f"unexpected external destination {address[0]}"
        return connect(address, *args, **kwargs)

    def unwrap(_context, sock, *, server_hostname, **_kwargs):
        assert server_hostname == "openrouter.ai"
        return sock

    monkeypatch.setattr(socket, "create_connection", loopback)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", unwrap)
    monkeypatch.setenv("no_proxy", "127.0.0.1,openrouter.ai")
    monkeypatch.delenv(env_name, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-openai-key")
    session.save_setting("request_extra", {"service_tier": "flex"})
    clock = VirtualClock(paused=True)
    sid, controller, events = configure(client, srv, clock, provider=providers.CHAT, model=model, pricing=None,
                                        env_name=env_name, api_base=OPENROUTER)
    try:
        state = complete_turn(client, events, sid, "first prompt")
        transcript_path = controller.dir / "transcript.json"
        meta_path = controller.dir / ".state" / "meta.json"
        transcript_before, meta_before = transcript_path.read_bytes(), meta_path.read_bytes()
        assert warm(client, sid, state["keepalive"]["turn"])[0] == 200
        assert clock.waiting.wait(5), "keep-alive did not schedule a ping"
        after = events.mark()
        clock.advance(80)
        observed = wait_ping(events, 1, after=after, active=True)

        assert srv.paths == ["/api/v1/chat/completions"] * 2
        assert [headers.get("authorization") for headers in srv.headers] == ["Bearer fixture-old-key"] * 2
        original, ping = srv.requests
        assert original["model"] == model and original["service_tier"] == "flex"
        assert original["reasoning"] == {"effort": "low"}
        assert ping["max_tokens"] == 1
        suffix = assert_wire_prefix(original, ping, providers.CHAT)
        assert suffix[-2]["reasoning_details"] == reasoning
        assert observed["totals"]["cached_tokens"] == 900
        assert observed["totals"]["reported_usd"] == pytest.approx(ping_cost)
        assert transcript_path.read_bytes() == transcript_before and meta_path.read_bytes() == meta_before
    finally:
        stop_if_active(client, controller, sid)
        close_keepalive(controller, clock)
        srv.close()


@pytest.mark.parametrize("action", ["message", "model", "effort", "compaction", "rewind", "close"])
def test_idle_warming_stops_on_input_route_and_session_lifecycle(client, action):
    srv = FakeResponses([[say("first")], [say("next real answer")]], usage=RESPONSES_USAGE)
    clock = VirtualClock(paused=True)
    sid, controller, events = configure(client, srv, clock)
    try:
        state = complete_turn(client, events, sid, "first")
        turn = state["keepalive"]["turn"]
        assert warm(client, sid, turn)[0] == 200
        if action == "message":
            state = complete_turn(client, events, sid, "next")
            assert state["keepalive"]["active"] is False
            expected_requests = 2
        else:
            routes = {
                "model": (f"/api/sessions/{sid}/config", {"key": "model", "value": "gpt-6-astra"}),
                "effort": (f"/api/sessions/{sid}/config", {"key": "reasoning_effort", "value": "high"}),
                "compaction": (f"/api/sessions/{sid}/config", {"key": "compaction", "value": None}),
                "rewind": (f"/api/sessions/{sid}/rewind", {"n": 0, "what": "conversation"}),
                "close": (f"/api/sessions/{sid}/delete", {}),
            }
            path, body = routes[action]
            assert client.request(path, body)[0] == 200
            assert controller.agent.keepalive.state()["active"] is False
            expected_requests = 1
        clock.advance(1000)
        assert len(srv.requests) == expected_requests
    finally:
        stop_if_active(client, controller, sid)
        close_keepalive(controller, clock)
        srv.close()


def test_external_transcript_edit_blocks_a_due_idle_dispatch(client):
    srv = FakeResponses([[say("first")], [say("must not be sent")]], usage=RESPONSES_USAGE)
    clock = VirtualClock(paused=True)
    sid, controller, events = configure(client, srv, clock)
    try:
        state = complete_turn(client, events, sid, "first")
        turn = state["keepalive"]["turn"]
        assert warm(client, sid, turn)[0] == 200
        with (controller.dir / "transcript.json").open("ab") as transcript_file:
            transcript_file.write(b"\n")
        after = events.mark()
        clock.advance(80)
        state = wait_ping(events, 0, after=after, active=False)
        assert len(srv.requests) == 1
        assert warm(client, sid, turn)[1]["code"] == "keepalive_stale_turn"
        assert state["active"] is False
    finally:
        stop_if_active(client, controller, sid)
        close_keepalive(controller, clock)
        srv.close()


@pytest.mark.parametrize(
    "operation", ["remove", "rotate", "login_rotate", "connection_remove", "connection_rotate", "logout"])
def test_saved_key_removal_rotation_and_logout_revoke_idle_http(client, operation):
    """A completed turn must not keep authenticating billable pings with a stale saved credential."""
    srv = FakeResponses([[say("first")], [say("stale ping")]], usage=RESPONSES_USAGE)
    clock = VirtualClock(paused=True)
    env_name = "OPENAI_API_KEY" if operation in ("logout", "login_rotate") else ENV
    sid, controller, events = configure(client, srv, clock, env_name=env_name)
    try:
        state = complete_turn(client, events, sid, "first")
        turn = state["keepalive"]["turn"]
        assert warm(client, sid, turn)[0] == 200
        if operation == "logout":
            status, _ = client.request("/api/logout", {"service": "openai"})
        elif operation == "login_rotate":
            status, _ = client.request("/api/login", {"service": "openai", "key": "fixture-new-key"})
        elif operation.startswith("connection_"):
            config = {"provider": providers.RESPONSES, "api_base": srv.url, "model": "gpt-6.1-sol",
                      "auth": "api_key", "api_key_env": env_name}
            change = {"key": "fixture-new-key"} if operation == "connection_rotate" else {"remove_key": True}
            status, _ = client.request("/api/workbench/connection",
                                       {"id": "current", "name": "Current", "config": config, **change})
        else:
            status, _ = client.request("/api/workbench/endpoint-key",
                                       {"name": env_name, "key": "fixture-new-key" if operation == "rotate" else None})
        assert status == 200
        after = events.mark()
        clock.advance(80)
        events.wait("keepalive", after=after,
                    predicate=lambda event: (not event["keepalive"]["active"]
                                             or event["keepalive"].get("pings", 0) == 1))
        if len(srv.requests) > 1:
            assert srv.headers[1].get("Authorization") != "Bearer fixture-old-key", (
                f"{operation} dispatched a request with the stale saved key")
        assert len(srv.requests) == 1, f"{operation} must stop idle keep-alive before another paid request"
        assert controller.agent.keepalive.state()["active"] is False
    finally:
        stop_if_active(client, controller, sid)
        close_keepalive(controller, clock)
        srv.close()


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.ANTHROPIC])
def test_idle_cancellation_during_connect_never_writes_provider_bytes(client, monkeypatch, provider):
    """Cancellation after connect starts but before the first write must leave the HTTP server without a request."""
    if provider == providers.RESPONSES:
        srv = FakeResponses([[say("first")], [say("must not be sent")]], usage=RESPONSES_USAGE)
        model = "gpt-6.1-sol"
    else:
        srv = FakeAnthropic([[anthropic_text("first")], [anthropic_text("must not be sent")]], usage=ANTHROPIC_USAGE)
        model = "claude-sonnet-5-5"
    clock = VirtualClock(paused=True)
    sid, controller, events = configure(client, srv, clock, provider=provider, model=model)
    entered, release = threading.Event(), threading.Event()
    try:
        state = complete_turn(client, events, sid, "first")
        before_threads = set(threading.enumerate())
        assert warm(client, sid, state["keepalive"]["turn"])[0] == 200
        if provider == providers.RESPONSES:
            import socket
            original = socket.create_connection
        else:
            from httpcore2._backends.sync import SyncBackend
            original = SyncBackend.connect_tcp

        def gated(*args, **kwargs):
            entered.set()
            assert release.wait(10), "the test did not release the external network boundary"
            return original(*args, **kwargs)

        if provider == providers.RESPONSES:
            monkeypatch.setattr(socket, "create_connection", gated)
        else:
            monkeypatch.setattr(SyncBackend, "connect_tcp", gated)
        clock.advance(80)
        assert entered.wait(10), "keep-alive did not reach the real provider connect path"
        worker = next(thread for thread in set(threading.enumerate()) - before_threads
                      if thread.name == "freehand-keepalive")
        controller.close()
        release.set()
        worker.join(timeout=10)
        assert not worker.is_alive()
        assert len(srv.requests) == 1, "a cancelled connection wrote an HTTP request"
        rows = [json.loads(line) for line in (controller.dir / "log" / "journal.jsonl").read_text().splitlines()]
        assert not [row for row in rows if row.get("kind") == "keepalive" and row.get("dispatched")]
    finally:
        release.set()
        close_keepalive(controller, clock)
        srv.close()


@pytest.mark.parametrize("case", ["duration", "ping_count"])
def test_unknown_prices_use_the_deterministic_idle_fallback_limits(client, case):
    srv = FakeResponses([[say("first")], [say("one")], [say("two")], [say("extra")]], usage=RESPONSES_USAGE)
    clock = VirtualClock(paused=True)
    options = {"idle_max_duration_s": 150, "idle_max_pings": 10} if case == "duration" else {
        "idle_max_duration_s": None, "idle_max_pings": 2}
    sid, controller, events = configure(client, srv, clock, model="unknown-price-model", pricing=None, options=options)
    try:
        state = complete_turn(client, events, sid, "first")
        assert warm(client, sid, state["keepalive"]["turn"])[0] == 200
        after = events.mark()
        clock.advance(80)
        state = wait_ping(events, 1, after=after)
        assert state["budget_usd"] is None and state["unknown_pings"] == 1 and state["cost_usd"] is None
        if case == "duration":
            turn = state["turn"]
            assert warm(client, sid, turn, "stop")[0] == 200
            status, restarted = warm(client, sid, turn)
            assert status == 200 and restarted["keepalive"]["auto_stop_in_s"] == 70
            after = events.mark()
            clock.advance(70)
            state = wait_ping(events, 1, after=after, active=False)
            assert state["reason"] == "duration_limit"
            expected = 2
        else:
            after = events.mark()
            clock.advance(80)
            state = wait_ping(events, 2, after=after, active=False)
            assert state["reason"] == "ping_limit" and state["unknown_pings"] == 2
            expected = 3
        clock.advance(1000)
        assert len(srv.requests) == expected
    finally:
        stop_if_active(client, controller, sid)
        close_keepalive(controller, clock)
        srv.close()


def test_known_price_idle_stops_at_eighty_percent_of_one_cache_miss_without_an_extra_send(client):
    rates = {"input": 0.0012, "cached_input": 0.0001, "cache_write": 0.0012, "output": 0, "request": 0}
    srv = FakeResponses([[say("first")]] + [[say("ping")] for _ in range(4)], usage=RESPONSES_USAGE)
    clock = VirtualClock(paused=True)
    sid, controller, events = configure(client, srv, clock, pricing=rates, options={"idle_max_pings": 20})
    try:
        state = complete_turn(client, events, sid, "first")
        assert warm(client, sid, state["keepalive"]["turn"])[0] == 200
        for number in range(1, 5):
            after = events.mark()
            clock.advance(80)
            state = wait_ping(events, number, after=after)
        assert state["active"] is False and state["reason"] == "cost_limit", state
        assert state["budget_usd"] == pytest.approx(0.88)
        assert state["cost_usd"] == pytest.approx(0.84)
        assert controller.agent.meta["input_tokens"] == 1000
        assert state["totals"]["input_tokens"] == 4000
        clock.advance(1000)
        assert len(srv.requests) == 5
    finally:
        stop_if_active(client, controller, sid)
        close_keepalive(controller, clock)
        srv.close()


def test_short_idle_horizon_against_long_ttl_stops_without_a_send(client):
    srv = FakeResponses([[say("first")], [say("must not be sent")]], usage=RESPONSES_USAGE)
    clock = VirtualClock(paused=True)
    sid, controller, events = configure(client, srv, clock,
                                        profile={"manual_ttl_s": 1000}, options={"idle_max_duration_s": 20})
    try:
        state = complete_turn(client, events, sid, "first")
        status, started = warm(client, sid, state["keepalive"]["turn"])
        assert status == 200 and started["keepalive"]["next_in_s"] is None
        assert started["keepalive"]["auto_stop_in_s"] == 20
        after = events.mark()
        clock.advance(20)
        state = wait_ping(events, 0, after=after, active=False)
        assert state["reason"] == "duration_limit" and state["pings"] == 0
        assert len(srv.requests) == 1
        rows = [json.loads(line) for line in (controller.dir / "log" / "journal.jsonl").read_text().splitlines()]
        assert not [row for row in rows if row.get("kind") == "keepalive" and row.get("dispatched")]
    finally:
        stop_if_active(client, controller, sid)
        close_keepalive(controller, clock)
        srv.close()


@pytest.mark.parametrize("case", ["no_ttl", "fixed", "below_threshold"])
def test_idle_api_rejects_ineligible_turns_without_a_ping(client, case):
    srv = FakeResponses([[say("first")], [say("must not be sent")]], usage=RESPONSES_USAGE)
    clock = VirtualClock(paused=True)
    profile = {"manual_ttl_s": None} if case == "no_ttl" else {"sliding": False} if case == "fixed" else {}
    options = {"min_context_tokens": 1001} if case == "below_threshold" else None
    sid, controller, events = configure(client, srv, clock, profile=profile, options=options)
    try:
        state = complete_turn(client, events, sid, "first")
        assert state["keepalive"]["eligible"] is False and state["keepalive"]["active"] is False
        status, result = warm(client, sid, state["suggestion_turn"])
        assert status == 409 and result["code"].startswith("keepalive_")
        clock.advance(1000)
        assert len(srv.requests) == 1
    finally:
        close_keepalive(controller, clock)
        srv.close()


def test_anthropic_idle_preserves_ordinary_system_text_tools_and_native_cache_markers(client):
    srv = FakeAnthropic([
        [tool_use("bash", 1, command="true")],
        [anthropic_text("real answer")],
        [anthropic_text("discard this ping")],
    ], usage=ANTHROPIC_USAGE)
    clock = VirtualClock(paused=True)
    sid, controller, events = configure(client, srv, clock, provider=providers.ANTHROPIC, model="claude-sonnet-5-5")
    try:
        state = complete_turn(client, events, sid, "run once")
        before = (controller.dir / "transcript.json").read_bytes()
        assert warm(client, sid, state["keepalive"]["turn"])[0] == 200
        after = events.mark()
        clock.advance(80)
        wait_ping(events, 1, after=after)
        assert len(srv.requests) == 3
        original, ping = srv.requests[1], srv.requests[2]
        assert original["messages"][-1]["role"] == "system"
        suffix = assert_wire_prefix(original, ping, providers.ANTHROPIC)
        ordinary = ping["messages"][len(original["messages"]) - 1]
        assert ordinary["role"] == "system"
        assert ordinary["content"][-1]["cache_control"] == original["cache_control"]
        assert original["system"] == ping["system"] and original["tools"] == ping["tools"]
        native = [block for message in original["messages"] if isinstance(message.get("content"), list)
                  for block in message["content"] if isinstance(block, dict) and "cache_control" in block]
        assert native, "the real second request must contain a native breakpoint from the first request"
        assert b"cache_control" not in canonical(suffix)
        assert suffix[-1]["role"] == "user" and suffix[-1]["content"][-1]["text"] == "."
        assert (controller.dir / "transcript.json").read_bytes() == before
    finally:
        stop_if_active(client, controller, sid)
        close_keepalive(controller, clock)
        srv.close()


def test_chrome_settings_keep_warm_stop_and_tool_indicator(client, chrome_page):
    barrier = SocketBarrier()
    srv = FakeResponses([
        [say("first browser answer")],
        [say("discard idle ping")],
        [call("bash", 1, command=barrier.command)],
        [say("discard tool ping")],
        [say("second browser answer")],
    ], usage=RESPONSES_USAGE)
    clock = VirtualClock(paused=True)
    sid, controller, events = configure(client, srv, clock)
    page = chrome_page
    try:
        start(page, client, sid)
        page.eval("void openSettings('cache')")
        page.wait_for("Boolean(document.querySelector('.cache-keepalive-form .cache-options input'))")
        form = ".cache-keepalive-form"
        fields = f"{form} .cache-options input"
        assert page.eval(f"[...document.querySelectorAll({json.dumps(fields)})].map(field => field.value)") == [
            "1000", "0.8", "0.8", "", "20"]
        click(page, f"{form} [role=switch]")
        page.eval(f"(() => {{const fields = document.querySelectorAll({json.dumps(fields)}); "
                  "fields[1].value = '0.75'; fields[3].value = ''; fields[4].value = '4';})()")
        click(page, f"{form} button[type=submit]")
        page.wait_for(f"!document.querySelector('{form} button[type=submit]').disabled && "
                      f"document.querySelector('{form} .cache-keepalive-feedback').textContent.length > 0")
        stored = session.read_settings()["prompt_cache"]["keepalive"]
        assert stored == {"auto_tools": False, "min_context_tokens": 1000, "ping_interval_ratio": 0.75,
                          "idle_cost_ratio": 0.8, "idle_max_duration_s": None, "idle_max_pings": 4}

        start(page, client, sid)
        page.eval("void openSettings('cache')")
        page.wait_for("Boolean(document.querySelector('.cache-keepalive-form .cache-options input'))")
        assert page.eval(f"document.querySelector('{form} [role=switch]').getAttribute('aria-checked')") == "false"
        assert page.eval(f"document.querySelectorAll({json.dumps(fields)})[1].value") == "0.75"
        click(page, f"{form} [role=switch]")
        click(page, f"{form} button[type=submit]")
        page.wait_for(f"!document.querySelector('{form} button[type=submit]').disabled && "
                      f"document.querySelector('{form} .cache-keepalive-feedback').textContent.length > 0")
        assert session.read_settings()["prompt_cache"]["keepalive"]["auto_tools"] is True
        click(page, "#dialog .settings-close")

        complete = events.mark()
        e2e._type(page, "first browser turn")
        key(page, "Enter")
        assert events.wait("turn_end", after=complete)["status"] == "replied"
        events.wait("idle", after=complete)
        page.wait_for("document.querySelector('.keepalive-start')?.checkVisibility()")
        assert len(srv.requests) == 1
        before = (controller.dir / "transcript.json").read_bytes()
        click(page, ".keepalive-start")
        page.wait_for("view.state.keepalive.active === true && "
                      "document.querySelector('.keepalive-stop')?.checkVisibility()")
        clock.advance(75)
        page.wait_for("view.state.keepalive.pings === 1 && !view.state.keepalive.in_flight")
        page.wait_for("document.querySelector('#keepalive-status .keepalive-badge')?.checkVisibility()")
        assert len(srv.requests) == 2
        suffix = assert_wire_prefix(srv.requests[0], srv.requests[1], providers.RESPONSES)
        assert suffix[-1]["content"] == [{"type": "input_text", "text": "."}]
        assert (controller.dir / "transcript.json").read_bytes() == before
        click(page, ".keepalive-stop")
        page.wait_for("view.state.keepalive.active === false && !document.querySelector('.keepalive-stop')")
        page.wait_for("document.querySelector('.keepalive-start')?.checkVisibility()")
        click(page, ".keepalive-start")
        page.wait_for("view.state.keepalive.active === true")
        other = wb.create(client)
        page.eval(f"void openSession({json.dumps(other)})")
        page.wait_for(f"view.session === {json.dumps(other)}")
        assert controller.keepalive_state()["active"] is True
        page.eval(f"void openSession({json.dumps(sid)})")
        page.wait_for(f"view.session === {json.dumps(sid)} && Boolean(view.stream)")
        page.wait_for("document.querySelector('.keepalive-stop')?.checkVisibility()")
        clock.advance(1000)
        assert len(srv.requests) == 2

        complete = events.mark()
        e2e._type(page, "second browser turn")
        key(page, "Enter")
        barrier.accept()
        clock.advance(75)
        page.wait_for("view.state.busy && view.state.keepalive.mode === 'tools' && view.state.keepalive.pings === 1")
        page.wait_for("document.querySelector('#keepalive-status .keepalive-badge')?.checkVisibility()")
        assert not page.eval("document.querySelector('#keepalive-status .keepalive-start, "
                             "#keepalive-status .keepalive-stop')")
        assert len(srv.requests) == 4
        barrier.release()
        assert events.wait("turn_end", after=complete)["status"] == "replied"
        events.wait("idle", after=complete)
        clock.advance(1000)
        assert len(srv.requests) == 5
        assert "[in progress]" not in (controller.dir / "transcript.json").read_text()
        assert not page.exceptions and not page.console_errors
    finally:
        barrier.release()
        if controller.busy:
            controller.interrupt()
        if controller.worker is not None:
            controller.worker.join(timeout=10)
        stop_if_active(client, controller, sid)
        close_keepalive(controller, clock)
        barrier.close()
        srv.close()


def test_chrome_armed_warming_waits_for_queued_followup_and_bills_separately(client, chrome_page):
    first, last, last_started = threading.Event(), threading.Event(), threading.Event()
    pricing = {"input": 0.00005, "cached_input": 0.00001, "output": 0}

    def usage(_body, index):
        # * A regular 1,000-token request costs five cents. The all-cached ping costs one cent.
        return {"input_tokens": 1000, "input_tokens_details": {"cached_tokens": 1000 if index == 2 else 0},
                "output_tokens": 1}

    srv = FakeResponses([
        hold_response(first, "First reply"),
        hold_response(last, "Reply to queued question", last_started),
        [say("Discard the ping reply")],
        [say("Reply to new run")],
    ], usage=usage)
    clock = VirtualClock(paused=True)
    sid, controller, events = configure(client, srv, clock, options={"auto_tools": False}, pricing=pricing)
    page = chrome_page
    pulse = ("?.getAnimations().find(animation => animation.effect.getTiming().iterations === Infinity)"
             "?.effect.getTiming().duration")
    border_color = """(selector => {
      const ctx = new OffscreenCanvas(1, 1).getContext('2d');
      ctx.fillStyle = getComputedStyle(document.querySelector(selector)).borderTopColor;
      ctx.fillRect(0, 0, 1, 1);
      return [...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3);
    })"""
    try:
        start(page, client, sid)
        e2e._type(page, "First prompt")
        key(page, "Enter")
        page.wait_for("document.querySelector('.keepalive-arm')?.checkVisibility() && !view.sending")
        available_pulse = page.eval("document.querySelector('.keepalive-arm')" + pulse)
        assert available_pulse > 0
        red, green, blue = page.eval(border_color + "('.keepalive-arm')")
        assert red > blue and green > blue
        click(page, ".keepalive-arm")
        page.wait_for("document.querySelector('.keepalive-disarm:not(:disabled)')?.checkVisibility()")

        e2e._type(page, "Queued question")
        key(page, "Enter", modifiers=2)
        page.wait_for("view.state.queued_messages.some(message => message.mode === 'queue')")
        first.set()
        assert last_started.wait(15)
        clock.advance(100)
        assert len(srv.requests) == 2
        assert not page.eval("document.querySelector('.keepalive-stop')?.checkVisibility()")
        assert page.eval("document.querySelector('.keepalive-disarm')?.checkVisibility()")

        last.set()
        page.wait_for("document.querySelector('.keepalive-stop')?.checkVisibility() && !view.state.busy")
        assert page.eval("document.querySelector('.keepalive-stop')" + pulse) > available_pulse
        red, green, blue = page.eval(border_color + "('.keepalive-stop')")
        assert green > max(red, blue)
        assert len(srv.requests) == 2
        after = events.mark()
        clock.advance(80)
        wait_ping(events, 1, after=after, active=True)
        page.wait_for("document.querySelector('.keepalive-detail')?.textContent.endsWith(' $0.01')")
        assert page.eval("[$('run-cost').textContent, $('session-cost').textContent]") == ["$0.10", "$0.10"]
        assert "Queued question" in str(srv.requests[1]["input"])
        assert_wire_prefix(srv.requests[1], srv.requests[2], providers.RESPONSES)

        after = events.mark()
        e2e._type(page, "New prompt after warming")
        key(page, "Enter")
        events.wait("idle", after=after)
        page.wait_for("document.querySelector('.keepalive-start')?.checkVisibility()")
        clock.advance(1000)
        assert len(srv.requests) == 4
        assert page.eval("[$('run-cost').textContent, $('session-cost').textContent]") == ["$0.05", "$0.15"]
    finally:
        first.set()
        last.set()
        if controller.worker is not None:
            controller.worker.join(timeout=10)
        stop_if_active(client, controller, sid)
        close_keepalive(controller, clock)
        srv.close()


@pytest.mark.parametrize("outcome", ["cancel", "leave", "below_threshold"])
def test_chrome_armed_warming_respects_cancellation_and_eligibility(client, chrome_page, outcome):
    reply = threading.Event()
    srv = FakeResponses([hold_response(reply, "Finished")], usage=RESPONSES_USAGE)
    clock = VirtualClock(paused=True)
    options = {"min_context_tokens": 1001} if outcome == "below_threshold" else {}
    sid, controller, events = configure(client, srv, clock, options=options)
    page = chrome_page
    try:
        other = wb.create(client) if outcome == "leave" else None
        start(page, client, sid)
        after = events.mark()
        e2e._type(page, "Keep this cache warm")
        key(page, "Enter")
        page.wait_for("document.querySelector('.keepalive-arm')?.checkVisibility()")
        click(page, ".keepalive-arm")
        page.wait_for("document.querySelector('.keepalive-disarm:not(:disabled)')?.checkVisibility()")

        if outcome == "cancel":
            click(page, ".keepalive-disarm")
            page.wait_for("document.querySelector('.keepalive-arm:not(:disabled)')?.checkVisibility()")
        if outcome == "leave":
            page.eval(f"location.hash = {json.dumps(other)}")
            page.wait_for(f"view.session === {json.dumps(other)}")
            assert controller.keepalive_state()["armed"] is True

        reply.set()
        idle = events.wait("idle", after=after)["state"]
        assert idle["keepalive"]["active"] is (outcome == "leave")
        if outcome == "below_threshold":
            page.wait_for("!view.state.busy && $('notice').textContent.trim().length > 0")
            assert idle["keepalive"]["eligible"] is False
        clock.advance(1000)
        assert len(srv.requests) == 1
    finally:
        reply.set()
        if controller.worker is not None:
            controller.worker.join(timeout=10)
        stop_if_active(client, controller, sid)
        close_keepalive(controller, clock)
        srv.close()


def test_chrome_repeat_warms_current_and_later_replies_across_navigation(client, chrome_page):
    """A chat's repeat choice and its visible sidebar status must survive switching and reloading."""
    first, second = threading.Event(), threading.Event()
    srv = FakeResponses([
        hold_response(first, "First eligible reply"),
        [say("Discard the background ping")],
        hold_response(second, "Second eligible reply"),
        [say("Reply after disabling repeat")],
    ], usage=RESPONSES_USAGE)
    clock = VirtualClock(paused=True)
    sid, controller, events = configure(client, srv, clock, options={"auto_tools": False})
    page = chrome_page
    try:
        other = wb.create(client)
        session_row = f"#sessions .row[data-session={json.dumps(sid)}]"
        row = f"document.querySelector({json.dumps(session_row)})"
        color = f"getComputedStyle({row}).backgroundColor"
        repeat_on = "document.querySelector('.keepalive-repeat[aria-pressed=true]:not(:disabled)')?.checkVisibility()"
        repeat_off = "document.querySelector('.keepalive-repeat[aria-pressed=false]:not(:disabled)')?.checkVisibility()"
        stop = "document.querySelector('.keepalive-stop:not(:disabled)')?.checkVisibility()"

        start(page, client, sid)
        after = events.mark()
        e2e._type(page, "Start the first warmable turn")
        key(page, "Enter")
        page.wait_for(f"{row}?.checkVisibility() && {repeat_off}")
        working_color = page.eval(color)
        click(page, ".keepalive-repeat")
        page.wait_for(f"{row}?.dataset.warming === 'armed' && {repeat_on}")
        assert page.eval(color) != working_color

        page.eval(f"location.hash = {json.dumps(other)}")
        page.wait_for(f"view.session === {json.dumps(other)} && {row}?.dataset.warming === 'armed'")
        assert not page.eval(repeat_on)
        scheduled_color = page.eval(color)

        first.set()
        idle = events.wait("idle", after=after)["state"]["keepalive"]
        assert idle["mode"] == "idle" and idle["active"] and idle["repeat"]
        before_ping = events.mark()
        clock.advance(80)
        wait_ping(events, 1, after=before_ping, active=True)
        assert len(srv.requests) == 2
        assert_wire_prefix(srv.requests[0], srv.requests[1], providers.RESPONSES)
        page.wait_for(f"view.session === {json.dumps(other)} && {row}?.dataset.warming === 'active'")
        assert page.eval(color) != scheduled_color

        click(page, session_row)
        page.wait_for(f"view.session === {json.dumps(sid)} && {stop} && {repeat_on}")
        review_screenshots(page, "warm-repeat")
        document_started = page.eval("performance.timeOrigin")
        page.call("Page.reload")
        page.wait_for(f"performance.timeOrigin !== {document_started} && {stop} && {repeat_on}")

        after = events.mark()
        e2e._type(page, "Start another turn without touching the warming controls")
        key(page, "Enter")
        page.wait_for(f"{row}?.dataset.warming === 'armed' && {repeat_on}")
        second.set()
        events.wait("idle", after=after)
        page.wait_for(f"{stop} && {repeat_on}")

        click(page, ".keepalive-repeat")
        page.wait_for(f"{stop} && {repeat_off}")
        assert page.eval(f"{row}?.dataset.warming") == "active"
        idle = complete_turn(client, events, sid, "Only warm again when explicitly asked")["keepalive"]
        assert idle["eligible"] and not idle["active"] and not idle["repeat"]
        page.wait_for(f"{row} && !{row}.dataset.warming && {repeat_off}")
        assert len(srv.requests) == 4
    finally:
        first.set()
        second.set()
        if controller.worker is not None:
            controller.worker.join(timeout=10)
        stop_if_active(client, controller, sid)
        close_keepalive(controller, clock)
        srv.close()


@pytest.mark.parametrize("action", ["stop", "cancel", "expire"])
def test_chrome_repeat_can_be_cleared_before_or_after_warming(client, chrome_page, action):
    """Stop and cancel clear future warming, and expiration still lets the user opt out."""
    reply = threading.Event()
    first = hold_response(reply, "Eligible reply") if action == "cancel" else [say("Eligible reply")]
    srv = FakeResponses([first, [say("A later eligible reply")]], usage=RESPONSES_USAGE)
    clock = VirtualClock(paused=True)
    sid, controller, events = configure(client, srv, clock, options={"idle_max_duration_s": 20})
    page = chrome_page
    repeat_on = "document.querySelector('.keepalive-repeat[aria-pressed=true]:not(:disabled)')?.checkVisibility()"
    try:
        start(page, client, sid)
        after = events.mark()
        e2e._type(page, "Choose repeat warming")
        key(page, "Enter")
        button = ".keepalive-arm" if action == "cancel" else ".keepalive-start"
        page.wait_for(f"document.querySelector('{button}')?.checkVisibility() && !view.sending")
        click(page, ".keepalive-repeat")
        page.wait_for(repeat_on)

        if action == "cancel":
            click(page, ".keepalive-disarm")
            page.wait_for("document.querySelector('.keepalive-arm:not(:disabled)')?.checkVisibility()")
            reply.set()
            keepalive = events.wait("idle", after=after)["state"]["keepalive"]
            assert not keepalive["active"] and not keepalive["repeat"]
        elif action == "stop":
            click(page, ".keepalive-stop")
            page.wait_for("document.querySelector('.keepalive-start:not(:disabled)')?.checkVisibility()")
        else:
            clock.advance(20)
            page.wait_for(f"!document.querySelector('.keepalive-stop') && {repeat_on}")
            click(page, ".keepalive-repeat")

        page.wait_for("!document.querySelector('.keepalive-repeat[aria-pressed=true]')")
        keepalive = complete_turn(client, events, sid, "Check that future warming stays off")["keepalive"]
        assert keepalive["eligible"] and not keepalive["active"] and not keepalive["repeat"]
        assert len(srv.requests) == 2
    finally:
        reply.set()
        if controller.worker is not None:
            controller.worker.join(timeout=10)
        stop_if_active(client, controller, sid)
        close_keepalive(controller, clock)
        srv.close()


def test_chrome_keep_warm_disappears_when_the_cache_cannot_finish_a_ping_in_time(client, chrome_page):
    srv = FakeResponses([[say("Finished")]], usage=RESPONSES_USAGE)
    clock = VirtualClock(paused=True)
    sid, controller, events = configure(client, srv, clock, profile={"avg_latency_s": 10})
    page = chrome_page
    try:
        start(page, client, sid)
        complete_turn(client, events, sid, "Test the start deadline")
        available = "document.querySelector('.keepalive-start')?.checkVisibility()"
        page.wait_for(available)
        # * The cache lives for 100 seconds, but takes 10 seconds to refresh. Advance only the browser clock.
        page.eval("const realNow = Date.now.bind(Date); Date.now = () => realNow() + 91_000")
        page.wait_for(f"!({available})", timeout=3)
    finally:
        close_keepalive(controller, clock)
        srv.close()


def test_chrome_desktop_reminder_repeats_until_the_person_returns(client, chrome_page):
    session.save_setting("notify", "system")
    reply = threading.Event()
    srv = FakeResponses([hold_response(reply, "Finished")], usage=RESPONSES_USAGE)
    clock = VirtualClock(paused=True)
    sid, controller, _ = configure(client, srv, clock)
    page = chrome_page
    page.call("Page.addScriptToEvaluateOnNewDocument", {"source": """
      window.freehandDesktop = {platform: 'linux', lastFolder: async () => null, notify() {}};
      window.reminderTones = 0;
      const start = OscillatorNode.prototype.start;
      OscillatorNode.prototype.start = function(...args) {
        start.apply(this, args);
        window.reminderTones++;
      };
    """})

    def advance(milliseconds):
        deadline = page.eval("Date.now()") + milliseconds
        page.call("Emulation.setVirtualTimePolicy", {"policy": "advance", "budget": milliseconds})
        page.wait_for(f"Date.now() >= {deadline - 1}")

    try:
        start(page, client, sid)
        page.wait_for("view.notify === 'system' && view.stream?.readyState === EventSource.OPEN")
        e2e._type(page, "Finish while I am away")
        key(page, "Enter")
        page.wait_for("document.querySelector('.keepalive-arm')?.checkVisibility()")
        click(page, ".keepalive-arm")
        page.wait_for("document.querySelector('.keepalive-disarm:not(:disabled)')?.checkVisibility()")
        page.call("Emulation.setVirtualTimePolicy", {"policy": "pause"})
        advance(21_000)
        assert page.eval("window.reminderTones") == 0

        reply.set()
        page.wait_for("document.querySelector('.keepalive-stop')?.checkVisibility() && !view.state.busy")
        advance(19_000)
        assert page.eval("window.reminderTones") == 0
        advance(21_200)
        assert page.eval("window.reminderTones") == 2
        key(page, "ArrowRight")
        advance(21_000)
        assert page.eval("window.reminderTones") == 2
        assert page.eval("document.querySelector('.keepalive-stop')?.checkVisibility()")
    finally:
        reply.set()
        if controller.worker is not None:
            controller.worker.join(timeout=10)
        stop_if_active(client, controller, sid)
        close_keepalive(controller, clock)
        srv.close()


def test_chrome_profile_warnings_update_live_and_stay_quiet_when_unconfigured(client, chrome_page):
    srv = FakeResponses([[say("first")]], usage=RESPONSES_USAGE)
    clock = VirtualClock(paused=True)
    sid, controller, events = configure(client, srv, clock)
    page = chrome_page
    try:
        cfg = controller.agent.cfg
        sibling = prompt_cache.route_key({**cfg, "service_tier": "flex"})
        second = prompt_cache.route_key({**cfg, "service_tier": "priority"})
        profile = {"manual_ttl_s": 900, "sliding": True, "keepalive_max_tokens": 1,
                   "keepalive_effort": "minimal", "keepalive_effort_level": "low", "avg_latency_s": 0}
        options = {"min_context_tokens": 1000, "idle_max_duration_s": None, "idle_max_pings": 20}
        session.save_setting("prompt_cache", {
            "profiles": {sibling: profile, second: {"sliding": True}},
            "keepalive": options,
        })
        start(page, client, sid)
        page.wait_for("view.state.keepalive.profile_warning === 'inherited_route_ttl' && "
                      "view.state.keepalive.profile_ttl_s === 900 && "
                      "view.state.keepalive.profile_source === 'route_fallback'")
        details = ("[...document.querySelectorAll('#keepalive-status .keepalive-detail')]"
                   ".map(node => node.textContent).join(' ')")
        page.wait_for(f"{details}.includes('900')")
        origin = page.eval("performance.timeOrigin")

        status, data = client.request("/api/prompt-cache/manual",
                                      {"profile_key": second, "manual_ttl_s": 600})
        assert status == 200, data
        page.wait_for("view.state.keepalive.profile_warning === 'ambiguous_route_ttl' && "
                      "JSON.stringify(view.state.keepalive.profile_ttl_candidates) === '[600,900]' && "
                      "view.state.keepalive.profile_source === 'none'")
        page.wait_for(f"{details}.includes('600') && {details}.includes('900')")
        assert page.eval("performance.timeOrigin") == origin

        session.save_setting("prompt_cache", {"profiles": {}, "keepalive": options})
        other = wb.create(client)
        page.eval(f"void openSession({json.dumps(other)})")
        page.wait_for(f"view.session === {json.dumps(other)} && Boolean(view.state) && "
                      "view.state.keepalive.profile_source === 'none'")
        assert page.eval("!('profile_warning' in view.state.keepalive)")
        page.wait_for("document.querySelectorAll('#keepalive-status .keepalive-detail').length === 0")
        assert not page.exceptions and not page.console_errors
    finally:
        close_keepalive(controller, clock)
        srv.close()
