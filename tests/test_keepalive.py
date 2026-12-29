"""Real provider-wire and tool-lifecycle coverage for ephemeral prompt-cache keep-alive."""
from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shlex
import socket
import sys
import threading

import pytest

from fake_providers import FakeChat
from fakes import FakeResponses, call, make_session, say, transcript
from freehand import session
from freehand.runtime import prompt_cache, providers
from freehand.runtime.agent import Agent, Cancelled
import test_subagent
from test_cache_probe import OPENROUTER, VirtualClock
from test_provider_http import route_https_to_loopback
import test_workbench as wb


relay = test_subagent.relay
client = wb.client
ENV = "FREEHAND_KEEPALIVE_TEST_KEY"
RESPONSES_USAGE = {
    "input_tokens": 1000,
    "input_tokens_details": {"cached_tokens": 900, "cache_write_tokens": 0},
    "output_tokens": 1,
    "output_tokens_details": {"reasoning_tokens": 0},
}
CHAT_USAGE = {
    "prompt_tokens": 1000,
    "completion_tokens": 1,
    "prompt_tokens_details": {"cached_tokens": 900},
    "completion_tokens_details": {"reasoning_tokens": 0},
}

def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def assert_wire_prefix(original: dict, ping: dict, provider: str) -> list[dict]:
    """Compare the actual prefix bytes, allowing only the output cap to change."""
    key = "input" if provider == providers.RESPONSES else "messages"
    assert len(ping[key]) > len(original[key])
    suffix = copy.deepcopy(ping[key][len(original[key]):])
    expected, actual = copy.deepcopy(original), copy.deepcopy(ping)
    actual[key] = actual[key][:len(expected[key])]
    for field in ("max_tokens", "max_output_tokens", "max_completion_tokens"):
        expected.pop(field, None)
        actual.pop(field, None)
    assert canonical(actual) == canonical(expected), "keep-alive changed the logical request prefix"
    return suffix


class KeepAliveEvents:
    def __init__(self, agent: Agent):
        self.agent = agent
        self.condition = threading.Condition()
        self.states = []
        agent.observer = self.observe

    def observe(self, kind, _data):
        if kind != "keepalive":
            return
        with self.condition:
            self.states.append(self.agent.keepalive.state())
            self.condition.notify_all()

    def wait(self, **expected):
        with self.condition:
            def match():
                return next((state for state in reversed(self.states)
                             if all(state.get(key) == value for key, value in expected.items())), None)
            assert self.condition.wait_for(lambda: match() is not None, timeout=10), (expected, self.states)
            return match()


class SocketBarrier:
    """A real command announces itself over TCP and remains pending until the test releases it."""
    def __init__(self):
        self.listener = socket.socket()
        self.listener.settimeout(10)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        self.connection = None
        self.released = False
        code = ("import socket,sys; s=socket.create_connection(('127.0.0.1',int(sys.argv[1]))); "
                "s.sendall(b'ready'); s.recv(1)")
        port = self.listener.getsockname()[1]
        self.command = shlex.join([sys.executable, "-c", code, str(port)])

    def accept(self):
        self.connection, _ = self.listener.accept()
        self.connection.settimeout(10)
        assert self.connection.recv(5) == b"ready"

    def release(self):
        if self.connection is not None and not self.released:
            self.released = True
            self.connection.sendall(b"1")

    def close(self):
        if self.connection is not None:
            self.connection.close()
        self.listener.close()


def model_for(provider: str) -> str:
    return {providers.RESPONSES: "gpt-6.1-sol", providers.CHAT: "gpt-6"}[provider]


def cache_block(provider: str, **changes) -> dict:
    model = changes.get("model", model_for(provider))
    profile = {"manual_ttl_s": 100, "sliding": True, "keepalive_max_tokens": 1,
               "keepalive_effort": "minimal", "keepalive_effort_level": "low", "avg_latency_s": 0}
    profile.update(changes.pop("profile", {}))
    options = {"min_context_tokens": 1000, "idle_max_duration_s": None, "idle_max_pings": 20}
    options.update(changes.pop("keepalive", {}))
    return {"profiles": {model: profile}, "keepalive": options}, changes


def make_agent(tmp_path: Path, monkeypatch, srv, provider: str, effort: str, clock: VirtualClock,
               **changes) -> Agent:
    prompt_cache, changes = cache_block(provider, **changes)
    monkeypatch.setenv(ENV, "fixture-only-key")
    changes.setdefault("model", model_for(provider))
    h = make_session(tmp_path, changes.pop("api_base", srv.url), provider=provider, auth="api_key",
                     api_key_env=ENV, reasoning_effort=effort, prompt_cache=prompt_cache, **changes)
    agent = Agent(h, keepalive_clock=clock)
    agent.log_to_stderr = False
    agent.start()
    return agent


