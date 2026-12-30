"""Context window: from the model list (cached) or the built-in table, in the status line and bar; overflow."""
from __future__ import annotations

import argparse
import copy
import json
import re
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler

import pytest

from fake_providers import FakeChat
from fake_ws import FakeResponsesWS
from fakes import (FakeAuth, FakeResponses, call, developer_texts, load_runtime, make_session, say, send_json,
                   transcript)
from edit_helpers import edit_transcript, expected_edit_estimate, journal_records, read_transcript, user_item
from freehand import cli, model_catalog, session, textutil
from freehand.runtime import auth, compaction as c, providers
from freehand.runtime.agent import Agent
from test_runtime import serve


def test_the_model_sees_the_window_in_its_status_line(tmp_path):
    srv = FakeResponses([[call("bash", 1, command="true")], [say("ok")]])
    try:
        h = make_session(tmp_path, srv.url, context_window=500000)
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    status = [t for t in developer_texts(transcript(h)) if "[harness] turn 1" in t][0]
    assert "prev request: 1,000/500,000 input tokens" in status


def test_benchmark_sessions_without_a_window_keep_the_old_status_line(tmp_path):
    srv = FakeResponses([[call("bash", 1, command="true")], [say("ok")]])
    try:
        h = make_session(tmp_path, srv.url)
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    status = [t for t in developer_texts(transcript(h)) if "[harness] turn 1" in t][0]
    assert "prev request: 1,000 input tokens |" in status


def test_new_sessions_take_the_window_from_the_cache_then_the_table(tmp_path, monkeypatch):
    d = session.create(tmp_path, interactive=True, overrides={"model": "gpt-6-astra"})
    assert json.loads((d / "config.json").read_text())["context_window"] == 272000
    fake = FakeAuth()
    try:
        session.refresh_models("t", fake.url + "/v1")           # the fake lists gpt-6.1-sol without a window
    finally:
        fake.close()
    cache = json.loads((session.auth.home() / "models.json").read_text())
    assert "gpt-6.1-sol" in cache["models"] and cache["fetched"] > 0
    cache["models"]["gpt-6.1-sol"]["context_window"] = 123456
    (session.auth.home() / "models.json").write_text(json.dumps(cache))
    d2 = session.create(tmp_path, interactive=True, overrides={"model": "gpt-6.1-sol"})
    assert json.loads((d2 / "config.json").read_text())["context_window"] == 123456
    assert session.context_window("unknown-model") is None


def test_an_overflow_ends_the_turn_as_context_full(tmp_path):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            send_json(self, 400, {"error": {"code": "context_length_exceeded", "type": "invalid_request_error",
                                            "message": "Your input exceeds the context window of this model."}})

    server, url = serve(Handler)
    try:
        h = make_session(tmp_path, url, context_window=272000)
        agent = load_runtime(h).Agent(h)
        agent.start()
        status, summary = agent.submit("hello")
    finally:
        server.shutdown()
        server.server_close()
    assert status == "context_full" and "272,000" in summary


FM_OVERFLOW = {"error": {"message": "The session's transcript exceeded the model's context size.",
                         "type": "server_error", "code": "500"}}


@pytest.mark.parametrize("stream", [True, False])
def test_apple_fm_overflow_is_context_full_and_not_retried(tmp_path, stream):
    # `fm serve` reports overflow as a server error: in-stream after HTTP 200, or HTTP 500 without streaming.
    # Each retry would resend the whole conversation against Apple's daily PCC quota.
    posts = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            posts.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            if not stream:
                return send_json(self, 500, FM_OVERFLOW)
            data = (b'data: {"choices":[{"index":0,"delta":{"role":"assistant"}}]}\n\n'
                    b"event: error\ndata: " + json.dumps(FM_OVERFLOW).encode() + b"\n\n")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server, url = serve(Handler)
    try:
        h = make_session(tmp_path, url, provider="openai-chat", model="pcc", auth="none", stream=stream,
                         context_window=32768)
        agent = load_runtime(h).Agent(h)
        agent.start()
        status, summary = agent.submit("hello")
    finally:
        server.shutdown()
        server.server_close()
    assert status == "context_full" and "32,768" in summary
    assert len(posts) == 1


def test_status_bar_shows_used_over_window(tmp_path):
    h = make_session(tmp_path, "http://127.0.0.1:1", context_window=500000, model="gpt-6.1-sol")
    agent = load_runtime(h).Agent(h)
    agent.start()
    agent.meta["last_context_tokens"] = 450000
    assert "prev request: 450.0K/500.0K (90%) input tokens" in textutil.status_text(agent)


def test_every_current_claude_model_through_a_gateway_has_its_window():
    # a model without a window has no context meter, and the model is never told how full its context is
    for name in ("claude-sonnet-4-6", "claude-opus-4-7", "claude-opus-4-6", "claude-opus-4-8", "claude-haiku-5-5"):
        assert session.context_window(f"gw-anthropic-{name}") == 1000000, name
    assert session.context_window("gw-anthropic-claude-haiku-4-5") == 200000


def test_every_claude_or_gpt_model_with_a_window_has_a_price():
    # The two tables are kept by hand; a model in one and not the other showed no cost (sonnet-4-6 did)
    from freehand.runtime import agent
    missing = [m for m in session.CONTEXT_WINDOWS if m.startswith(("claude-", "gpt-")) and m not in agent.PRICING]
    assert not missing, missing


# ---- local clock, run/session durations and subagent usage in the status line -------------------------------- #
BASE_WALL = 1_700_000_000.0
BASE_MONO = 1000.0


def _clocked_agent(tmp_path, monkeypatch, url):
    h = make_session(tmp_path, url)
    mod = load_runtime(h)
    clock = {"wall": BASE_WALL, "mono": BASE_MONO}
    monkeypatch.setattr(mod, "now", lambda: clock["wall"])
    monkeypatch.setattr(mod, "monotonic", lambda: clock["mono"])
    agent = mod.Agent(h)
    agent.start()
    return h, mod, agent, clock


def _status_for_turn(items, turn):
    statuses = [t for t in developer_texts(items) if t.startswith(f"[harness] turn {turn} |")]
    assert len(statuses) == 1, statuses
    return statuses[0]


def _status_clock_fields(line):
    match = re.search(r"\| (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d [+-]\d\d:\d\d) \| run ([^)]+) \(session ([^)]+)\)", line)
    assert match, line
    return match.groups()


def _expected_local(wall):
    return datetime.fromtimestamp(wall).astimezone().strftime("%Y-%m-%d %H:%M:%S %:z")


