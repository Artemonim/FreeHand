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
            assert len(remaining) == before_queue - 2
            assert settled["pings"] == 1 and settled["in_flight"] is False
            expected_cost = reported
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

            # * Only the independent ping projection can change the committed conversation snapshot.
            expected_meta = {
                **json.loads(before_meta),
                "keepalive_pings": 1, "keepalive_unknown_pings": 0,
                "keepalive_cost_usd": round(expected_cost, 9), "keepalive_cost_known": True,
                "keepalive_cost_lower_bound": False, "keepalive_cost_at_api_prices": True,
                "keepalive_input_tokens": 2_000, "keepalive_cached_tokens": 1_500,
                "keepalive_cache_write_tokens": 0, "keepalive_output_tokens": 1, "keepalive_reasoning_tokens": 0,
            }
            expected_bytes = (json.dumps(expected_meta, indent=1, ensure_ascii=False) + "\n").encode("utf-8")
            assert (h / ".state" / "meta.json").read_bytes() == expected_bytes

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


# * Contract symbol from docs/config.md: `≈` marks subscription usage estimated at API prices.
_MARKER_ENV_METERED = "FH_KIMI_METERED_KEY"
_MARKER_USAGE = {
    "prompt_tokens": 100_000,
    "completion_tokens": 10_000,
    "prompt_tokens_details": {"cached_tokens": 20_000, "cache_write_tokens": 5_000},
}
# * Published per-million-token rates: Kimi flash (0.30, 0.006, 0.30, 1.20), metered Moonshot k3 (2, 0.2, 3, 10).
_KIMI_STEP_USD = (75_000 * 0.30 + 20_000 * 0.006 + 5_000 * 0.30 + 10_000 * 1.20) / 1e6
_METERED_STEP_USD = (75_000 * 2.0 + 20_000 * 0.2 + 5_000 * 3.0 + 10_000 * 10.0) / 1e6


def _marker_profiles(home: Path, active: str) -> None:
    from freehand import connections

    profiles = {
        "kimi": {"provider": providers.CHAT, "api_base": KIMI_BASE, "model": "k3.2-flash",
                 "auth": "api_key", "api_key_env": KIMI_ENV},
        "metered": {"provider": providers.CHAT, "api_base": MOONSHOT_BASE, "model": "kimi-k3",
                    "auth": "api_key", "api_key_env": _MARKER_ENV_METERED},
    }
    doc = {
        "connections_version": connections.SCHEMA_VERSION,
        "connections": {cid: {"name": cid, "config": cfg} for cid, cfg in profiles.items()},
        "active_connection": active,
        "session_titles": "off",
    }
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.json").write_text(json.dumps(doc), encoding="utf-8")


def _marker_session(work: Path, profile: str) -> Path:
    from fakes import BASE_TOOL_SETTINGS

    from freehand import session

    work.mkdir(parents=True, exist_ok=True)
    overrides = {
        "provider": providers.CHAT, "auth": "api_key", "stream": True, "pricing_per_token": None,
        **BASE_TOOL_SETTINGS,
    }
    if profile == "kimi":
        overrides.update(api_base=KIMI_BASE, model="k3.2-flash", api_key_env=KIMI_ENV)
    else:
        overrides.update(api_base=MOONSHOT_BASE, model="kimi-k3", api_key_env=_MARKER_ENV_METERED)
    return session.create(work, interactive=True, web=True, project=False, overrides=overrides)


def _run_controller_turn(controller, text: str) -> None:
    assert controller.send(text) == "started"
    worker = controller.worker
    assert worker is not None
    worker.join(30)
    assert not worker.is_alive(), f"turn timed out: {controller.state().get('transport_notice')}"
    assert controller.busy is False