def fake_server(provider: str, script):
    if provider == providers.RESPONSES:
        return FakeResponses(script, usage=RESPONSES_USAGE)
    return FakeChat(script, usage=CHAT_USAGE)


def reply_script(provider: str, text: str):
    if provider == providers.RESPONSES:
        return [say(text)]
    return {"content": text}


def tool_script(provider: str, command: str, *, earlier=True):
    first = reply_script(provider, "earlier")
    if provider == providers.RESPONSES:
        pending = [call("bash", 1, command=command)]
    else:
        pending = {"tool_calls": [("bash", {"command": command})]}
    return ([first] if earlier else []) + [pending, reply_script(provider, "discard this ping"),
                                             reply_script(provider, "real turn finished")]


def cleanup_turn(agent: Agent, pool: ThreadPoolExecutor, running, barrier: SocketBarrier):
    if not running.done():
        barrier.release()
    if not running.done():
        agent.cancel()
    try:
        running.result(timeout=10)
    except Exception:
        pass
    pool.shutdown(wait=True)
    barrier.close()
    agent.keepalive.close()
    agent.keepalive.clock.advance(0)


def assert_single_ping_meta(path: Path, before: bytes, *, cost_usd: float = 0.00195) -> None:
    """Only one ping changes metadata; TEST_PRICING bills 100 fresh, 900 cached and one output token."""
    expected = json.loads(before)
    assert (json.dumps(expected, indent=1, ensure_ascii=False) + "\n").encode("utf-8") == before
    expected.update(
        keepalive_pings=1, keepalive_unknown_pings=0,
        keepalive_cost_usd=cost_usd, keepalive_cost_known=True,
        keepalive_cost_lower_bound=False, keepalive_cost_at_api_prices=False,
        keepalive_input_tokens=1000, keepalive_cached_tokens=900, keepalive_cache_write_tokens=0,
        keepalive_output_tokens=1, keepalive_reasoning_tokens=0,
    )
    assert path.read_bytes() == (json.dumps(expected, indent=1, ensure_ascii=False) + "\n").encode("utf-8")


def assert_clean_transcript(agent: Agent, before: bytes):
    assert (agent.h / "transcript.json").read_bytes() == before
    assert "[in progress]" not in json.dumps(agent.items)