def _status_subagent_tail(line):
    match = re.search(r"\|\s+subagents\s+(\d+)\s+\(([0-9]+\.[0-9])m,\s+([^)]+)\)\s*$", line)
    assert match, line
    return match.group(1), match.group(2), match.group(3)


def test_status_line_clock_follows_wall_and_monotonic_clocks_across_submissions(tmp_path, monkeypatch):
    srv = FakeResponses([[say("one")], [say("two")]])
    try:
        h, _, agent, clock = _clocked_agent(tmp_path, monkeypatch, srv.url)
        assert agent.submit("one") == ("replied", "one")
        first = _status_for_turn(transcript(h), 1)
        expected_time = _expected_local(clock["wall"])
        assert _status_clock_fields(first) == (expected_time, "0s", "0s")
        assert "subagents" not in first

        clock["wall"] += 120.0
        clock["mono"] += 30.0
        assert agent.submit("two") == ("replied", "two")
        second = _status_for_turn(transcript(h), 2)
        expected_time = _expected_local(clock["wall"])
        assert _status_clock_fields(second) == (expected_time, "0s", "2m")
        assert "subagents" not in second
    finally:
        srv.close()


def test_new_agent_instance_resets_run_but_keeps_session_age(tmp_path, monkeypatch):
    srv = FakeResponses([[say("one")], [say("two")], [say("three")]])
    try:
        h, mod, first, clock = _clocked_agent(tmp_path, monkeypatch, srv.url)
        assert first.submit("one") == ("replied", "one")
        clock["wall"] += 120.0
        clock["mono"] += 30.0
        assert first.submit("two") == ("replied", "two")

        clock["wall"] = BASE_WALL + 3600.0
        clock["mono"] = 5000.0
        second = mod.Agent(h)
        assert second.start() is True
        assert second.submit("three") == ("replied", "three")
        status = _status_for_turn(transcript(h), 3)
        expected_time = _expected_local(clock["wall"])
        assert _status_clock_fields(status) == (expected_time, "0s", "1h")
        saved = json.loads((h / ".state" / "meta.json").read_text())
        assert saved["t0"] == BASE_WALL
        assert "_run_started" not in saved
    finally:
        srv.close()


def test_status_line_is_appended_at_each_model_step_and_run_grows_within_one_turn(tmp_path, monkeypatch):
    srv = FakeResponses([[call("bash", 1, command="true")], [say("ok")]])
    try:
        h, _, agent, clock = _clocked_agent(tmp_path, monkeypatch, srv.url)

        def advance_clock(kind, data):
            if kind == "model_call" and data.get("turn") == 2:
                clock["mono"] += 30.0

        agent.observer = advance_clock
        assert agent.submit("run one command") == ("replied", "ok")
        expected_time = _expected_local(clock["wall"])
        assert _status_clock_fields(_status_for_turn(transcript(h), 1)) == (expected_time, "0s", "0s")
        assert _status_clock_fields(_status_for_turn(transcript(h), 2)) == (expected_time, "30s", "0s")
    finally:
        srv.close()


def test_status_line_clamps_negative_clock_deltas_to_zero(tmp_path, monkeypatch):
    srv = FakeResponses([[say("one")]])
    try:
        h, _, agent, clock = _clocked_agent(tmp_path, monkeypatch, srv.url)
        assert agent.submit("one") == ("replied", "one")
        clock["wall"] = BASE_WALL - 600.0
        clock["mono"] = BASE_MONO - 600.0
        line = agent.status_line()
        expected_time = _expected_local(clock["wall"])
        assert _status_clock_fields(line) == (expected_time, "0s", "0s")
    finally:
        srv.close()


def test_disabled_status_line_keeps_notes_out_of_transcript_but_logs_the_status(tmp_path, monkeypatch):
    srv = FakeResponses([[say("ok")]])
    try:
        h = make_session(tmp_path, srv.url, status_line=False)
        mod = load_runtime(h)
        clock = {"wall": BASE_WALL, "mono": BASE_MONO}
        monkeypatch.setattr(mod, "now", lambda: clock["wall"])
        monkeypatch.setattr(mod, "monotonic", lambda: clock["mono"])
        agent = mod.Agent(h)
        agent.start()
        assert agent.submit("hello") == ("replied", "ok")
        assert not any(t.startswith("[harness] turn 1 |") for t in developer_texts(transcript(h)))
        logged = (h / "log" / "harness.log").read_text(encoding="utf-8")
        assert re.search(r"run 0s \(session 0s\)", logged)
    finally:
        srv.close()


def test_status_line_omits_subagent_suffix_at_zero(tmp_path, monkeypatch):
    _, _, agent, _ = _clocked_agent(tmp_path, monkeypatch, "http://127.0.0.1:1")
    assert "subagents" not in agent.status_line()
    agent.meta["subagents_count"] = 0
    assert "subagents" not in agent.status_line()


@pytest.mark.parametrize(("count", "duration_s", "cost_usd", "expected_minutes", "expected_price"), [
    (2, 90.0, 0.16, "1.5", "$0.16"),
    (1, 0.0, 0.0, "0.0", "$0"),
    (2, 59.0, 0.16, "1.0", "$0.16"),
])
def test_status_line_subagent_suffix_formats_known_price_and_duration(
        tmp_path, monkeypatch, count, duration_s, cost_usd, expected_minutes, expected_price):
    _, _, agent, _ = _clocked_agent(tmp_path, monkeypatch, "http://127.0.0.1:1")
    agent.meta.update(subagents_count=count, subagents_duration_s=duration_s,
                      subagents_cost_usd=cost_usd, subagents_cost_known=True)
    assert _status_subagent_tail(agent.status_line()) == (str(count), expected_minutes, expected_price)


@pytest.mark.parametrize(("cost_usd", "cost_known", "expected_price"), [
    (0.10, False, "$0.1+"),
    (None, True, "cost unknown"),
    ("0.10", True, "cost unknown"),
    (True, True, "cost unknown"),
])
def test_status_line_subagent_suffix_reports_unknown_price(
        tmp_path, monkeypatch, cost_usd, cost_known, expected_price):
    _, _, agent, _ = _clocked_agent(tmp_path, monkeypatch, "http://127.0.0.1:1")
    agent.meta.update(subagents_count=2, subagents_duration_s=90.0,
                      subagents_cost_usd=cost_usd, subagents_cost_known=cost_known)
    tail = _status_subagent_tail(agent.status_line())
    assert tail == ("2", "1.5", expected_price)
    if expected_price == "cost unknown":
        assert "$" not in tail[2]