def test_kimi_subscription_marker_survives_switch_and_resets_per_run(tmp_path, monkeypatch, isolated_home):
    """F1/T7: Kimi ≈ reaches Controller root/team/run; new API-key run drops ≈ on run_cost only."""
    from contextlib import closing

    from freehand import control

    monkeypatch.setenv(KIMI_ENV, "fixture-kimi-subscription-key")
    monkeypatch.setenv(_MARKER_ENV_METERED, "fixture-metered-api-key")
    _marker_profiles(isolated_home, "kimi")
    srv = FakeChat([
        {"tool_calls": [("bash", {"command": "echo accounting-probe"})]},
        {"content": "kimi done"},
        {"content": "metered done"},
    ], usage=_MARKER_USAGE)
    _route_multiple_hosts(srv, monkeypatch, {"api.kimi.ai", "api.moonshot.ai"})
    work = tmp_path / "work"
    d = _marker_session(work, "kimi")
    try:
        with closing(control.Controller(d, work)) as c1:
            _run_controller_turn(c1, "priced kimi turn with a tool step")
            saved = meta(d)
            kimi_run = round(2 * _KIMI_STEP_USD, 6)
            assert saved["cost_known"] is True and saved["model_calls"] == 2
            assert saved["run_cost_usd"] == pytest.approx(kimi_run, abs=1e-9)
            usage = c1.usage()
            snapshot = c1.state()
            assert usage["root_cost_usd"] == pytest.approx(kimi_run, abs=1e-9)
            assert all(text.startswith("≈") for text in (
                usage["root_cost_text"], usage["team_cost_text"], usage["run_cost"], usage["cost"],
                snapshot["root_cost_text"], snapshot["team_cost_text"],
            )), {k: usage[k] for k in ("root_cost_text", "team_cost_text", "run_cost", "cost")}

            c1.configure("route", {"connection_id": "metered", "model": "kimi-k3"})
            assert c1.agent.cfg["api_base"] == MOONSHOT_BASE and c1.agent.cfg["model"] == "kimi-k3"
            assert c1.usage()["root_cost_usd"] == pytest.approx(kimi_run, abs=1e-9)

        # * Reopen on the metered route so lifetime provenance cannot rely on an in-memory config guess.
        with closing(control.Controller(d, work)) as c2:
            before = c2.usage()
            assert before["root_cost_text"].startswith("≈") and before["team_cost_text"].startswith("≈"), before
            _run_controller_turn(c2, "new metered api-key run")
            saved = meta(d)
            lifetime = round(2 * _KIMI_STEP_USD + _METERED_STEP_USD, 6)
            assert saved["model_calls"] == 3 and saved["run_cost_usd"] == pytest.approx(_METERED_STEP_USD, abs=1e-9)
            usage = c2.usage()
            snapshot = c2.state()
            assert usage["root_cost_usd"] == pytest.approx(lifetime, abs=1e-9)
            assert usage["team_cost_usd"] == pytest.approx(lifetime, abs=1e-9)
            assert usage["root_cost_text"].startswith("≈") and usage["team_cost_text"].startswith("≈"), usage
            assert snapshot["root_cost_text"].startswith("≈") and snapshot["team_cost_text"].startswith("≈")
            assert usage["run_cost"] and "≈" not in usage["run_cost"] and usage["run_cost"].startswith("$"), usage
    finally:
        srv.close()
    assert srv.paths == [
        "/coding/v1/chat/completions", "/coding/v1/chat/completions", "/v1/chat/completions",
    ]


