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

from fake_providers import FakeAnthropic, FakeChat, text as anthropic_text, tool_use
from fakes import FakeResponses, call, make_session, say, transcript
from freehand import session
from freehand.runtime import prompt_cache, providers
from freehand.runtime.agent import Agent, Cancelled
import test_subagent
from test_cache_probe import VirtualClock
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
ANTHROPIC_USAGE = {
    "input_tokens": 100,
    "cache_creation_input_tokens": 50,
    "cache_read_input_tokens": 850,
    "output_tokens": 1,
}


def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def assert_wire_prefix(original: dict, ping: dict, provider: str) -> list[dict]:
    """Compare the actual prefix bytes, allowing only the cap and Anthropic's moved automatic breakpoint."""
    key = "input" if provider == providers.RESPONSES else "messages"
    assert len(ping[key]) > len(original[key])
    suffix = copy.deepcopy(ping[key][len(original[key]):])
    expected, actual = copy.deepcopy(original), copy.deepcopy(ping)
    actual[key] = actual[key][:len(expected[key])]
    for field in ("max_tokens", "max_output_tokens", "max_completion_tokens"):
        expected.pop(field, None)
        actual.pop(field, None)
    if provider == providers.ANTHROPIC and "cache_control" in expected:
        marker = expected["cache_control"]
        actual["cache_control"] = copy.deepcopy(marker)
        if canonical(actual) == canonical(expected):
            return suffix
        for index, (before, after) in enumerate(zip(expected[key], actual[key])):
            old, new = before.get("content"), after.get("content")
            candidate = copy.deepcopy(actual)
            if isinstance(old, str) and isinstance(new, list) and len(new) == 1:
                if new[0] == {"type": "text", "text": old, "cache_control": marker}:
                    candidate[key][index]["content"] = old
                    if canonical(candidate) == canonical(expected):
                        return suffix
            if not isinstance(old, list) or not isinstance(new, list) or len(old) != len(new):
                continue
            for block_index, (old_block, new_block) in enumerate(zip(old, new)):
                if not isinstance(old_block, dict) or not isinstance(new_block, dict):
                    continue
                if "cache_control" in old_block or new_block.get("cache_control") != marker:
                    continue
                candidate = copy.deepcopy(actual)
                del candidate[key][index]["content"][block_index]["cache_control"]
                if canonical(candidate) == canonical(expected):
                    return suffix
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
    return {providers.RESPONSES: "gpt-6.1-sol", providers.CHAT: "gpt-6",
            providers.ANTHROPIC: "claude-sonnet-5-5"}[provider]


def cache_block(provider: str, **changes) -> dict:
    model = model_for(provider)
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
    h = make_session(tmp_path, srv.url, provider=provider, model=model_for(provider), auth="api_key",
                     api_key_env=ENV, reasoning_effort=effort, prompt_cache=prompt_cache, **changes)
    agent = Agent(h, keepalive_clock=clock)
    agent.log_to_stderr = False
    agent.start()
    return agent


def fake_server(provider: str, script):
    if provider == providers.RESPONSES:
        return FakeResponses(script, usage=RESPONSES_USAGE)
    if provider == providers.CHAT:
        return FakeChat(script, usage=CHAT_USAGE)
    return FakeAnthropic(script, usage=ANTHROPIC_USAGE)


def reply_script(provider: str, text: str):
    if provider == providers.RESPONSES:
        return [say(text)]
    if provider == providers.CHAT:
        return {"content": text}
    return [anthropic_text(text)]


def tool_script(provider: str, command: str, *, earlier=True):
    first = reply_script(provider, "earlier")
    if provider == providers.RESPONSES:
        pending = [call("bash", 1, command=command)]
    elif provider == providers.CHAT:
        pending = {"tool_calls": [("bash", {"command": command})]}
    else:
        pending = [tool_use("bash", 1, command=command)]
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


def assert_clean_transcript(agent: Agent, before: bytes):
    assert (agent.h / "transcript.json").read_bytes() == before
    assert "[in progress]" not in json.dumps(agent.items)


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT, providers.ANTHROPIC])
@pytest.mark.parametrize("effort", ["low", "none"])
def test_pending_bash_preserves_exact_prefix_native_markers_and_primary_effort(
        tmp_path, monkeypatch, provider, effort):
    """Measured minimal effort must not raise none/off, move native markers, or alter the cached logical prefix."""
    barrier = SocketBarrier()
    srv = fake_server(provider, tool_script(provider, barrier.command))
    clock = VirtualClock(paused=True)
    pool = ThreadPoolExecutor(max_workers=1)
    agent = make_agent(tmp_path, monkeypatch, srv, provider, effort, clock)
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
        expected_id = {providers.RESPONSES: "call_bash_1", providers.CHAT: "call_1_0",
                       providers.ANTHROPIC: "toolu_bash_1"}[provider]
        assert expected_id in json.dumps(suffix)
        if provider == providers.ANTHROPIC:
            native = [block for message in original["messages"] if isinstance(message.get("content"), list)
                      for block in message["content"] if isinstance(block, dict) and "cache_control" in block]
            assert native, "the second real Anthropic request must contain an earlier native breakpoint"
        assert_clean_transcript(agent, before)
        assert (agent.h / ".state" / "meta.json").read_bytes() == meta_before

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