@pytest.mark.parametrize(("counts", "expected"), [
    ({"subagents_priced_count": 1, "subagents_unpriced_count": 1, "subagents_cost_usd": 0.10,
      "subagents_cost_known": False, "subagents_tokens": 170, "subagents_tokens_known": True}, "$0.1+"),
    ({"subagents_priced_count": 0, "subagents_unpriced_count": 2, "subagents_cost_usd": 0,
      "subagents_cost_known": False, "subagents_tokens": 170, "subagents_tokens_known": True},
     "170 tok, cost unknown"),
    ({"subagents_priced_count": 0, "subagents_unpriced_count": 2, "subagents_cost_usd": None,
      "subagents_cost_known": False, "subagents_tokens": None, "subagents_tokens_known": False},
     "cost unknown"),
])
def test_status_line_subagent_suffix_uses_priced_unpriced_counts_and_tokens_fallback(
        tmp_path, monkeypatch, counts, expected):
    _, _, agent, _ = _clocked_agent(tmp_path, monkeypatch, "http://127.0.0.1:1")
    agent.meta.update(subagents_count=2, subagents_duration_s=90.0, **counts)
    tail = _status_subagent_tail(agent.status_line())
    assert tail == ("2", "1.5", expected)
    if expected != "$0.1+":
        assert "$" not in tail[2]


def test_status_line_marks_edited_transcript_with_estimate_and_clears_on_accept(tmp_path, monkeypatch):
    srv = FakeResponses([[say("one")], [say("two")]])
    try:
        h, _, agent, clock = _clocked_agent(tmp_path, monkeypatch, srv.url)
        assert agent.submit("one") == ("replied", "one")
        expected_time = _expected_local(clock["wall"])
        line = agent.status_line()
        assert "prev request: 1,000 input tokens" in line
        assert "transcript edited since" not in line
        assert _status_clock_fields(line) == (expected_time, "0s", "0s")
        assert "prev request:" in textutil.status_text(agent) and "input tokens" in textutil.status_text(agent)

        baseline = read_transcript(h)
        after = edit_transcript(h, lambda items: [
            *items, user_item(providers.RESPONSES, "extra edited text", None)])
        estimate, _, _, _, _ = expected_edit_estimate(1000, baseline, after, providers.RESPONSES)
        agent.load_transcript_if_edited(when="between turns")
        assert agent.edited_pending is True
        agent.meta.update(subagents_count=2, subagents_duration_s=90.0, subagents_cost_usd=0.16,
                          subagents_cost_known=True)
        clock["wall"] += 60.0
        line = agent.status_line()
        assert "prev request: 1,000 input tokens" in line
        assert f"(transcript edited since; est. ~{estimate:,} tokens)" in line
        expected_time = _expected_local(clock["wall"])
        assert _status_clock_fields(line) == (expected_time, "0s", "1m")
        assert _status_subagent_tail(line) == ("2", "1.5", "$0.16")

        saved_estimate = agent.context_est
        agent.context_est = None
        without = agent.status_line()
        assert "(transcript edited since)" in without and "est." not in without
        agent.context_est = saved_estimate

        assert agent.submit("two") == ("replied", "two")
        assert agent.edited_pending is False and agent.context_est is None
        line = agent.status_line()
        assert "prev request: 1,001 input tokens" in line
        assert "transcript edited since" not in line
        statuses = [text for text in developer_texts(transcript(h)) if text.startswith("[harness] turn 2 |")]
        assert statuses and "prev request: 1,001 input tokens" in statuses[-1]
        assert "transcript edited since" not in statuses[-1]
    finally:
        srv.close()


# ---- dynamic context windows: source-scoped model cache and calendar suffixes ------------------------------- #
def test_openrouter_refresh_merges_into_its_source_and_preserves_other_providers(tmp_path, monkeypatch):
    session._atomic_write_json(auth.home() / "models.json", {
        "fetched": 0.0,
        "models": {"gpt-6.1-sol": {"display_name": "GPT-6.1 Sol", "context_window": 500000}},
    })
    calls = []

    def get_json(url, token=None, timeout=None):
        calls.append((url, token))
        return {"data": [
            {"id": "deepseek/deepseek-v4.1-flash", "context_length": 131072},
            {"id": "vendor/other", "top_provider": {"context_length": 65536}},
        ]}

    monkeypatch.setattr(auth, "get_json", get_json)
    cfg = {"provider": providers.CHAT, "api_base": "https://openrouter.ai/api/v1", "auth": "api_key"}
    assert model_catalog._fetch_models(cfg) == ["deepseek/deepseek-v4.1-flash", "vendor/other"]
    assert calls == [("https://openrouter.ai/api/v1/models", None)]
    cache = json.loads((auth.home() / "models.json").read_text())
    assert cache["models"]["gpt-6.1-sol"]["context_window"] == 500000
    assert "context_window_source" not in cache["models"]["gpt-6.1-sol"]
    scoped = cache["sources"]["openai-chat|https://openrouter.ai/api/v1"]["models"]
    assert scoped["deepseek/deepseek-v4.1-flash"]["context_window"] == 131072
    assert scoped["vendor/other"]["context_window"] == 65536
    assert session.context_window("deepseek/deepseek-v4.1-flash", provider="openai-chat",
                                  api_base="https://openrouter.ai/api/v1") == 131072
    assert session.context_window("gpt-6.1-sol", provider="openai-responses",
                                  api_base="https://api.openai.com/v1") == 500000
    assert session.context_window("vendor/other", provider="openai-chat",
                                  api_base="https://other.example/v1") is None
    assert session.context_window("vendor/other", provider="openai-responses",
                                  api_base="https://api.openai.com/v1") is None


def test_openrouter_discovery_filters_hidden_models_in_models_shape_and_keeps_data_shape_order(
        tmp_path, monkeypatch, capsys):
    seen = []

    def get_json(url, token=None, timeout=None):
        seen.append((url, token))
        if len(seen) == 1:
            return {"models": [
                {"slug": "visible-first", "visibility": "list", "context_window": 1111},
                {"slug": "hidden-one", "visibility": "hide", "context_window": 2222},
                {"slug": "visible-second", "context_window": 3333},
            ]}
        return {"data": [
            {"id": "data-first", "context_length": 4444},
            {"id": "data-second", "top_provider": {"context_length": 5555}},
        ]}

    monkeypatch.setattr(auth, "get_json", get_json)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    session.save_setting("provider", "openai-chat")
    session.save_setting("api_base", "https://openrouter.ai/api/v1")
    session.save_setting("api_key_env", "OPENROUTER_API_KEY")
    assert cli.cmd_models(argparse.Namespace(provider=None, sync=False)) == 0
    assert capsys.readouterr().out.splitlines() == ["visible-first", "visible-second"]
    assert seen[0] == ("https://openrouter.ai/api/v1/models", None)
    fetched = model_catalog._fetch_models({"provider": providers.CHAT, "api_base": "https://openrouter.ai/api/v1",
                                "auth": "api_key", "api_key_env": "OPENROUTER_API_KEY"})
    assert fetched == ["data-first", "data-second"]
    assert seen[1] == ("https://openrouter.ai/api/v1/models", None)