def test_metered_api_key_session_has_no_approx_marker_or_cfg_guess(tmp_path, monkeypatch, isolated_home):
    """Clean API-key charges stay unmarked, including right after switching cfg to Kimi before a Kimi call."""
    from contextlib import closing

    from freehand import control

    monkeypatch.setenv(KIMI_ENV, "fixture-kimi-subscription-key")
    monkeypatch.setenv(_MARKER_ENV_METERED, "fixture-metered-api-key")
    _marker_profiles(isolated_home, "metered")
    srv = FakeChat([{"content": "metered first"}, {"content": "kimi second"}], usage=_MARKER_USAGE)
    _route_multiple_hosts(srv, monkeypatch, {"api.kimi.ai", "api.moonshot.ai"})
    work = tmp_path / "work"
    d = _marker_session(work, "metered")
    try:
        with closing(control.Controller(d, work)) as c:
            _run_controller_turn(c, "pure metered api-key turn")
            pure = c.usage()
            assert pure["root_cost_usd"] == pytest.approx(_METERED_STEP_USD, abs=1e-9)
            assert all(text.startswith("$") and "≈" not in text for text in (
                pure["root_cost_text"], pure["team_cost_text"], pure["run_cost"], pure["cost"],
            )), {k: pure[k] for k in ("root_cost_text", "team_cost_text", "run_cost", "cost")}

            c.configure("route", {"connection_id": "kimi", "model": "k3.2-flash"})
            assert providers.kimi_coding(c.agent.cfg)
            # * Current cfg/model alone cannot retroactively label a past metered charge.
            switched_only = c.usage()
            assert switched_only["root_cost_usd"] == pytest.approx(_METERED_STEP_USD, abs=1e-9)
            assert "≈" not in switched_only["root_cost_text"] and "≈" not in switched_only["team_cost_text"]

            _run_controller_turn(c, "priced kimi turn after metered history")
            mixed = c.usage()
            mixed_total = round(_METERED_STEP_USD + _KIMI_STEP_USD, 6)
            assert mixed["root_cost_usd"] == pytest.approx(mixed_total, abs=1e-9)
            assert meta(d)["run_cost_usd"] == pytest.approx(_KIMI_STEP_USD, abs=1e-9)
            assert all(text.startswith("≈") for text in (
                mixed["root_cost_text"], mixed["team_cost_text"], mixed["run_cost"],
            )), {k: mixed[k] for k in ("root_cost_text", "team_cost_text", "run_cost")}
    finally:
        srv.close()
    assert srv.paths == ["/v1/chat/completions", "/coding/v1/chat/completions"]


def _t6_root_session(work: Path, *, api_base: str, model: str, api_key_env: str) -> Path:
    from fakes import BASE_TOOL_SETTINGS

    from freehand import session

    work.mkdir(parents=True, exist_ok=True)
    overrides = {
        "provider": providers.CHAT, "auth": "api_key", "stream": True, "pricing_per_token": None,
        "api_base": api_base, "model": model, "api_key_env": api_key_env,
        **BASE_TOOL_SETTINGS,
    }
    h = session.create(work, interactive=True, project=False, overrides=overrides)
    (h / ".state").mkdir(parents=True, exist_ok=True)
    return h