@pytest.mark.parametrize("provider,model", [
    (providers.RESPONSES, "gpt-6.1-sol"), (providers.CHAT, "gpt-6"), (providers.CHAT, "anthropic/claude-haiku-5.5"),
])
@pytest.mark.parametrize("effort", ["low", "none"])
def test_pending_bash_preserves_exact_prefix_and_primary_effort(
        tmp_path, monkeypatch, provider, model, effort):
    """Measured minimal effort must not raise none/off, move native markers, or alter the cached logical prefix."""
    barrier = SocketBarrier()
    srv = fake_server(provider, tool_script(provider, barrier.command))
    clock = VirtualClock(paused=True)
    pool = ThreadPoolExecutor(max_workers=1)
    openrouter = model.startswith("anthropic/")
    if openrouter:
        route_https_to_loopback(srv, monkeypatch)
    agent = make_agent(tmp_path, monkeypatch, srv, provider, effort, clock, model=model,
                       api_base=OPENROUTER if openrouter else srv.url)
    events = KeepAliveEvents(agent)
    try:
        assert agent.submit("first") == ("replied", "earlier")
        running = pool.submit(agent.submit, "run the pending command")
        barrier.accept()
        state = agent.keepalive.state()
        assert state["active"] is True and state["mode"] == "tools"
        before = (agent.h / "transcript.json").read_bytes()
        meta_before = (agent.h / ".state" / "meta.json").read_bytes()
        clock.advance(80)
        events.wait(pings=1, in_flight=False)
        assert len(srv.requests) == 3
        original, ping = srv.requests[1], srv.requests[2]
        for field in ("reasoning", "reasoning_effort", "thinking", "enable_thinking", "output_config"):
            assert ping.get(field) == original.get(field), f"keep-alive upgraded the primary {effort} effort"
        suffix = assert_wire_prefix(original, ping, provider)
        assert json.dumps(suffix).count("[in progress]") == 1
        expected_id = {providers.RESPONSES: "call_bash_1", providers.CHAT: "call_1_0"}[provider]
        assert expected_id in json.dumps(suffix)
        if openrouter:
            assert original["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}
        assert_clean_transcript(agent, before)
        assert_single_ping_meta(agent.h / ".state" / "meta.json", meta_before)

        barrier.release()
        assert running.result(timeout=10) == ("replied", "real turn finished")
        clock.advance(1000)
        assert len(srv.requests) == 4
        items = transcript(agent.h)
        real = [item for item in items if "[exit 0," in json.dumps(item)]
        assert len(real) == 1
        assert "[in progress]" not in json.dumps(items)
        assert "[in progress]" not in json.dumps(srv.requests[-1])
    finally:
        cleanup_turn(agent, pool, running, barrier)
        srv.close()


def test_pending_subagent_gets_only_an_ephemeral_synthetic_result(tmp_path, monkeypatch, relay):
    """A real offline relay pending in the subagent tool must not leak its placeholder into the parent transcript."""
    listener = socket.socket()
    listener.settimeout(10)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    monkeypatch.setenv("FREEHAND_TEST_READY_PORT", str(listener.getsockname()[1]))
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "hold")
    srv = FakeResponses([
        [call("subagent", 1, description="Hold", prompt="pending relay", model="route", mode="read_only")],
        [say("discard this ping")],
        [say("parent finished")],
    ], usage=RESPONSES_USAGE)
    config = test_subagent.relay_config(relay.script, {"route": {"provider": "Pi", "model": "pi/model"}})
    clock = VirtualClock(paused=True)
    pool = ThreadPoolExecutor(max_workers=1)
    agent = make_agent(tmp_path, monkeypatch, srv, providers.RESPONSES, "low", clock, subagent=config)
    events = KeepAliveEvents(agent)
    connection = None
    running = pool.submit(agent.submit, "delegate")
    try:
        connection, _ = listener.accept()
        assert json.loads(connection.makefile("rb").readline())["pid"]
        state = agent.keepalive.state()
        assert state["active"] is True and state["mode"] == "tools"
        before = (agent.h / "transcript.json").read_bytes()
        clock.advance(80)
        events.wait(pings=1, in_flight=False)
        suffix = assert_wire_prefix(srv.requests[0], srv.requests[1], providers.RESPONSES)
        assert json.dumps(suffix).count("[in progress]") == 1
        assert "call_subagent_1" in json.dumps(suffix)
        assert_clean_transcript(agent, before)
        connection.sendall(b"1")
        assert running.result(timeout=15) == ("replied", "parent finished")
        clock.advance(1000)
        assert len(srv.requests) == 3
        items = transcript(agent.h)
        result = next(item for item in items if item.get("call_id") == "call_subagent_1"
                      and item.get("type") == "function_call_output")
        assert json.loads(result["output"])["status"] == "ok"
        assert "[in progress]" not in json.dumps(items)
    finally:
        if not running.done() and connection is not None:
            connection.sendall(b"1")
        if not running.done():
            agent.cancel()
        try:
            running.result(timeout=10)
        except Exception:
            pass
        pool.shutdown(wait=True)
        if connection is not None:
            connection.close()
        listener.close()
        agent.keepalive.close()
        agent.keepalive.clock.advance(0)
        srv.close()


@pytest.mark.parametrize("status", [400, 500])
def test_ping_http_failure_stops_warming_without_damaging_the_real_turn(tmp_path, monkeypatch, status):
    barrier = SocketBarrier()
    script = tool_script(providers.RESPONSES, barrier.command, earlier=False)
    script[1] = ("error", status, {"error": {"message": "injected ping failure"}})
    srv = FakeResponses(script, usage=RESPONSES_USAGE)
    clock = VirtualClock(paused=True)
    pool = ThreadPoolExecutor(max_workers=1)
    agent = make_agent(tmp_path, monkeypatch, srv, providers.RESPONSES, "low", clock)
    events = KeepAliveEvents(agent)
    running = pool.submit(agent.submit, "run")
    try:
        barrier.accept()
        before = (agent.h / "transcript.json").read_bytes()
        clock.advance(80)
        state = events.wait(pings=1, active=False, reason="transport_error")
        assert state["next_in_s"] is None
        assert_clean_transcript(agent, before)
        barrier.release()
        assert running.result(timeout=10) == ("replied", "real turn finished")
        clock.advance(1000)
        assert len(srv.requests) == 3
        assert "[in progress]" not in json.dumps(transcript(agent.h))
        rows = [json.loads(line) for line in (agent.h / "log" / "journal.jsonl").read_text().splitlines()]
        failure = next(row for row in rows if row.get("kind") == "keepalive" and row.get("dispatched"))
        assert failure["http_status"] == status and failure["reason"] == "transport_error"
    finally:
        cleanup_turn(agent, pool, running, barrier)
        srv.close()