def test_sync_catalog_window_stays_neutral_and_source_windows_stay_separate(tmp_path, monkeypatch):
    catalog = {"fixture": {"models": {
        "fixture-shared-model": {"limit": {"context": 90000, "output": 4096}}}}}

    def get_json(url, token=None, timeout=None):
        if url == "https://catalog.example/api.json":
            return catalog
        if url == "https://a.example/v1/models":
            return {"data": [{"id": "fixture-shared-model", "context_length": 45000}]}
        if url == "https://b.example/v1/models":
            return {"data": [{"id": "fixture-shared-model", "context_length": 55000}]}
        raise AssertionError(url)

    monkeypatch.setattr(auth, "get_json", get_json)
    assert session.sync_catalog(url="https://catalog.example/api.json") == 1
    cache = json.loads((auth.home() / "models.json").read_text())
    assert cache["models"]["fixture-shared-model"]["context_window"] == 90000
    assert "context_window_source" not in cache["models"]["fixture-shared-model"]
    session.refresh_models("key-a", "https://a.example/v1", providers.CHAT)
    session.refresh_models("key-b", "https://b.example/v1", providers.CHAT)
    cache = json.loads((auth.home() / "models.json").read_text())
    assert cache["models"]["fixture-shared-model"]["context_window"] == 90000
    assert "context_window_source" not in cache["models"]["fixture-shared-model"]
    scoped_a = cache["sources"]["openai-chat|https://a.example/v1"]["models"]
    scoped_b = cache["sources"]["openai-chat|https://b.example/v1"]["models"]
    assert scoped_a["fixture-shared-model"]["context_window"] == 45000
    assert scoped_b["fixture-shared-model"]["context_window"] == 55000
    assert session.context_window("fixture-shared-model", provider="openai-chat",
                                  api_base="https://a.example/v1") == 45000
    assert session.context_window("fixture-shared-model", provider="openai-chat",
                                  api_base="https://b.example/v1") == 55000
    assert session.context_window("fixture-shared-model", provider="openai-chat",
                                  api_base="https://c.example/v1") == 90000
    assert session.sync_catalog(url="https://catalog.example/api.json") == 1
    after = json.loads((auth.home() / "models.json").read_text())
    assert after["sources"] == cache["sources"]
    assert session.context_window("fixture-shared-model", provider="openai-chat",
                                  api_base="https://a.example/v1") == 45000
    assert session.context_window("fixture-shared-model", provider="openai-chat",
                                  api_base="https://b.example/v1") == 55000
    assert session.context_window("fixture-shared-model", provider="openai-chat",
                                  api_base="https://c.example/v1") == 90000


def test_discovered_window_without_catalog_entry_is_tagged_and_hidden_from_other_services(
        tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "get_json", lambda *a, **kw: {"data": [
        {"id": "fixture-sourced-only", "context_length": 45000}]})
    session.refresh_models("key-a", "https://a.example/v1", providers.CHAT)
    cache = json.loads((auth.home() / "models.json").read_text())
    entry = cache["models"]["fixture-sourced-only"]
    assert entry["context_window"] == 45000
    assert entry["context_window_source"] == "openai-chat|https://a.example/v1"
    assert session.context_window("fixture-sourced-only", provider="openai-chat",
                                  api_base="https://a.example/v1") == 45000
    assert session.context_window("fixture-sourced-only", provider="openai-chat",
                                  api_base="https://b.example/v1") is None


@pytest.mark.parametrize("bad", [100_000_001, True, False, 0, -1, 1.5, "1000"])
def test_data_shape_invalid_windows_are_dropped_and_fall_back_to_context_length(tmp_path, monkeypatch, bad):
    monkeypatch.setattr(auth, "get_json", lambda *a, **kw: {"data": [
        {"id": "fixture-window-model", "context_window": bad, "context_length": 65536}]})
    models = session.refresh_models("key", "https://a.example/v1", providers.CHAT)
    assert models[0]["context_window"] == 65536
    cache = json.loads((auth.home() / "models.json").read_text())
    scoped = cache["sources"]["openai-chat|https://a.example/v1"]["models"]
    assert scoped["fixture-window-model"]["context_window"] == 65536


def test_data_shape_window_bounds_and_fallback_chain(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "get_json", lambda *a, **kw: {"data": [
        {"id": "fixture-max-window", "context_length": 100_000_000},
        {"id": "fixture-too-large", "context_length": 100_000_001},
        {"id": "fixture-max-len", "context_window": "bad", "max_model_len": 32768},
        {"id": "fixture-input-limit", "input_token_limit": 16384},
        {"id": "fixture-top-provider", "top_provider": {"context_length": 8192}},
    ]})
    session.refresh_models("key", "https://a.example/v1", providers.CHAT)
    cache = json.loads((auth.home() / "models.json").read_text())
    scoped = cache["sources"]["openai-chat|https://a.example/v1"]["models"]
    assert scoped["fixture-max-window"]["context_window"] == 100_000_000
    assert "context_window" not in scoped["fixture-too-large"]
    assert scoped["fixture-max-len"]["context_window"] == 32768
    assert scoped["fixture-input-limit"]["context_window"] == 16384
    assert scoped["fixture-top-provider"]["context_window"] == 8192


@pytest.mark.parametrize("bad", [100_000_001, True, False, 0, -1, 1.5, "1000"])
def test_models_shape_invalid_windows_are_dropped(tmp_path, monkeypatch, bad):
    monkeypatch.setattr(auth, "get_json", lambda *a, **kw: {"models": [
        {"slug": "fixture-models-bad", "context_window": bad},
        {"slug": "fixture-models-ok", "context_window": 100_000_000},
    ]})
    models = session.refresh_models("key", "https://a.example/v1", providers.CHAT)
    by_slug = {m["slug"]: m.get("context_window") for m in models}
    assert by_slug == {"fixture-models-bad": None, "fixture-models-ok": 100_000_000}
    cache = json.loads((auth.home() / "models.json").read_text())
    scoped = cache["sources"]["openai-chat|https://a.example/v1"]["models"]
    assert "context_window" not in scoped["fixture-models-bad"]
    assert scoped["fixture-models-ok"]["context_window"] == 100_000_000