def test_t6_real_kimi_root_and_keepalive_api_estimates_reach_textutil_export_and_stats(
        tmp_path, monkeypatch):
    """Real Kimi Chat root and ping charges show ≈ at API prices in textutil, HTML and stats without mixing."""
    from test_keepalive_accounting import _keepalive_cards, _root_cost_card

    from freehand import export, stats, textutil

    monkeypatch.setenv(KIMI_ENV, "fixture-kimi-subscription-key")
    root_usage = {
        "prompt_tokens": PROMPT_TOKENS, "completion_tokens": OUTPUT_TOKENS,
        "prompt_tokens_details": {"cached_tokens": CACHED_TOKENS, "cache_write_tokens": WRITE_TOKENS},
    }
    ping_usage = {
        "prompt_tokens": 2_000, "completion_tokens": 1,
        "prompt_tokens_details": {"cached_tokens": 1_500, "cache_write_tokens": 0},
    }
    queued_usage = [root_usage, ping_usage]
    srv = FakeChat([{"content": "kimi root reply"}, {"content": "kimi keepalive reply"}],
                   usage=lambda _body: queued_usage.pop(0))
    route_https_to_loopback(srv, monkeypatch, host="api.kimi.ai")
    block, _ = cache_block(providers.CHAT, model="k3.2-flash")
    h = _t6_root_session(tmp_path / "work", api_base=KIMI_BASE, model="k3.2-flash", api_key_env=KIMI_ENV)
    cfg_path = h / "config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["prompt_cache"] = block
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    clock = VirtualClock(paused=True)
    agent = Agent(h, keepalive_clock=clock)
    agent.log_to_stderr = False
    agent.start()
    agent.keepalive_idle = True
    events = KeepAliveEvents(agent)
    try:
        assert agent.submit("price on kimi coding")[0] == "replied"
        root_only = meta(h)
        root_expected = _cost((0.30, 0.006, 0.30, 1.20))
        assert root_only["cost_usd"] == pytest.approx(root_expected, abs=1e-9)
        assert root_only["cost_known"] is True

        token = "t6-kimi-warm"
        agent.keepalive.complete(token)
        agent.keepalive.idle(token)
        next_in = agent.keepalive.state()["next_in_s"]
        clock.advance((next_in if next_in is not None else 60) + 1.0)
        events.wait(pings=1, in_flight=False)

        saved = meta(h)
        assert saved["cost_usd"] == pytest.approx(root_expected, abs=1e-9)  # * root charge not mixed with ping
        assert saved["keepalive_pings"] == 1 and saved["keepalive_cost_at_api_prices"] is True
        ping_cost = 500 * 0.30e-6 + 1_500 * 0.006e-6 + 1 * 1.20e-6
        assert saved["keepalive_cost_usd"] == pytest.approx(round(ping_cost, 9), abs=1e-9)

        cost_text = textutil.cost_text(agent, long=True)
        assert cost_text.startswith("≈$") and "at API prices" in cost_text
        assert textutil.cost_text(agent, long=False).startswith("≈$")

        page = export.export_html(h)
        root_card = _root_cost_card(page)
        assert root_card[1].startswith("≈$") and "at API prices" in root_card[0]
        ping_cards = _keepalive_cards(page)
        assert len(ping_cards) == 1 and ping_cards[0][1].startswith("≈$")

        by: dict = {}
        stats.freehand(0, by)
        root_groups = {k: v for k, v in by.items() if k.startswith("Freehand|")}
        assert len(root_groups) == 1
        root_group = next(iter(root_groups.values()))
        assert root_group.cost == pytest.approx(root_expected, abs=1e-9) and root_group.at_api_prices is True
        ping_group = by[f"{stats.KEEPALIVE}|"]
        assert ping_group.cost == pytest.approx(round(ping_cost, 9), abs=1e-9) and ping_group.at_api_prices is True
        report_lines = stats.report(by, False)
        freehand_line = next(line for line in report_lines if line.startswith("Freehand"))
        keepalive_line = next(line for line in report_lines if line.startswith(stats.KEEPALIVE))
        assert "≈$" in freehand_line and "≈$" in keepalive_line
    finally:
        clock.advance(1000)
        agent.keepalive.close()
        agent.cancel()
        clock.advance(0)
        srv.close()