def test_turn_cancellation_stops_pending_tool_warming_without_a_late_ping(tmp_path, monkeypatch):
    barrier = SocketBarrier()
    srv = FakeResponses(tool_script(providers.RESPONSES, barrier.command, earlier=False)[:1], usage=RESPONSES_USAGE)
    clock = VirtualClock(paused=True)
    pool = ThreadPoolExecutor(max_workers=1)
    agent = make_agent(tmp_path, monkeypatch, srv, providers.RESPONSES, "low", clock)
    running = pool.submit(agent.submit, "cancel me")
    try:
        barrier.accept()
        state = agent.keepalive.state()
        assert state["active"] is True and state["mode"] == "tools"
        clock.advance(40)
        agent.cancel()
        with pytest.raises(Cancelled):
            running.result(timeout=10)
        assert not agent.keepalive.state()["active"]
        clock.advance(1000)
        assert len(srv.requests) == 1
        assert "[in progress]" not in (agent.h / "transcript.json").read_text()
    finally:
        cleanup_turn(agent, pool, running, barrier)
        srv.close()


@pytest.mark.parametrize("case", ["no_ttl", "fixed", "below_threshold", "auto_tools_off"])
def test_tool_warming_eligibility_gates_send_no_ping(tmp_path, monkeypatch, case):
    barrier = SocketBarrier()
    script = tool_script(providers.RESPONSES, barrier.command, earlier=False)
    del script[1]
    srv = FakeResponses(script, usage=RESPONSES_USAGE)
    changes = {
        "no_ttl": {"profile": {"manual_ttl_s": None}},
        "fixed": {"profile": {"sliding": False}},
        "below_threshold": {"keepalive": {"min_context_tokens": 1001}},
        "auto_tools_off": {"keepalive": {"auto_tools": False}},
    }[case]
    clock = VirtualClock(paused=True)
    pool = ThreadPoolExecutor(max_workers=1)
    agent = make_agent(tmp_path, monkeypatch, srv, providers.RESPONSES, "low", clock, **changes)
    running = pool.submit(agent.submit, "check eligibility")
    try:
        barrier.accept()
        clock.advance(1000)
        assert len(srv.requests) == 1
        assert not agent.keepalive.state()["active"]
        barrier.release()
        assert running.result(timeout=10) == ("replied", "real turn finished")
        assert len(srv.requests) == 2
    finally:
        cleanup_turn(agent, pool, running, barrier)
        srv.close()


def sibling_ttl_profile(ttl):
    return {"manual_ttl_s": ttl, "sliding": True, "keepalive_max_tokens": 1,
            "keepalive_effort": "minimal", "keepalive_effort_level": "low", "avg_latency_s": 0}


def keepalive_policy_for_profiles(tmp_path, profiles_for):
    h = make_session(
        tmp_path,
        "http://127.0.0.1:9",
        provider=providers.RESPONSES,
        model="gpt-6.1-sol",
        auth="api_key",
        api_key_env=ENV,
        reasoning_effort="low",
    )
    probe = Agent(h, keepalive_clock=VirtualClock())
    probe.start()
    cfg = probe.cfg
    probe.keepalive.close()
    block = {
        "profiles": profiles_for(cfg),
        "keepalive": {"min_context_tokens": 1000, "idle_max_duration_s": None, "idle_max_pings": 20},
    }
    config_path = h / "config.json"
    config = json.loads(config_path.read_text())
    config["prompt_cache"] = block
    config_path.write_text(json.dumps(config))
    agent = Agent(h, keepalive_clock=VirtualClock())
    agent.start()
    try:
        return agent.keepalive_policy()
    finally:
        agent.keepalive.close()


@pytest.mark.parametrize(
    ("profiles_for", "expected_ttl"),
    [
        pytest.param(
            lambda cfg: {
                prompt_cache.route_key({**cfg, "service_tier": "flex"}): sibling_ttl_profile(900),
            },
            900,
            id="single-sibling-inherited",
        ),
        pytest.param(
            lambda cfg: {
                prompt_cache.route_key({**cfg, "service_tier": "flex"}): sibling_ttl_profile(900),
                prompt_cache.route_key({**cfg, "service_tier": "priority"}): sibling_ttl_profile(500),
            },
            None,
            id="ambiguous-siblings",
        ),
        pytest.param(
            lambda cfg: {
                prompt_cache.route_key({**cfg, "service_tier": "flex"}): {
                    "measured_ttl_s": 900, "sliding": True,
                },
            },
            None,
            id="measured-only-sibling",
        ),
    ],
)
def test_agent_keepalive_policy_inherits_only_an_unambiguous_sibling_ttl(
    tmp_path, profiles_for, expected_ttl
):
    policy = keepalive_policy_for_profiles(tmp_path, profiles_for)
    if expected_ttl is None:
        assert policy is None
    else:
        assert policy is not None and policy.ttl == expected_ttl