def test_malformed_window_never_overwrites_a_previously_cached_valid_window(tmp_path, monkeypatch):
    responses = [
        {"data": [{"id": "fixture-keep-window", "context_length": 65536}]},
        {"data": [{"id": "fixture-keep-window", "context_window": 100_000_001, "context_length": True}]},
    ]
    monkeypatch.setattr(auth, "get_json", lambda *a, **kw: responses.pop(0))
    session.refresh_models("key", "https://a.example/v1", providers.CHAT)
    session.refresh_models("key", "https://a.example/v1", providers.CHAT)
    cache = json.loads((auth.home() / "models.json").read_text())
    scoped = cache["sources"]["openai-chat|https://a.example/v1"]["models"]
    assert scoped["fixture-keep-window"]["context_window"] == 65536
    assert session.context_window("fixture-keep-window", provider="openai-chat",
                                  api_base="https://a.example/v1") == 65536


def test_chat_discovery_drops_invalid_input_token_limits(tmp_path, monkeypatch):
    def models_reply(*args, **kwargs):
        return {"data": [
            {"id": "fixture-claude-ok", "input_token_limit": 100_000_000},
            {"id": "fixture-claude-bad", "input_token_limit": 100_000_001},
            {"id": "fixture-claude-bool", "input_token_limit": True},
        ]}

    monkeypatch.setattr(auth, "get_json", models_reply)
    models = session.refresh_models("key", "https://openrouter.ai/api/v1", providers.CHAT)
    assert {m["slug"]: m["context_window"] for m in models} == {
        "fixture-claude-ok": 100_000_000, "fixture-claude-bad": None, "fixture-claude-bool": None}
    cache = json.loads((auth.home() / "models.json").read_text())
    scoped = cache["sources"]["openai-chat|https://openrouter.ai/api/v1"]["models"]
    assert scoped["fixture-claude-ok"]["context_window"] == 100_000_000
    assert "context_window" not in scoped["fixture-claude-bad"]
    assert "context_window" not in scoped["fixture-claude-bool"]


@pytest.mark.parametrize("dated", [
    "fixture/vendor-model-1214",
    "fixture/vendor-model-0229",
    "fixture/vendor-model-20261214",
    "fixture/vendor-model-2026-12-14",
])
def test_calendar_suffix_falls_back_to_base_window(dated):
    cache = {"fixture/vendor-model": {"context_window": 131072}}
    assert session.context_window(dated, cache=cache) == 131072


@pytest.mark.parametrize("undated", ["fixture/vendor-model-1214", "fixture/vendor-model-2026-12-14"])
def test_dated_model_names_resolve_in_new_sessions_and_model_changes(tmp_path, undated):
    session._atomic_write_json(auth.home() / "models.json", {"models": {
        "fixture/vendor-model": {"context_window": 131072}}})
    session.write_settings({"model": undated})
    cfg = session.new_config(tmp_path, interactive=True)
    assert cfg["context_window"] == 131072
    assert session.model_changes(cfg, "fixture/vendor-model-0229")["context_window"] == 131072


def test_calendar_suffix_fallback_preserves_the_namespace():
    cache = {"fixture-org/model-a": {"context_window": 111111},
             "fixture-other/model-a": {"context_window": 222222}}
    assert session.context_window("fixture-org/model-a-1214", cache=cache) == 111111
    assert session.context_window("fixture-other/model-a-1214", cache=cache) == 222222
    assert session.context_window("fixture-org/model-a-1214",
                                  cache={"fixture-other/model-a": {"context_window": 222222}}) is None


def test_only_one_calendar_suffix_is_removed():
    cache = {"fixture-model-a": {"context_window": 12345}}
    assert session.context_window("fixture-model-a-1214-1214", cache=cache) is None
    assert session.context_window("fixture-model-a-1214-extra", cache=cache) is None


@pytest.mark.parametrize("model", [
    "fixture/vendor-model-0230",
    "fixture/vendor-model-9999",
    "fixture/vendor-model-0000",
    "fixture/vendor-model-20260229",
    "fixture/vendor-model-8k",
    "fixture/vendor-model-32b",
    "fixture/vendor-model-128k",
    "fixture/vendor-model-v4",
    "fixture/vendor-model-latest",
])
def test_non_calendar_suffixes_do_not_fall_back(model):
    cache = {"fixture/vendor-model": {"context_window": 131072}}
    assert session.context_window(model, cache=cache) is None


def test_exact_model_match_beats_calendar_suffix_fallback():
    cache = {"fixture/model": {"context_window": 1000},
             "fixture/model-1214": {"context_window": 2000}}
    assert session.context_window("fixture/model-1214", cache=cache) == 2000


def test_refresh_models_drops_non_string_ids_and_window_lookup_ignores_non_strings(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "get_json", lambda *a, **kw: {"data": [
        {"id": 42}, {"id": {"bad": 1}}, {"id": "valid-model", "context_length": 32768}]})
    models = session.refresh_models("key", "https://a.example/v1", providers.CHAT)
    assert [m["slug"] for m in models] == ["valid-model"]
    assert models[0]["context_window"] == 32768
    cache = json.loads((auth.home() / "models.json").read_text())
    assert set(cache["sources"]["openai-chat|https://a.example/v1"]["models"]) == {"valid-model"}
    assert session.context_window(42) is None
    assert session.context_window(42, provider="openai-chat", api_base="https://a.example/v1") is None
    assert session._undated_model(42) is None