def test_t6_metered_switch_and_metered_only_have_expected_markers(tmp_path, monkeypatch, isolated_home):
    """Lifetime ≈ follows a prior Kimi charge; pure API-key runs stay unmarked in text, HTML and stats."""
    from contextlib import closing

    from test_keepalive_accounting import _root_cost_card

    from freehand import control, export, stats, textutil

    monkeypatch.setenv(KIMI_ENV, "fixture-kimi-subscription-key")
    monkeypatch.setenv(_MARKER_ENV_METERED, "fixture-metered-api-key")
    _marker_profiles(isolated_home, "kimi")
    srv = FakeChat([
        {"content": "kimi reply"},
        {"content": "metered reply"},
        {"content": "metered only"},
    ], usage=_MARKER_USAGE)
    _route_multiple_hosts(srv, monkeypatch, {"api.kimi.ai", "api.moonshot.ai"})
    work = tmp_path / "work"
    d = _marker_session(work, "kimi")
    try:
        with closing(control.Controller(d, work)) as c:
            _run_controller_turn(c, "kimi subscription turn")
            c.configure("route", {"connection_id": "metered", "model": "kimi-k3"})
            _run_controller_turn(c, "metered api key turn")
            lifetime = round(_KIMI_STEP_USD + _METERED_STEP_USD, 6)
            saved = meta(d)
            assert saved["cost_usd"] == pytest.approx(lifetime, abs=1e-9)
            assert saved["run_cost_usd"] == pytest.approx(_METERED_STEP_USD, abs=1e-9)
            assert textutil.cost_text(c.agent).startswith("≈$")
            assert _root_cost_card(export.export_html(d))[1].startswith("≈$")
            by: dict = {}
            stats.freehand(0, by)
            groups = {k: v for k, v in by.items() if k.startswith("Freehand|")}
            assert len(groups) == 1
            group = next(iter(groups.values()))
            assert group.cost == pytest.approx(lifetime, abs=1e-9) and group.at_api_prices is True
            assert "≈$" in next(line for line in stats.report(by, False) if line.startswith("Freehand"))

        # * Pure metered API-key session never gains a subscription marker from model/cfg guesses.
        _marker_profiles(isolated_home, "metered")
        work2 = tmp_path / "work-metered"
        d2 = _marker_session(work2, "metered")
        with closing(control.Controller(d2, work2)) as c2:
            _run_controller_turn(c2, "metered only turn")
            assert textutil.cost_text(c2.agent).startswith("$")
            assert "≈" not in textutil.cost_text(c2.agent)
            assert "≈" not in _root_cost_card(export.export_html(d2))[1]
            by2: dict = {}
            stats.freehand(0, by2)
            pure = next(v for k, v in by2.items() if k.startswith("Freehand|") and d2.name in v.sessions)
            assert pure.at_api_prices is False
            lines = [line for line in stats.report(by2, True) if line.startswith("Freehand")]
            assert len(lines) == 2 and sum("≈" in line for line in lines) == 1
    finally:
        srv.close()
        assert srv.paths == [
            "/coding/v1/chat/completions", "/v1/chat/completions", "/v1/chat/completions",
        ]