def controller_with_profiles(client, profiles_for, *, extra_cfg=None):
    for key_name, value in [
        ("provider", providers.RESPONSES),
        ("model", "gpt-6.1-sol"),
        ("api_base", "https://api.openai.com/v1"),
        ("auth", "api_key"),
        ("api_key_env", ENV),
        ("reasoning_effort", "low"),
        ("request_extra", {"service_tier": "flex"}),
    ]:
        session.save_setting(key_name, value)
    session.save_setting("prompt_cache", {"profiles": {}, "keepalive": {}})
    session.set_trust(client.hub.cwd, True)
    sid = wb.create(client)
    controller = client.hub.controller(sid)
    if extra_cfg:
        controller.agent.cfg.update(extra_cfg)
    exact_key = prompt_cache.route_key(controller.agent.cfg)
    block = {
        "profiles": profiles_for(controller.agent.cfg, exact_key),
        "keepalive": {"min_context_tokens": 1000, "idle_max_duration_s": None, "idle_max_pings": 20},
    }
    session.save_setting("prompt_cache", block)
    return controller, exact_key


def test_controller_keepalive_state_reports_inherited_route_ttl(client):
    controller, exact_key = controller_with_profiles(
        client,
        lambda cfg, exact: {
            prompt_cache.route_key({**cfg, "service_tier": "flex"}): sibling_ttl_profile(900),
        },
    )
    state = controller.keepalive_state()
    assert state["profile_source"] == "route_fallback"
    assert state["profile_warning"] == "inherited_route_ttl"
    assert state["profile_ttl_s"] == 900
    assert "profile_ttl_candidates" not in state
    assert exact_key not in json.dumps(state)
    assert controller.warming_status() is None
    controller.busy = True
    controller._warm_turn = "turn"
    controller._warm_armed = True
    try:
        assert controller.warming_status() == "armed"
        bare = controller.keepalive_state(include_profile=False)
        assert not [key for key in bare if key.startswith("profile_")]
    finally:
        controller.busy = False
        controller._warm_turn = None
        controller._warm_armed = False


def test_controller_keepalive_state_reports_ambiguous_route_ttls(client):
    controller, _ = controller_with_profiles(
        client,
        lambda cfg, exact: {
            prompt_cache.route_key({**cfg, "service_tier": "flex"}): sibling_ttl_profile(900),
            prompt_cache.route_key({**cfg, "service_tier": "priority"}): sibling_ttl_profile(500),
        },
    )
    state = controller.keepalive_state()
    assert state["profile_source"] == "none"
    assert state["profile_warning"] == "ambiguous_route_ttl"
    assert state["profile_ttl_candidates"] == [500, 900]
    assert "profile_ttl_s" not in state


def test_controller_keepalive_state_reports_other_route_profile(client):
    controller, _ = controller_with_profiles(
        client,
        lambda cfg, exact: {
            prompt_cache.route_key({**cfg, "service_tier": "flex"}): {
                "measured_ttl_s": 900, "sliding": True,
            },
        },
    )
    state = controller.keepalive_state()
    assert state["profile_source"] == "none"
    assert state["profile_warning"] == "other_route_profile"
    assert "profile_ttl_s" not in state
    assert "profile_ttl_candidates" not in state


def test_controller_keepalive_state_unconfigured_model_has_no_warning(client):
    controller, _ = controller_with_profiles(client, lambda cfg, exact: {})
    state = controller.keepalive_state()
    assert state["profile_source"] == "none"
    assert "profile_warning" not in state
    assert "profile_ttl_s" not in state
    assert "profile_ttl_candidates" not in state


def test_controller_keepalive_state_exact_profile_has_no_notice(client):
    controller, exact_key = controller_with_profiles(
        client, lambda cfg, exact: {exact: sibling_ttl_profile(900)},
    )
    state = controller.keepalive_state()
    assert "profile_warning" not in state
    assert "profile_source" not in state
    assert "profile_ttl_s" not in state


def test_controller_keepalive_state_never_exposes_route_identity_or_request_settings(client):
    controller, exact_key = controller_with_profiles(
        client,
        lambda cfg, exact: {
            prompt_cache.route_key({**cfg, "service_tier": "flex"}): sibling_ttl_profile(900),
        },
        extra_cfg={"accounts": {"gw-": "team-a"}},
    )
    state = controller.keepalive_state()
    serialized = json.dumps(state)
    digest = exact_key.split(":")[1]
    assert digest not in serialized
    assert exact_key not in serialized
    assert "api.openai.com" not in serialized
    assert "openai" not in serialized
    assert "gpt-6.1-sol" not in serialized
    assert "team-a" not in serialized
    assert "flex" not in serialized
    assert ENV not in serialized
    assert state["profile_warning"] == "inherited_route_ttl"