def _r5d_is_cliff_body(body: dict) -> bool:
    tools = body.get("tools") or []
    if len(tools) != 1:
        return False
    spec = tools[0].get("function", tools[0])
    return spec.get("name") == "checkpoint" and spec.get("parameters", {}).get("additionalProperties") is False


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT])
def test_r5d_small_window_32768_cliff_output_is_bounded_and_succeeds(tmp_path, provider):
    calls = {"n": 0}

    def usage(*_args):
        calls["n"] += 1
        inp = 1_000 if calls["n"] == 1 else 18_000
        if provider == providers.CHAT:
            return {"prompt_tokens": inp, "completion_tokens": 30,
                    "prompt_tokens_details": {"cached_tokens": 0}}
        return {"input_tokens": inp, "output_tokens": 30, "input_tokens_details": {"cached_tokens": 0}}

    srv = (FakeResponses if provider == providers.RESPONSES else FakeChat)([], usage=usage)
    try:
        srv.script = ([[say("a1 " + "z" * 12000)], [say("a2 short")],
                       [call("checkpoint", 5, action="compact", summary="small window summary")],
                       [say("main after 32k cliff")]] if provider == providers.RESPONSES else
                      [{"content": "a1 " + "z" * 12000}, {"content": "a2 short"},
                       {"tool_calls": [("checkpoint", {"action": "compact", "summary": "small window summary"})]},
                       {"content": "main after 32k cliff"}])
        h = make_session(tmp_path / f"w32_{provider}", srv.url, provider=provider,
                         model="fake-model" if provider == providers.RESPONSES else "chat-model",
                         auth="none", status_line=False, context_window=32_768,
                         checkpoint_tool={"enabled": True},
                         compaction={"enabled": False, "keep_recent_tokens": 400, "reserve_tokens": 16_384})
        a = Agent(h)
        a.log_to_stderr = False
        a.start()
        assert a.submit("w1")[0] == "replied"
        assert a.submit("w2")[0] == "replied"
        # * Real usage from w2 sets the wire baseline above the 16384 small-window cliff threshold.
        assert a.meta["last_context_tokens"] == 18_000
        assert a.meta["compaction_usage"]["tokens"] == 18_000
        before = len(srv.requests)

        assert a.submit("edge on 32768 window")[0] == "replied"
        edge_bodies = srv.requests[before:]
        cliffs = [b for b in edge_bodies if _r5d_is_cliff_body(b)]
        assert len(cliffs) == 1 and len(edge_bodies) == 2
        cliff_body = cliffs[0]
        if provider == providers.RESPONSES:
            cap = cliff_body.get("max_output_tokens")
            assert cliff_body.get("tool_choice") == {"type": "function", "name": "checkpoint"}
            assert cliff_body.get("parallel_tool_calls") is False
        else:
            cap = cliff_body.get("max_tokens") or cliff_body.get("max_completion_tokens")
            assert cliff_body.get("tool_choice") == "auto"
        assert cap is not None and 0 < cap <= 4096
        assert not journal_records(h, "compaction")
        assert a.provider.open_calls(read_transcript(h)) == []
        assert "edge on 32768 window" in json.dumps(read_transcript(h), ensure_ascii=False)
    finally:
        srv.close()


@pytest.mark.parametrize("send_reasoning", ["off", "auto"])
def test_r5d_chat_hidden_reasoning_does_not_trigger_premature_cliff_or_rewrite_transcript(tmp_path, send_reasoning):
    marker = "PRIVATE_REASONING_CHUNK_" + "H" * 90_000
    srv = FakeChat([
        {"content": "visible one", "reasoning": marker},
        {"content": "visible two"},
    ])
    try:
        h = make_session(tmp_path / "hidden-r", srv.url, provider="openai-chat", model="test/generic-model",
                         auth="none", status_line=False, send_reasoning=send_reasoning, context_window=32_768,
                         checkpoint_tool={"enabled": True}, compaction={"enabled": False})
        a = Agent(h)
        a.log_to_stderr = False
        a.start()
        assert a.submit("q1") == ("replied", "visible one")
        assert a.submit("q2") == ("replied", "visible two")

        assert len(srv.requests) == 2
        assert not any(_r5d_is_cliff_body(b) for b in srv.requests)
        second_wire = json.dumps(srv.requests[1]["messages"], ensure_ascii=False)
        assert "PRIVATE_REASONING_CHUNK_" not in second_wire
        assert marker in json.dumps(read_transcript(h), ensure_ascii=False)
    finally:
        srv.close()


@pytest.mark.parametrize("vanilla", [False, True])
def test_r5d_compact_replacement_requires_wire_shrink_on_chat_and_keeps_vanilla_raw(tmp_path, monkeypatch, vanilla):
    monkeypatch.setenv("FREEHAND_VANILLA", "1" if vanilla else "0")
    srv = FakeChat([
        {"content": "v" * 1200, "reasoning": "R" * 60_000},
        {"content": "second tiny visible"},
        {"content": "M" * 4000},
        {"content": "brief summary"},
    ])
    try:
        h = make_session(tmp_path / "b7", srv.url, provider="openai-chat", model="test/model", auth="none",
                         status_line=False, send_reasoning="off",
                         compaction={"enabled": False, "keep_recent_tokens": 300})
        a = Agent(h)
        a.log_to_stderr = False
        a.start()
        a.submit("first question")
        a.submit("second question padded " + "u" * 1500)
        original_items = copy.deepcopy(a.items)
        raw_before = c.estimate(original_items)
        wire_before = c.estimate_history(a, original_items)
        reqs_before = len(srv.requests)

        first_ok = a.compact_context(force=True)
        if vanilla:
            assert first_ok is True
            assert c.estimate(a.items) < raw_before
            return

        assert first_ok is False
        assert a.items == original_items
        assert read_transcript(h) == original_items
        # * Exactly one summary attempt is rejected before commit.
        assert len(srv.requests) - reqs_before == 1
        assert not list(a.out_dir.glob("compaction-*.json"))

        assert a.compact_context(force=True) is True
        assert c.estimate_history(a, a.items) < wire_before
    finally:
        srv.close()


@pytest.mark.parametrize("override_messages", [
    pytest.param([{"role": "user", "content": "STATIC_OVERRIDE_QUESTION"}], id="one-message"),
    pytest.param([], id="empty-list"),
])
def test_r5d_static_messages_override_bypasses_predictive_compaction_and_restores(tmp_path, override_messages):
    override = copy.deepcopy(override_messages)
    extra = {"messages": copy.deepcopy(override_messages)}
    srv = FakeChat([
        {"content": "first static ok"},
        {"content": "second static ok"},
        {"content": "summary of restored local history"},
        {"content": "after override removed"},
    ])
    try:
        h = make_session(tmp_path / "b8pred", srv.url, provider="openai-chat", model="test/model", auth="none",
                         status_line=False, context_window=32_768, request_extra=extra,
                         compaction={"enabled": True, "threshold_tokens": 1, "keep_recent_tokens": 10},
                         checkpoint_tool={"enabled": True})
        a = Agent(h)
        a.log_to_stderr = False
        a.start()
        local_marker = "LOCAL_TRANSCRIPT_ONLY_MARKER_" + "z" * 40_000
        assert a.submit(local_marker)[0] == "replied"
        assert a.submit("second local turn")[0] == "replied"

        assert len(srv.requests) == 2
        for body in srv.requests:
            assert body["messages"] == override
        assert a.cfg["request_extra"]["messages"] == override
        assert local_marker in json.dumps(a.items, ensure_ascii=False)
        assert not journal_records(h, "compaction") and not journal_records(h, "compaction_failed")

        # * Removing the override restores ordinary local-history requests and predictive compaction.
        a.cfg["request_extra"] = {}
        assert a.submit("prompt after override removal") == ("replied", "after override removed")
        assert len(srv.requests) == 4
        compactions = journal_records(h, "compaction")
        assert len(compactions) == 1 and compactions[0]["reason"] == "threshold"
        assert "prompt after override removal" in json.dumps(srv.requests[-1]["messages"], ensure_ascii=False)
    finally:
        srv.close()