@pytest.mark.parametrize("case", [
    "unambiguous-kimi", "multi-call-kimi", "explicit-unknown-kimi", "non-coding-api-base", "legacy-chatgpt",
])
def test_t6_legacy_kimi_stats_pricing_only_for_unambiguous_and_legacy_chatgpt(
        tmp_path, monkeypatch, case):
    """Token-only legacy estimate runs only for one proven Coding call; recorded unknowns are never repriced."""
    from test_keepalive_accounting import _root_cost_card

    from freehand import export, stats, textutil

    monkeypatch.setenv(KIMI_ENV, "fixture-kimi-key")
    if case == "legacy-chatgpt":
        h = _t6_root_session(tmp_path / "work", api_base="https://api.openai.com/v1", model="gpt-6",
                             api_key_env=KIMI_ENV)
    elif case == "non-coding-api-base":
        h = _t6_root_session(tmp_path / "work", api_base=MOONSHOT_BASE, model="k3.2-flash", api_key_env=KIMI_ENV)
    else:
        h = _t6_root_session(tmp_path / "work", api_base=KIMI_BASE, model="k3.2-flash", api_key_env=KIMI_ENV)

    m = {
        "session_id": "legacy-fixture-session",
        "turn": 1,
        "model": "gpt-6" if case == "legacy-chatgpt" else "k3.2-flash",
        "api_base": "https://api.openai.com/v1" if case == "legacy-chatgpt" else (
            MOONSHOT_BASE if case == "non-coding-api-base" else KIMI_BASE),
        "auth": "chatgpt" if case == "legacy-chatgpt" else "api_key",
        "model_calls": 2 if case == "multi-call-kimi" else 1,
        "usage_known": True,
        "input_tokens": 100_000, "cached_tokens": 20_000, "cache_write_tokens": 5_000, "output_tokens": 10_000,
    }
    if case == "explicit-unknown-kimi":
        m.update(cost_usd=None, cost_known=False)
    elif case == "legacy-chatgpt":
        m.update(cost_usd=0.25, cost_known=True, input_tokens=1000, cached_tokens=100)
    (h / ".state" / "meta.json").write_text(json.dumps(m), encoding="utf-8")

    by: dict = {}
    stats.freehand(0, by)
    groups = {k: v for k, v in by.items() if k.startswith("Freehand|")}
    assert len(groups) == 1
    group = next(iter(groups.values()))
    if case == "unambiguous-kimi":
        assert group.cost == pytest.approx(_KIMI_STEP_USD, abs=1e-9)
        assert group.cost_known is True and group.at_api_prices is True
        assert "≈$" in next(line for line in stats.report(by, False) if line.startswith("Freehand"))
        # * Token-only legacy sessions have no recorded root charge, so text/export keep it unknown.
        assert textutil.root_cost_text(meta(h)) == "unknown"
    elif case == "legacy-chatgpt":
        assert group.cost == pytest.approx(0.25, abs=1e-9)
        assert group.cost_known is True and group.at_api_prices is True
        assert "≈$" in next(line for line in stats.report(by, False) if line.startswith("Freehand"))
        assert _root_cost_card(export.export_html(h))[1].startswith("≈$")
    else:
        assert group.cost is None and group.cost_known is False
        assert "unknown" in next(line for line in stats.report(by, False) if line.startswith("Freehand"))
        assert textutil.root_cost_text(meta(h)) == "unknown"


@pytest.mark.parametrize("subscription", ["chatgpt", "kimi-coding"], ids=["chatgpt-retry", "kimi-coding-retry"])
@pytest.mark.parametrize("run_cost", [0.0, None], ids=["zero-run-cost", "none-run-cost"])
def test_f1_01_legacy_failed_subscription_retry_does_not_label_metered_history(
        tmp_path, monkeypatch, isolated_home, subscription, run_cost):
    """F1-01: legacy error + model_retry + zero/None run cost never infers ≈ from last auth/model for lifetime/run."""
    from contextlib import closing

    from test_keepalive_accounting import _root_cost_card

    from freehand import control, export, session, textutil

    monkeypatch.setenv(KIMI_ENV, "fixture-kimi-subscription-key")
    monkeypatch.setenv(_MARKER_ENV_METERED, "fixture-metered-api-key")
    _marker_profiles(isolated_home, "metered")
    with closing(FakeChat([{"content": "metered paid call"}], usage=_MARKER_USAGE)) as srv:
        _route_multiple_hosts(srv, monkeypatch, {"api.moonshot.ai"})
        work = tmp_path / "work"
        h = _marker_session(work, "metered")
        agent = _start(h)
        try:
            assert agent.submit("paid metered turn")[0] == "replied"
            paid = meta(h)
            assert paid["cost_known"] is True and paid["cost_usd"] == pytest.approx(_METERED_STEP_USD, abs=1e-9)
            assert paid["run_cost_usd"] == pytest.approx(_METERED_STEP_USD, abs=1e-9)
        finally:
            agent.keepalive.close()
            agent.cancel()

        # * Legacy writer had no explicit provenance flags; the failed retry recorded subscription auth/model.
        legacy = dict(paid)
        legacy.pop("cost_at_api_prices", None)
        legacy.pop("run_cost_at_api_prices", None)
        legacy.update(status="error", model_retry={"id": "legacy-retry", "offset": 7}, run_cost_usd=run_cost)
        if subscription == "chatgpt":
            legacy["auth"] = "chatgpt"
        else:
            legacy.update(auth="api_key", api_base=KIMI_BASE, model="k3.2-flash")
        (h / ".state" / "meta.json").write_text(json.dumps(legacy), encoding="utf-8")

        assert subagent_usage.cost_at_api_prices(legacy) is False
        assert subagent_usage.cost_at_api_prices(legacy, run=True) is False

        # * Direct load_state path on a fresh runtime instance.
        loaded = Agent(h)
        loaded.log_to_stderr = False
        try:
            assert loaded.load_state() is True
            assert "≈" not in textutil.cost_text(loaded)
            assert textutil.cost_text(loaded).startswith("$")
            root_breakdown = subagent_usage.breakdown(loaded.meta, loaded.subagent_totals())
            assert root_breakdown["root_cost_text"].startswith("$") and "≈" not in root_breakdown["root_cost_text"]
            assert root_breakdown["root_cost_usd"] == pytest.approx(_METERED_STEP_USD, abs=1e-9)
        finally:
            loaded.keepalive.close()

        # * Export and real Controller user paths keep the metered amount without a subscription marker.
        page = export.export_html(h)
        label, value = _root_cost_card(page)
        assert "at API prices" not in label and "≈" not in value and value.startswith("$")
        with closing(control.Controller(h, Path(session.info(h)["cwd"]))) as controller:
            usage = controller.usage()
            assert usage["root_cost_usd"] == pytest.approx(_METERED_STEP_USD, abs=1e-9)
            assert "≈" not in usage["root_cost_text"] and usage["root_cost_text"].startswith("$")
            assert "≈" not in usage["cost"] and usage["cost"].startswith("$")
            assert "≈" not in controller.state()["root_cost_text"]