def _chat_ping_usage(cached: int, prompt: int = 1000) -> dict:
    return {
        "prompt_tokens": prompt,
        "completion_tokens": 1,
        "prompt_tokens_details": {"cached_tokens": cached},
        "completion_tokens_details": {"reasoning_tokens": 0},
    }


def _keepalive_journal_rows(agent: Agent) -> list[dict]:
    rows = []
    for line in (agent.log_dir / "journal.jsonl").read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if row.get("kind") == "keepalive":
            rows.append(row)
    return rows


@pytest.mark.parametrize("miss_cached", [0, 200], ids=["zero-cached", "partial-cached-200-of-1000"])
def test_chat_cache_miss_cooldown_blocks_tools_idle_until_route_specific_expiry(
        tmp_path, monkeypatch, miss_cached):
    """A <25% cache hit stops the cycle and blocks re-arming on that wire route for 300 s only."""
    from contextlib import suppress

    model_a, model_b = "gpt-6", "gpt-6-mini"
    barriers = [SocketBarrier() for _ in range(3)]
    b1, b2, b3 = barriers
    script = [
        {"tool_calls": [("bash", {"command": b1.command})]},
        {"content": "ping-a-miss"},
        {"tool_calls": [("bash", {"command": b2.command})]},
        {"content": "turn-a-1-done"},
        {"tool_calls": [("bash", {"command": b3.command})]},
        {"content": "ping-b-ok"},
        {"content": "turn-b-done"},
        {"content": "brief-a-at-299"},
        {"content": "warm-a-after-expiry"},
        {"content": "idle-ping-after-expiry"},
    ]
    usages = [CHAT_USAGE, _chat_ping_usage(miss_cached), CHAT_USAGE, CHAT_USAGE,
              CHAT_USAGE, CHAT_USAGE, CHAT_USAGE, CHAT_USAGE, CHAT_USAGE, CHAT_USAGE]

    def pop_usage(_body):
        return copy.deepcopy(usages.pop(0))

    srv = FakeChat(script, usage=pop_usage)
    clock = VirtualClock(paused=True)
    pool = ThreadPoolExecutor(max_workers=1)
    agent = make_agent(tmp_path / f"miss-{miss_cached}", monkeypatch, srv, providers.CHAT, "low", clock,
                       model=model_a)
    config_path = agent.h / "config.json"
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    profile = next(iter(cfg["prompt_cache"]["profiles"].values()))
    cfg["prompt_cache"]["profiles"][model_b] = profile
    config_path.write_text(json.dumps(cfg), encoding="utf-8")
    agent.load_config()
    agent.keepalive_idle = True
    events = KeepAliveEvents(agent)
    futures = []
    try:
        # * Phase 1: tools warming on model A misses cache and stops its own cycle.
        first = pool.submit(agent.submit, "start a tools turn")
        futures.append(first)
        b1.accept()
        assert agent.keepalive.state()["active"] is True
        clock.advance(80)
        state = events.wait(pings=1, active=False, reason="cache_miss")
        assert state["cost_usd"] is not None
        t_miss = clock.monotonic()
        assert len(srv.requests) == 2 and srv.requests[1]["model"] == model_a
        rows = [row for row in _keepalive_journal_rows(agent) if row.get("dispatched")]
        assert len(rows) == 1 and rows[0]["reason"] == "cache_miss"
        saved_meta = json.loads((agent.state_dir / "meta.json").read_text(encoding="utf-8"))
        assert saved_meta["keepalive_pings"] == 1 and saved_meta["keepalive_cost_usd"] is not None

        # * Same turn, same tools prefix: neither clock advance nor start_tools re-arms cold pings.
        clock.advance(40)
        assert agent.keepalive.start_tools() is None
        assert len(srv.requests) == 2

        # * A later tools prefix in the same turn re-runs retain(), which must still gate model A.
        b1.release()
        b2.accept()
        assert len(srv.requests) == 3 and agent.keepalive.state()["mode"] == "tools"
        clock.advance(20)
        assert agent.keepalive.start_tools() is None
        assert len(srv.requests) == 3
        b2.release()
        assert first.result(timeout=15) == ("replied", "turn-a-1-done")
        assert len(srv.requests) == 4

        # * Idle arming after the turn is also gated by the same route cooldown.
        token_idle = "idle-after-miss"
        agent.keepalive.complete(token_idle)
        idle_state = agent.keepalive.state()
        assert idle_state["eligible"] is False and idle_state["reason"] == "cache_miss"
        with pytest.raises(ValueError):
            agent.keepalive.idle(token_idle)
        assert len(srv.requests) == 4

        # * Phase 2: a different model on the same endpoint is not poisoned by model A's cooldown.
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
        cfg["model"] = model_b
        config_path.write_text(json.dumps(cfg), encoding="utf-8")
        agent.load_config()
        agent.keepalive_idle = True
        agent.keepalive.invalidate()
        events_b = KeepAliveEvents(agent)
        running_b = pool.submit(agent.submit, "run on model b")
        futures.append(running_b)
        b3.accept()
        clock.advance(80)
        events_b.wait(pings=1, in_flight=False)
        assert len(srv.requests) == 6
        assert srv.requests[4]["model"] == model_b and srv.requests[5]["model"] == model_b
        assert agent.keepalive.state()["totals"]["pings"] == 2
        b3.release()
        assert running_b.result(timeout=15) == ("replied", "turn-b-done")
        assert len(srv.requests) == 7

        # * Phase 3: up to t_miss + 299 s model A is still blocked; after 300 s a fresh retain may probe.
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
        cfg["model"] = model_a
        config_path.write_text(json.dumps(cfg), encoding="utf-8")
        agent.load_config()
        agent.keepalive_idle = True
        agent.keepalive.invalidate()
        target_299 = t_miss + 299.0
        if clock.monotonic() < target_299:
            clock.advance(target_299 - clock.monotonic())
        at_299 = pool.submit(agent.submit, "check route still cooling down")
        futures.append(at_299)
        assert at_299.result(timeout=15) == ("replied", "brief-a-at-299")
        token_299 = "idle-at-299"
        agent.keepalive.complete(token_299)
        assert agent.keepalive.state()["reason"] == "cache_miss"
        with pytest.raises(ValueError):
            agent.keepalive.idle(token_299)
        assert len(srv.requests) == 8

        clock.advance(2.0)  # * strictly past t_miss + 300
        assert clock.monotonic() >= t_miss + 300
        agent.keepalive.invalidate()
        warm = pool.submit(agent.submit, "warm route after cooldown")
        futures.append(warm)
        assert warm.result(timeout=15) == ("replied", "warm-a-after-expiry")
        token_after = "idle-after-cooldown"
        agent.keepalive.complete(token_after)
        assert agent.keepalive.state()["eligible"] is True, agent.keepalive.state()
        events_after = KeepAliveEvents(agent)
        agent.keepalive.idle(token_after)
        next_in = agent.keepalive.state()["next_in_s"]
        clock.advance((next_in if next_in is not None else 60) + 1.0)
        events_after.wait(pings=1, in_flight=False)
        assert len(srv.requests) == 10 and srv.requests[9]["model"] == model_a
        assert not usages
        assert agent.keepalive.state()["totals"]["pings"] == 3
        dispatched = [row for row in _keepalive_journal_rows(agent) if row.get("dispatched")]
        assert len(dispatched) == 3
        assert [row["reason"] for row in dispatched] == ["cache_miss", None, None]
    finally:
        for barrier in barriers:
            barrier.release()
            barrier.close()
        for future in futures:
            if not future.done():
                agent.cancel()
                with suppress(Exception):
                    future.result(timeout=10)
        agent.cancel()
        pool.shutdown(wait=True)
        clock.advance(1000)
        agent.keepalive.close()
        clock.advance(0)
        srv.close()