@pytest.mark.parametrize("override_messages", [
    pytest.param([{"role": "user", "content": "STATIC_REACTIVE"}], id="non-empty"),
    pytest.param([], id="empty"),
])
@pytest.mark.parametrize("failure", [
    ("error", 400, {"error": {"code": "context_length_exceeded", "message": "context length exceeded"}}),
    ("error", 413, {"error": {"message": "request body exceeds 32 MB"}}),
])
def test_r5d_static_messages_override_reactive_context_full_vs_payload_priority(tmp_path, override_messages, failure):
    extra = {"messages": copy.deepcopy(override_messages)}
    srv = FakeChat([failure])
    try:
        h = make_session(tmp_path / "b8react", srv.url, provider="openai-chat", model="test/model", auth="none",
                         status_line=False, context_window=32_768, request_extra=extra,
                         compaction={"enabled": True, "threshold_tokens": 1}, checkpoint_tool={"enabled": True})
        a = Agent(h)
        a.log_to_stderr = False
        a.start()
        before_items = copy.deepcopy(a.items)
        status, _ = a.submit("reactive failure with static override")

        assert status == ("context_full" if failure[1] == 400 else "payload_too_large")
        assert len(srv.requests) == 1
        assert srv.requests[0]["messages"] == override_messages
        assert a.cfg["request_extra"]["messages"] == override_messages
        failed = journal_records(h, "compaction_failed")
        assert len(failed) == (1 if failure[1] == 400 else 0)
        assert not journal_records(h, "compaction")
        after_items = read_transcript(h)
        assert after_items[:len(before_items)] == before_items
    finally:
        srv.close()


def test_r5d_chat_window_resolution_follows_effective_request_extra_model(tmp_path):
    cache = {
        "base-model": {"context_window": 128_000},
        "route/big": {"context_window": 256_000},
        "route/small": {"context_window": 32_768},
    }
    session._atomic_write_json(auth.home() / "models.json", {"models": cache})
    srv = FakeChat([{"content": "r1"}, {"content": "r2"}])
    try:
        cfg = session.new_config(tmp_path, interactive=True, overrides={
            "provider": "openai-chat", "api_base": srv.url, "auth": "none", "model": "base-model",
            "request_extra": {"model": "route/big"}, "status_line": False,
        })
        assert cfg["context_window"] == 256_000

        opts = {k: cfg[k] for k in ("provider", "model", "api_base", "auth", "context_window", "request_extra",
                                    "model_defaults", "status_line") if k in cfg}
        h = make_session(tmp_path / "win-chat", srv.url, **opts)
        a = Agent(h)
        a.log_to_stderr = False
        a.start()
        assert a.submit("first with route override") == ("replied", "r1")
        assert srv.requests[0]["model"] == "route/big"
        assert a.cfg["context_window"] == 256_000

        # * An explicit model switch drops inherited request_extra.model and re-resolves the window.
        a.cfg["model"] = "route/small"
        session.apply_chat_overrides(a.cfg, {"model": "route/small"})
        assert a.cfg["request_extra"].get("model") is None
        assert a.cfg["context_window"] == 32_768
        assert a.submit("second after override removal") == ("replied", "r2")
        assert srv.requests[1]["model"] == "route/small"

        # * An explicit user context_window override survives later model changes.
        a.cfg["context_window"] = 77_777
        session.apply_chat_overrides(a.cfg, {"model": "route/small", "context_window": 77_777})
        assert a.cfg["context_window"] == 77_777
    finally:
        srv.close()


def _r5d_checkpoint_notes(body: dict, provider: str) -> list[str]:
    from edit_helpers import request_notes

    return [n for n in request_notes(body, provider)
            if n.startswith("[harness]") and "checkpoint" in n]


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT])
def test_r5d_soft_notice_60_percent_window_below_cliff(tmp_path, provider):
    # * Independent spec numbers for W=200_000: 0.6*W = 120_000, next milestone = 120_000 + 100_000.
    usage_cursor = {"n": 0}

    def usage(*_args):
        seq = (117_000, 121_000, 121_000)
        inp = seq[min(usage_cursor["n"], len(seq) - 1)]
        usage_cursor["n"] += 1
        if provider == providers.CHAT:
            return {"prompt_tokens": inp, "completion_tokens": 20,
                    "prompt_tokens_details": {"cached_tokens": 0}}
        return {"input_tokens": inp, "output_tokens": 20, "input_tokens_details": {"cached_tokens": 0}}

    reply = (lambda text: [say(text)]) if provider == providers.RESPONSES else (lambda text: {"content": text})
    srv = (FakeResponses if provider == providers.RESPONSES else FakeChat)(
        [reply("ok one"), reply("ok two"), reply("ok three")], usage=usage)
    try:
        h = make_session(tmp_path / f"notice60_{provider}", srv.url, provider=provider,
                         model="fake-model" if provider == providers.RESPONSES else "chat-model",
                         auth="none", status_line=False, context_window=200_000,
                         checkpoint_tool={"enabled": True},
                         compaction={"enabled": False, "keep_recent_tokens": 400, "reserve_tokens": 16_384})
        a = Agent(h)
        a.log_to_stderr = False
        a.start()

        assert a.submit("q1")[0] == "replied"
        assert c.context_tokens(a) < 120_000
        assert a.submit("q2")[0] == "replied"
        for body in srv.requests[:2]:
            assert not _r5d_checkpoint_notes(body, provider) and not _r5d_is_cliff_body(body)
        assert "context_notice" not in a.meta
        # * The real reported baseline crossed 120k below the cliff zone, with ample margin for estimation slack.
        assert 120_000 <= c.context_tokens(a) < 140_000

        assert a.submit("q3")[0] == "replied"
        assert len(srv.requests) == 3 and not any(_r5d_is_cliff_body(b) for b in srv.requests)
        assert len(_r5d_checkpoint_notes(srv.requests[2], provider)) == 1
        assert a.meta["context_notice"]["first"] == 120_000
        assert a.meta["context_notice"]["next"] == 220_000
    finally:
        srv.close()