@pytest.mark.parametrize("case, lifetime_api, run_api", [
    ("explicit-flags-on-failed-retry", True, True),
    ("legacy-chatgpt-idle-zero-flags", True, True),
    ("legacy-chatgpt-billed-run-on-error", True, True),
], ids=["explicit-flags-win", "ordinary-legacy-chatgpt", "failed-retry-with-billed-run"])
def test_f1_01_positive_controls_keep_subscription_markers(tmp_path, monkeypatch, case, lifetime_api, run_api):
    """Explicit provenance flags and ordinary legacy chatgpt sessions still show ≈."""
    from freehand import textutil

    monkeypatch.setenv(KIMI_ENV, "fixture-kimi-key")
    h = _t6_root_session(tmp_path / "work", api_base="https://api.openai.com/v1", model="gpt-6", api_key_env=KIMI_ENV)
    m = {
        "session_id": "positive-legacy", "turn": 1, "model": "gpt-6", "auth": "chatgpt",
        "model_calls": 1, "usage_known": True, "cost_known": True, "cost_usd": 0.2, "run_cost_usd": 0.12,
        "input_tokens": 1000, "cached_tokens": 0, "cache_write_tokens": 0, "output_tokens": 50,
        "status": "idle",
    }
    if case == "explicit-flags-on-failed-retry":
        m.update(status="error", model_retry={"id": "r"}, run_cost_usd=0.0,
                 cost_at_api_prices=True, run_cost_at_api_prices=True)
    elif case == "legacy-chatgpt-billed-run-on-error":
        m.update(status="error", model_retry={"id": "r"}, run_cost_usd=0.12)
    (h / ".state" / "meta.json").write_text(json.dumps(m), encoding="utf-8")

    agent = Agent(h)
    agent.log_to_stderr = False
    try:
        assert agent.load_state() is True
        assert subagent_usage.cost_at_api_prices(agent.meta) is lifetime_api
        assert subagent_usage.cost_at_api_prices(agent.meta, run=True) is run_api
        assert textutil.cost_text(agent).startswith("≈$" if lifetime_api else "$")
        breakdown = subagent_usage.breakdown(agent.meta, agent.subagent_totals())
        assert breakdown["root_cost_text"].startswith("≈$" if lifetime_api else "$")
    finally:
        agent.keepalive.close()