def test_chat_exact_quarter_cache_hit_is_not_cache_miss(tmp_path, monkeypatch):
    """cached == input / 4 (250 of 1000) is the inclusive non-miss boundary and warming continues."""
    barrier = SocketBarrier()
    cached_250 = _chat_ping_usage(250)
    script = [
        {"tool_calls": [("bash", {"command": barrier.command})]},
        {"content": "ping-1"},
        {"content": "ping-2"},
        {"content": "finished"},
    ]
    usages = [CHAT_USAGE, cached_250, cached_250, CHAT_USAGE]
    srv = FakeChat(script, usage=lambda _body: copy.deepcopy(usages.pop(0)))
    clock = VirtualClock(paused=True)
    pool = ThreadPoolExecutor(max_workers=1)
    agent = make_agent(tmp_path / "quarter", monkeypatch, srv, providers.CHAT, "low", clock, model="gpt-6")
    events = KeepAliveEvents(agent)
    running = None
    try:
        running = pool.submit(agent.submit, "warm boundary")
        barrier.accept()
        clock.advance(80)
        first = events.wait(pings=1, in_flight=False)
        assert first["active"] is True and first["reason"] is None
        next_in = agent.keepalive.state()["next_in_s"]
        clock.advance((next_in if next_in is not None else 60) + 1.0)
        second = events.wait(pings=2, in_flight=False)
        assert second["active"] is True and second["reason"] is None
        assert len(srv.requests) == 3
        rows = [row for row in _keepalive_journal_rows(agent) if row.get("dispatched")]
        assert len(rows) == 2 and all(row["reason"] is None and row["cached_tokens"] == 250 for row in rows)
        barrier.release()
        assert running.result(timeout=15) == ("replied", "finished")
    finally:
        barrier.release()
        barrier.close()
        if running is not None and not running.done():
            agent.cancel()
        pool.shutdown(wait=True)
        clock.advance(1000)
        agent.keepalive.close()
        clock.advance(0)
        srv.close()