@pytest.mark.parametrize("bad_part", ["input_tokens", "input_tokens_details"])
def test_r5d_ws_malformed_intermediate_usage_with_confirmed_steer_is_terminal_without_retry(tmp_path, bad_part):
    bad_usage = {"input_tokens": 9999, "output_tokens": 9}
    if bad_part == "input_tokens":
        bad_usage["input_tokens"] = "N/A"
    else:
        bad_usage["input_tokens_details"] = [1]
    srv = FakeResponsesWS([
        [say("warm usage answer")],
        {
            "output": [say("First part before steer")], "hold": True,
            "continue": [say("Continuation after steer")],
            "usage": bad_usage,
            "continue_usage": {"input_tokens": 222, "output_tokens": 7,
                               "input_tokens_details": {"cached_tokens": 0}},
        },
    ])
    try:
        h = make_session(tmp_path / "ws-usage", srv.url, mid_turn_steering=True, auth="none",
                         status_line=False, pricing_per_token={"input": 0.001, "cached_input": 0.0001,
                                                               "output": 0.002})
        a = Agent(h)
        a.log_to_stderr = False
        a.start()
        a.steerable = True
        assert a.submit("warm request")[0] == "replied"
        counter_keys = ("input_tokens", "output_tokens", "model_calls")
        before = {k: a.meta[k] for k in counter_keys}
        cost_before = a.meta["cost_usd"]
        req_errors_before = len(journal_records(h, "model_error"))

        def send_steer():
            if srv.holding.wait(10):
                a.queue_message("STEERED_INPUT_MUST_BE_PRESERVED")

        worker = threading.Thread(target=send_steer, daemon=True)
        worker.start()
        status, summary = a.submit("start held response")
        worker.join(timeout=10)

        assert status == "error" and isinstance(summary, str)
        # * One warm response.create plus one held chain: the malformed continuation is never resent.
        assert len(srv.creates) == 2
        assert len(srv.steers) == 1 and len(srv.http) == 0
        assert a.meta["input_tokens"] - before["input_tokens"] == 222
        assert a.meta["output_tokens"] - before["output_tokens"] == 7
        assert a.meta["model_calls"] - before["model_calls"] == 1
        assert a.meta["cost_usd"] - cost_before == pytest.approx(round(222 * 0.001 + 7 * 0.002, 6), abs=1e-6)
        assert "STEERED_INPUT_MUST_BE_PRESERVED" in json.dumps(transcript(h), ensure_ascii=False)
        assert not a.has_pending_input()
        assert not a.meta.get("model_retry") and not journal_records(h, "model_retry_wait")
        errs = journal_records(h, "model_error")
        new_errs = errs[req_errors_before:]
        assert len(new_errs) == 1 and new_errs[0]["terminal"] is True
        assert new_errs[0]["error_type"] == "InvalidUsage"
        saved_meta = json.loads((h / ".state" / "meta.json").read_text(encoding="utf-8"))
        assert saved_meta["status"] == "error"
    finally:
        srv.close()


def test_r5d_ws_steer_continuation_does_not_reuse_baseline_or_double_count_tail(tmp_path):
    # * Window 65_536 has a 32_768 cliff threshold; continuation usage sits below it without tail double-counting.
    big_output = "LARGE_PRE_STEER_OUTPUT_" + "x" * 23_980
    steer_text = "confirmed steer beside the cliff"
    next_prompt = "normal main request after steered continuation"
    pricing = {"input": 0.001, "cached_input": 0.0001, "output": 0.002}
    srv = FakeResponsesWS([
        {
            "output": [say(big_output)], "hold": True,
            "continue": [say("Continuation after confirmed steer")],
            "usage": {"input_tokens": 18_000, "output_tokens": 6_000,
                      "input_tokens_details": {"cached_tokens": 0}},
            "continue_usage": {"input_tokens": 30_000, "output_tokens": 400,
                               "input_tokens_details": {"cached_tokens": 0}},
        },
        {"output": [say("Normal main answer")],
         "usage": {"input_tokens": 30_200, "output_tokens": 25,
                   "input_tokens_details": {"cached_tokens": 0}}},
    ])
    try:
        h = make_session(tmp_path / "ws-b4", srv.url, model="fake-model", mid_turn_steering=True,
                         context_window=65_536, checkpoint_tool={"enabled": True},
                         compaction={"enabled": False, "keep_recent_tokens": 100, "reserve_tokens": 16_384},
                         auth="none", status_line=False, pricing_per_token=pricing)
        a = Agent(h)
        a.log_to_stderr = False
        a.start()
        a.steerable = True

        def send_steer():
            if srv.holding.wait(10):
                a.queue_message(steer_text)

        worker = threading.Thread(target=send_steer, daemon=True)
        worker.start()
        first = a.submit("initial request before held steer")
        worker.join(timeout=10)

        assert not worker.is_alive() and first[0] == "replied"
        assert first[1].endswith("Continuation after confirmed steer")
        assert len(srv.creates) == 1 and len(srv.steers) == 1 and not srv.http
        input_after_chain, output_after_chain = a.meta["input_tokens"], a.meta["output_tokens"]
        cost_after_chain = a.meta["cost_usd"]
        calls_after_chain = a.meta["model_calls"]

        assert a.submit(next_prompt) == ("replied", "Normal main answer")

        # * One response.create per submit: no predictive cliff and no summary fallback on the WS wire.
        assert len(srv.creates) == 2 and not srv.http and len(srv.steers) == 1
        assert not any(_r5d_is_cliff_body(body) for body in srv.creates)
        second_wire = json.dumps(srv.creates[1]["input"], ensure_ascii=False)
        assert big_output in second_wire and steer_text in second_wire and next_prompt in second_wire
        assert not journal_records(h, "compaction") and not journal_records(h, "compaction_failed")

        # * Chain accounts segment 1 plus final continuation, then exactly one ordinary main request.
        assert a.meta["input_tokens"] - input_after_chain == 30_200
        assert a.meta["output_tokens"] - output_after_chain == 25
        assert a.meta["model_calls"] - calls_after_chain == 1
        expected_chain_cost = round((18_000 + 30_000) * 0.001 + (6_000 + 400) * 0.002, 6)
        expected_next_cost = round(30_200 * 0.001 + 25 * 0.002, 6)
        assert cost_after_chain == pytest.approx(expected_chain_cost, abs=1e-6)
        assert a.meta["cost_usd"] - cost_after_chain == pytest.approx(expected_next_cost, abs=1e-6)
        assert a.meta["last_context_tokens"] == 30_200

        saved = read_transcript(h)
        user_texts = [c.text(item.get("content")) for item in saved if item.get("role") == "user"]
        expected_users = ["initial request before held steer", steer_text, next_prompt]
        positions = [user_texts.index(text) for text in expected_users if text in user_texts]
        assert len(positions) == len(expected_users) and positions == sorted(positions)
        assert big_output in json.dumps(saved, ensure_ascii=False)
    finally:
        srv.close()
