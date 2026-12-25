"""Kimi Coding cost resolution, wire accounting, keep-alive pricing, and child usage regressions."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from edit_helpers import journal_records
from fake_providers import FakeChat, _sse, _Server
from fakes import make_session, meta
from freehand.runtime import providers, subagent_usage
from freehand.runtime.agent import Agent
from test_cache_probe import VirtualClock
from test_keepalive import KeepAliveEvents, cache_block
from test_provider_http import route_https_to_loopback

KIMI_BASE = "https://api.kimi.ai/coding/v1"
KIMI_ENV = "FH_KIMI_ACCOUNTING_KEY"
MOONSHOT_BASE = "https://api.moonshot.ai/v1"
PROMPT_TOKENS = 10_000
CACHED_TOKENS = 2_000
WRITE_TOKENS = 1_000
OUTPUT_TOKENS = 1_000

CHAT_USAGE = {
    "prompt_tokens": PROMPT_TOKENS,
    "completion_tokens": OUTPUT_TOKENS,
    "prompt_tokens_details": {"cached_tokens": CACHED_TOKENS, "cache_write_tokens": WRITE_TOKENS},
}


def _cost(rates: tuple[float, float, float, float], *, plain: int = 7_000) -> float:
    inp, cached, write, out = rates
    return (plain * inp + 2_000 * cached + 1_000 * write + 1_000 * out) / 1e6


def _start(h: Path) -> Agent:
    agent = Agent(h)
    agent.log_to_stderr = False
    agent.start()
    return agent


def _kimi_session(root: Path, api_base: str, model: str, **extra) -> Path:
    options = {
        "provider": providers.CHAT,
        "model": model,
        "auth": "api_key",
        "api_key_env": KIMI_ENV,
        "status_line": False,
        "pricing_per_token": None,
    }
    options.update(extra)
    return make_session(root, api_base, **options)


def _call_rows(h: Path) -> list[dict]:
    return journal_records(h, "model_call")


@pytest.mark.parametrize("stream", [False, True])
def test_kimi_coding_flash_price_endpoint_variants_and_streaming(tmp_path, monkeypatch, stream):
    monkeypatch.setenv(KIMI_ENV, "fixture-kimi-key")
    bases = [
        "https://api.kimi.ai/coding/v1",
        "https://api.kimi.ai/coding/v1/",
        "https://api.kimi.ai:443/coding/v1",
        "https://api.kimi.ai:443/coding/v1/",
    ]
    entry = {"content": "priced reply"} if stream else ("json", {"content": "priced reply"})
    srv = FakeChat([entry] * len(bases), usage=CHAT_USAGE)
    route_https_to_loopback(srv, monkeypatch, host="api.kimi.ai")
    expected = _cost((0.30, 0.006, 0.30, 1.20))
    try:
        for index, base in enumerate(bases):
            h = _kimi_session(tmp_path / f"case-{index}", base, "k3.2-flash", stream=stream)
            agent = _start(h)
            assert agent.submit("price this") == ("replied", "priced reply")
            saved = meta(h)
            assert saved["cost_known"] is True
            assert saved["cost_usd"] == pytest.approx(expected, abs=1e-9)
            assert saved["run_cost_usd"] == pytest.approx(expected, abs=1e-9)
            assert saved["input_tokens"] == PROMPT_TOKENS and saved["output_tokens"] == OUTPUT_TOKENS
            row = _call_rows(h)[-1]
            assert row["cost_usd"] == pytest.approx(expected, abs=1e-9)
            assert row["model"] == "k3.2-flash" and row["request_model"] == "k3.2-flash"
            assert row["input_tokens"] == PROMPT_TOKENS and row["output_tokens"] == OUTPUT_TOKENS
            assert row["cached_tokens"] == CACHED_TOKENS and row["cache_write_tokens"] == WRITE_TOKENS
    finally:
        srv.close()
    assert srv.paths == ["/coding/v1/chat/completions"] * len(bases)
    assert all(body["model"] == "k3.2-flash" and body["stream"] is stream for body in srv.requests)


@pytest.mark.parametrize(("model", "rates"), [
    ("k3.2-flash", (0.30, 0.006, 0.30, 1.20)),
    ("k3.1-pro", (2.0, 0.2, 2.0, 10.0)),
    ("k3.1-pro-highspeed", (4.0, 0.2, 4.0, 20.0)),
    ("k3", (3.0, 0.3, 3.0, 15.0)),
    ("k3-256k", (3.0, 0.3, 3.0, 15.0)),
    ("kimi-for-coding", (0.95, 0.19, 0.95, 4.0)),
    ("kimi-for-coding-highspeed", (1.9, 0.38, 1.9, 8.0)),
])
def test_kimi_coding_seven_model_table_via_agent(tmp_path, monkeypatch, model, rates):
    monkeypatch.setenv(KIMI_ENV, "fixture-kimi-key")
    srv = FakeChat([{"content": "ok"}], usage=CHAT_USAGE)
    route_https_to_loopback(srv, monkeypatch, host="api.kimi.ai")
    try:
        h = _kimi_session(tmp_path, KIMI_BASE, model, stream=False)
        agent = _start(h)
        assert agent.submit("hello")[0] == "replied"
    finally:
        srv.close()
    saved = meta(h)
    expected = _cost(rates)
    assert saved["cost_known"] is True
    assert saved["cost_usd"] == pytest.approx(expected, abs=1e-9)
    assert _call_rows(h)[-1]["cost_usd"] == pytest.approx(expected, abs=1e-9)
    assert srv.requests[0]["model"] == model


def test_kimi_coding_pricing_cache_aliases_plan_rows_and_cache_write(tmp_path, isolated_home):
    """Agent.account bills nonzero catalog cache rates, scales base-only HS, and prefers exact HS rows."""
    isolated_home.mkdir(parents=True, exist_ok=True)
    usage = {
        "input_tokens": PROMPT_TOKENS, "output_tokens": OUTPUT_TOKENS,
        "input_tokens_details": {"cached_tokens": CACHED_TOKENS, "cache_write_tokens": WRITE_TOKENS},
    }

    def accounted(case: str, model: str, rates: tuple[float, float, float, float]) -> None:
        h = _kimi_session(tmp_path / case, KIMI_BASE, model)
        agent = _start(h)
        agent.account({"usage": usage})
        expected = _cost(rates)
        assert agent.meta["cost_known"] is True
        assert agent.meta["cost_usd"] == pytest.approx(expected, abs=1e-9)
        assert _call_rows(h)[-1]["cost_usd"] == pytest.approx(expected, abs=1e-9)

    def write_catalog(catalog: dict) -> None:
        (isolated_home / "models.json").write_text(json.dumps(catalog), encoding="utf-8")

    # * Zero-rate subscription plan rows cannot price API-equivalent calls, so flash uses its table fallback.
    write_catalog({
        "models": {
            "k3.2-flash": {"pricing": {"input": 0, "cached_input": 0, "output": 0, "cache_write": 0}},
            "moonshotai/kimi-for-coding": {"pricing": {"input": 3e-6, "cached_input": 0.3e-6, "output": 20e-6}},
        },
    })
    accounted("flash-zero-plan", "k3.2-flash", (0.30, 0.006, 0.30, 1.20))
    accounted("normalized-cache", "kimi-for-coding", (3.0, 0.3, 3.0, 20.0))

    # * API cache rates come from prompt_cache_pricing without competing same-key model entries to order sources.
    write_catalog({
        "prompt_cache_pricing": {
            "api.moonshot.ai": {
                "kimi-for-coding": {"input": 1.4e-6, "cached_input": 0.14e-6, "output": 6e-6},
            },
        },
    })
    accounted("api-cache", "kimi-for-coding", (1.4, 0.14, 1.4, 6.0))

    # * A base-only cache row estimates Highspeed at 2x; an exact Highspeed row must override that competing base.
    base_only_pro = {"input": 3e-6, "cached_input": 0.3e-6, "output": 20e-6}
    exact_hs = {"input": 7.5e-6, "cached_input": 1.25e-6, "output": 30e-6}
    write_catalog({
        "models": {
            "kimi-k3.1-pro": {"pricing": base_only_pro},
            "kimi-k3.1-pro-highspeed": {"pricing": exact_hs},
        },
    })
    accounted("derived-hs-competing", "k3.1-pro-highspeed", (7.5, 1.25, 7.5, 30.0))

    write_catalog({"models": {"kimi-k3.1-pro": {"pricing": base_only_pro}}})
    accounted("derived-hs-base-only", "k3.1-pro-highspeed", (6.0, 0.6, 6.0, 40.0))


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(("case", "override", "extra_usage", "expected"), [
    ("override_beats_reported", {"input": 1e-5, "cached_input": 1e-6, "output": 2e-5},
     {"cost_usd": 0.5}, 0.102),
    ("zero_override_beats_reported", {"input": 0, "cached_input": 0, "output": 0},
     {"cost_usd": 0.5}, 0.0),
    ("reported_cost_usd_zero_beats_cost", None,
     {"cost_usd": 0, "cost": 0.5}, 0.0),
    ("reported_cost_field_fallback", None,
     {"cost": 0.012345}, 0.012345),
])
def test_kimi_coding_reported_and_override_priority(
        tmp_path, monkeypatch, stream, case, override, extra_usage, expected):
    monkeypatch.setenv(KIMI_ENV, "fixture-kimi-key")
    wire_usage = {**CHAT_USAGE, **extra_usage}
    entry = ("json", {"content": "ok"}) if not stream else {"content": "ok"}
    srv = FakeChat([entry], usage=wire_usage)
    route_https_to_loopback(srv, monkeypatch, host="api.kimi.ai")
    try:
        h = _kimi_session(tmp_path, KIMI_BASE, "k3.2-flash", stream=stream, pricing_per_token=override)
        agent = _start(h)
        assert agent.submit(case)[0] == "replied"
    finally:
        srv.close()
    saved = meta(h)
    assert saved["cost_known"] is True
    assert saved["cost_usd"] == pytest.approx(expected, abs=1e-9)
    assert _call_rows(h)[-1]["cost_usd"] == pytest.approx(expected, abs=1e-9)


@pytest.mark.parametrize(("label", "api_base", "model", "extra", "expected_cost"), [
    ("wrong_path_on_kimi_host", "https://api.kimi.ai/v1", "k3.2-flash", {}, None),
    ("nested_suffix_not_coding_base", "https://api.kimi.ai/coding/v1/extra", "k3.2-flash", {}, None),
    ("moonshot_keeps_legacy_pricing", MOONSHOT_BASE, "kimi-k3", {}, _cost((2.0, 0.2, 3.0, 10.0))),
    ("request_extra_model_on_wire_and_cost", KIMI_BASE, "k3.2-flash",
     {"request_extra": {"model": "k3.1-pro"}}, _cost((2.0, 0.2, 2.0, 10.0))),
])
def test_kimi_coding_endpoint_scope_and_request_model(
        tmp_path, monkeypatch, label, api_base, model, extra, expected_cost):
    monkeypatch.setenv(KIMI_ENV, "fixture-kimi-key")
    srv = FakeChat([{"content": "ok"}], usage=CHAT_USAGE)
    _route_multiple_hosts(srv, monkeypatch, {"api.kimi.ai", "api.moonshot.ai"})
    try:
        h = _kimi_session(tmp_path, api_base, model, stream=True, api_key_env=KIMI_ENV, **extra)
        agent = _start(h)
        assert agent.submit(label)[0] == "replied"
    finally:
        srv.close()
    saved = meta(h)
    if expected_cost is None:
        assert saved["cost_known"] is False and _call_rows(h)[-1]["cost_usd"] is None
    else:
        assert saved["cost_known"] is True
        assert saved["cost_usd"] == pytest.approx(expected_cost, abs=1e-9)
    expected_model = (extra.get("request_extra") or {}).get("model", model)
    assert srv.requests[0]["model"] == expected_model
    if expected_cost is not None:
        assert _call_rows(h)[-1]["request_model"] == expected_model


@pytest.mark.parametrize("cost_field", ["cost_usd", "cost"])
def test_kimi_coding_split_sse_usage_chunks(tmp_path, monkeypatch, cost_field):
    """A token usage chunk followed by a cost-only chunk keeps token counts and bills the reported USD amount."""
    monkeypatch.setenv(KIMI_ENV, "fixture-kimi-key")

    def respond(handler, _k, body):
        events = [
            {"model": body["model"], "choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"}}]},
            {"model": body["model"], "choices": [], "usage": {
                "prompt_tokens": PROMPT_TOKENS,
                "prompt_tokens_details": {"cached_tokens": CACHED_TOKENS, "cache_write_tokens": WRITE_TOKENS},
            }},
            {"model": body["model"], "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
             "usage": {"completion_tokens": OUTPUT_TOKENS, cost_field: 0.0042}},
            "[DONE]",
        ]
        _sse(handler, [(None, event) for event in events])

    srv = _Server(respond)
    route_https_to_loopback(srv, monkeypatch, host="api.kimi.ai")
    try:
        h = _kimi_session(tmp_path, KIMI_BASE, "k3.2-flash", stream=True)
        agent = _start(h)
        assert agent.submit("split usage")[0] == "replied"
    finally:
        srv.close()
    saved = meta(h)
    assert saved["input_tokens"] == PROMPT_TOKENS and saved["output_tokens"] == OUTPUT_TOKENS
    assert saved["cached_tokens"] == CACHED_TOKENS and saved["cache_write_tokens"] == WRITE_TOKENS
    assert saved["cost_known"] is True and saved["cost_usd"] == pytest.approx(0.0042, abs=1e-9)


def _route_multiple_hosts(srv, monkeypatch, hosts):
    import socket
    import ssl

    allowed = set(hosts)
    connect = socket.create_connection

    def loopback(address, *args, **kwargs):
        if address[0] in allowed and address[1] == 443:
            address = srv.httpd.server_address
        else:
            assert address[0] == "127.0.0.1", f"unexpected external connection {address[0]}"
        return connect(address, *args, **kwargs)

    def unwrap(_context, sock, *, server_hostname=None, **_kwargs):
        assert server_hostname in allowed
        return sock

    monkeypatch.setattr(socket, "create_connection", loopback)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", unwrap)
    monkeypatch.setenv("no_proxy", ",".join(sorted(allowed)))
    monkeypatch.setenv("NO_PROXY", ",".join(sorted(allowed)))


@pytest.mark.parametrize("api_base", ["https://api.kimi.ai/coding/v1/", "https://api.kimi.ai:443/coding/v1/"])
def test_kimi_coding_keepalive_prices_and_index_free_tail(tmp_path, monkeypatch, api_base):
    """Ping uses flash estimate or reported USD (including zero) or explicit override, and sends no index field."""
    monkeypatch.setenv(KIMI_ENV, "fixture-kimi-key")
    main_details = [{"type": "reasoning.text", "text": "r", "index": 0, "signature": "sig"}]
    scenarios = [
        ("estimated", None, None),
        ("reported", None, 0.0042),
        ("reported_zero", None, 0.0),
        ("override", {"input": 2e-5, "cached_input": 1e-6, "output": 5e-5}, 0.05),
    ]
    script = []
    remaining: list[dict] = []
    for _label, _override, reported in scenarios:
        script.append({"content": "warm reply", "reasoning_details": main_details})
        script.append({"content": "ping reply"})
        main_usage = {"prompt_tokens": 5_000, "completion_tokens": 20,
                      "prompt_tokens_details": {"cached_tokens": 0}}
        ping_usage = {"prompt_tokens": 2_000, "completion_tokens": 1,
                      "prompt_tokens_details": {"cached_tokens": 1_500}}
        if reported is not None:
            ping_usage["cost_usd"] = reported
        remaining.extend((main_usage, ping_usage))

    def pop_usage(_body):
        return remaining.pop(0)

    srv = FakeChat(script, usage=pop_usage)
    _route_multiple_hosts(srv, monkeypatch, {"api.kimi.ai"})
    try:
        for label, override, reported in scenarios:
            before_queue = len(remaining)
            block, _ = cache_block(providers.CHAT, model="k3.2-flash")
            root = tmp_path / label / ("port443" if ":443" in api_base else "plain")
            h = _kimi_session(root, api_base, "k3.2-flash", pricing_per_token=override, prompt_cache=block)
            clock = VirtualClock(paused=True)
            agent = Agent(h, keepalive_clock=clock)
            agent.log_to_stderr = False
            agent.start()
            agent.keepalive_idle = True
            events = KeepAliveEvents(agent)
            token = f"warm-{label}"
            try:
                assert agent.submit("start warming")[0] == "replied"
                agent.keepalive.complete(token)
                assert agent.keepalive.state()["eligible"] is True
                before_meta = (h / ".state" / "meta.json").read_bytes()
                agent.keepalive.idle(token)
                next_in = agent.keepalive.state()["next_in_s"]
                assert next_in is not None
                clock.advance(next_in + 0.01)
                expected_active = label != "reported"
                settled = events.wait(pings=1, in_flight=False, active=expected_active)
            finally:
                agent.keepalive.close()
                clock.advance(0)

            rows = [row for row in journal_records(h, "keepalive") if row.get("dispatched")]
            assert len(rows) == 1
            row = rows[0]
            assert row["model"] == "k3.2-flash"
            assert (h / ".state" / "meta.json").read_bytes() == before_meta
            assert len(remaining) == before_queue - 2
            assert settled["pings"] == 1 and settled["in_flight"] is False
            if label == "estimated":
                expected_cost = 500 * 0.30e-6 + 1500 * 0.006e-6 + 1 * 1.20e-6
                assert row["cost_source"] == "estimated"
                assert row["cost_usd"] == pytest.approx(expected_cost, abs=1e-9)
                assert settled["active"] is True and settled["reason"] is None
                assert settled["cost_usd"] == pytest.approx(expected_cost, abs=1e-9)
            elif label == "reported":
                # * Prefix.limit() is 0.8 * 5000 * (0.30e-6 - 0.006e-6) = 0.001176 USD, below 0.0042 reported USD.
                budget = 0.8 * 5000 * (0.30e-6 - 0.006e-6)
                assert row["cost_source"] == "reported" and row["cost_usd"] == pytest.approx(0.0042, abs=1e-9)
                assert settled["active"] is False and settled["eligible"] is False
                assert settled["reason"] == "cost_limit" and settled["cost_usd"] == pytest.approx(0.0042, abs=1e-9)
                assert settled["reported_usd"] == pytest.approx(0.0042, abs=1e-9)
                assert settled["budget_usd"] == pytest.approx(budget, abs=1e-9)
            elif label == "reported_zero":
                assert row["cost_source"] == "reported" and row["cost_usd"] == 0
                assert settled["active"] is True and settled["cost_usd"] == 0 and settled["reported_usd"] == 0
            else:
                expected_cost = 500 * 2e-5 + 1500 * 1e-6 + 1 * 5e-5
                assert row["cost_source"] == "estimated"
                assert row["cost_usd"] == pytest.approx(expected_cost, abs=1e-9)
                assert settled["active"] is True and settled["estimated_usd"] == pytest.approx(expected_cost, abs=1e-9)

            ping_body = srv.requests[-1]
            wire_details = [d for m in ping_body["messages"] if m.get("role") == "assistant"
                            for d in (m.get("reasoning_details") or []) if isinstance(d, dict)]
            assert wire_details and all("index" not in d for d in wire_details)
            assert any(d.get("signature") == "sig" for d in wire_details)
        assert remaining == []
    finally:
        srv.close()
    assert all(path == "/coding/v1/chat/completions" for path in srv.paths)


def test_kimi_coding_child_session_usage_feeds_team_cost(tmp_path, monkeypatch):
    """A real in-process child on k3.2-flash yields known meta cost consumed by delegation and team totals."""
    monkeypatch.setenv(KIMI_ENV, "fixture-kimi-key")
    srv = FakeChat([{"content": "child answer"}, {"content": "root answer"}], usage=CHAT_USAGE)
    route_https_to_loopback(srv, monkeypatch, host="api.kimi.ai")
    try:
        child_root = _kimi_session(tmp_path / "child", KIMI_BASE, "k3.2-flash")
        child = _start(child_root)
        assert child.submit("child task") == ("replied", "child answer")
        child_meta = meta(child_root)
        assert child_meta["cost_known"] is True and child_meta["cost_usd"] > 0

        usage = subagent_usage.read("Freehand", child_root / "log" / "journal.jsonl",
                                    child.meta["session_id"], child_root / ".state" / "meta.json")
        assert usage["cost_known"] is True and usage["cost_usd"] == pytest.approx(child_meta["cost_usd"])

        root_h = _kimi_session(tmp_path / "root", KIMI_BASE, "k3.2-flash")
        parent = _start(root_h)
        assert parent.submit("root task") == ("replied", "root answer")
        parent.journal("subagent_job", state="terminal", job_id="job-kimi-child",
                       duration_s=2.5, usage=usage)
        totals = parent.subagent_totals(persist=True)
    finally:
        srv.close()

    assert totals["subagents_unpriced_count"] == 0 and totals["subagents_priced_count"] == 1
    assert totals["subagents_cost_known"] is True
    breakdown = subagent_usage.breakdown(parent.meta, totals)
    assert breakdown["team_cost_known"] is True
    assert breakdown["team_cost_usd"] == pytest.approx(meta(root_h)["cost_usd"] + child_meta["cost_usd"], abs=1e-9)