def test_chat_cooldown_keys_wire_model_and_missing_cached_details_count_as_miss(tmp_path, monkeypatch):
    """Cooldown uses the effective wire model, not cfg alias; missing cached_tokens details is a cold miss."""
    from contextlib import suppress

    model = "gpt-6"
    wire_a, wire_b = "wire-alpha", "wire-beta"
    barriers = [SocketBarrier() for _ in range(2)]
    b1, b2 = barriers
    script = [
        {"tool_calls": [("bash", {"command": b1.command})]},
        {"content": "ping-alpha-miss"},
        {"content": "alpha turn done"},
        {"tool_calls": [("bash", {"command": b2.command})]},
        {"content": "ping-beta-good"},
        {"content": "beta turn done"},
        {"content": "alpha blocked again"},
    ]
    missing_details = {"prompt_tokens": 1000, "completion_tokens": 1, "prompt_tokens_details": {}}
    usages = [CHAT_USAGE, missing_details, CHAT_USAGE, CHAT_USAGE, CHAT_USAGE, CHAT_USAGE, CHAT_USAGE]
    srv = FakeChat(script, usage=lambda _body: copy.deepcopy(usages.pop(0)))
    clock = VirtualClock(paused=True)
    pool = ThreadPoolExecutor(max_workers=1)
    agent = make_agent(tmp_path / "wire-cooldown", monkeypatch, srv, providers.CHAT, "low", clock,
                       model=model, request_extra={"model": wire_a})
    config_path = agent.h / "config.json"
    agent.keepalive_idle = True
    events = KeepAliveEvents(agent)
    futures = []
    try:
        first = pool.submit(agent.submit, "wire alpha tools")
        futures.append(first)
        b1.accept()
        clock.advance(80)
        events.wait(pings=1, active=False, reason="cache_miss")
        assert len(srv.requests) == 2
        assert srv.requests[0]["model"] == wire_a and srv.requests[1]["model"] == wire_a
        miss_row = next(row for row in _keepalive_journal_rows(agent) if row.get("dispatched"))
        assert miss_row["reason"] == "cache_miss" and miss_row["cached_tokens"] == 0
        assert miss_row["model"] == wire_a
        b1.release()
        assert first.result(timeout=15) == ("replied", "alpha turn done")

        # * Switch only the wire override model on the same endpoint and cfg alias: not in cooldown.
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
        cfg["request_extra"] = {"model": wire_b}
        config_path.write_text(json.dumps(cfg), encoding="utf-8")
        agent.load_config()
        agent.keepalive_idle = True
        agent.keepalive.invalidate()
        events_b = KeepAliveEvents(agent)
        running_b = pool.submit(agent.submit, "wire beta tools")
        futures.append(running_b)
        b2.accept()
        clock.advance(80)
        events_b.wait(pings=1, in_flight=False)
        assert len(srv.requests) == 5
        assert srv.requests[4]["model"] == wire_b
        b2.release()
        assert running_b.result(timeout=15) == ("replied", "beta turn done")

        # * Switching back to wire-alpha still observes the original cooldown for that exact wire model.
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
        cfg["request_extra"] = {"model": wire_a}
        config_path.write_text(json.dumps(cfg), encoding="utf-8")
        agent.load_config()
        agent.keepalive_idle = True
        agent.keepalive.invalidate()
        again = pool.submit(agent.submit, "wire alpha after beta")
        futures.append(again)
        assert again.result(timeout=15) == ("replied", "alpha blocked again")
        token_blocked = "alpha-blocked-idle"
        agent.keepalive.complete(token_blocked)
        assert agent.keepalive.state()["reason"] == "cache_miss"
        with pytest.raises(ValueError):
            agent.keepalive.idle(token_blocked)
        assert len(srv.requests) == 7 and not usages
    finally:
        for barrier in barriers:
            barrier.release()
            barrier.close()
        for future in futures:
            if not future.done():
                agent.cancel()
                with suppress(Exception):
                    future.result(timeout=10)
        agent.cancel()
        pool.shutdown(wait=True)
        agent.keepalive.close()
        clock.advance(0)
        srv.close()
