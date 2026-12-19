"""Context window: from the model list (cached) or the built-in table, in the status line and bar; overflow."""
from __future__ import annotations

import argparse
import json
import re
import time
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace

import pytest

from fakes import (FakeAuth, FakeResponses, call, developer_texts, load_runtime, make_session, say, send_json,
                   signed_in_store, transcript)
from edit_helpers import edit_transcript, expected_edit_estimate, read_transcript, user_item
from freehand import cli, session, ui
from freehand.runtime import auth, providers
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
    assert "prev request: 450.0K/500.0K (90%) input tokens" in ui.status_text(agent)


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
    match = re.search(r"\|\s+(\d{2}:\d{2})\s+\|\s+run\s+(\d+\.\d)m\s+\(session\s+(\d+\.\d)m\)", line)
    assert match, line
    return match.group(1), float(match.group(2)), float(match.group(3))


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
        expected_time = time.strftime("%H:%M", time.localtime(clock["wall"]))
        assert _status_clock_fields(first) == (expected_time, 0.0, 0.0)
        assert "subagents" not in first

        clock["wall"] += 120.0
        clock["mono"] += 30.0
        assert agent.submit("two") == ("replied", "two")
        second = _status_for_turn(transcript(h), 2)
        expected_time = time.strftime("%H:%M", time.localtime(clock["wall"]))
        assert _status_clock_fields(second) == (expected_time, 0.5, 2.0)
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
        expected_time = time.strftime("%H:%M", time.localtime(clock["wall"]))
        assert _status_clock_fields(status) == (expected_time, 0.0, 60.0)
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
        expected_time = time.strftime("%H:%M", time.localtime(clock["wall"]))
        assert _status_clock_fields(_status_for_turn(transcript(h), 1)) == (expected_time, 0.0, 0.0)
        assert _status_clock_fields(_status_for_turn(transcript(h), 2)) == (expected_time, 0.5, 0.0)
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
        expected_time = time.strftime("%H:%M", time.localtime(clock["wall"]))
        assert _status_clock_fields(line) == (expected_time, 0.0, 0.0)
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
        assert re.search(r"run 0\.0m \(session 0\.0m\)", logged)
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
        expected_time = time.strftime("%H:%M", time.localtime(clock["wall"]))
        line = agent.status_line()
        assert "prev request: 1,000 input tokens" in line
        assert "transcript edited since" not in line
        assert _status_clock_fields(line) == (expected_time, 0.0, 0.0)
        assert "prev request:" in ui.status_text(agent) and "input tokens" in ui.status_text(agent)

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
        expected_time = time.strftime("%H:%M", time.localtime(clock["wall"]))
        assert _status_clock_fields(line) == (expected_time, 0.0, 1.0)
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
    assert ui._fetch_models(cfg) == ["deepseek/deepseek-v4.1-flash", "vendor/other"]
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
    assert session.context_window("vendor/other", provider="anthropic",
                                  api_base="https://api.anthropic.com") is None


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
    fetched = ui._fetch_models({"provider": providers.CHAT, "api_base": "https://openrouter.ai/api/v1",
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


def test_anthropic_discovery_drops_invalid_max_input_tokens(tmp_path, monkeypatch):
    class SDK:
        def __enter__(self):
            self.models = self
            return self

        def __exit__(self, *args):
            return None

        def list(self, **kwargs):
            return SimpleNamespace(data=[
                SimpleNamespace(id="fixture-claude-ok", display_name="Ok", max_input_tokens=100_000_000),
                SimpleNamespace(id="fixture-claude-bad", display_name="Bad", max_input_tokens=100_000_001),
                SimpleNamespace(id="fixture-claude-bool", display_name="Bool", max_input_tokens=True),
            ])

    monkeypatch.setattr(providers, "anthropic_client", lambda *a, **kw: SDK())
    models = session.refresh_models("key", "https://api.anthropic.com", providers.ANTHROPIC)
    assert {m["slug"]: m["context_window"] for m in models} == {
        "fixture-claude-ok": 100_000_000, "fixture-claude-bad": None, "fixture-claude-bool": None}
    cache = json.loads((auth.home() / "models.json").read_text())
    scoped = cache["sources"]["anthropic|https://api.anthropic.com"]["models"]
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


class _SyncThread:
    def __init__(self, target=None, name=None, daemon=None):
        self.target = target

    def start(self):
        self.target()


def _interactive(tmp_path, overrides):
    d = session.create(tmp_path, interactive=True, overrides=overrides)
    agent = Agent(d)
    agent.start()
    interactive = ui.Interactive.__new__(ui.Interactive)
    interactive.dir = d
    interactive.agent = agent
    return interactive, d, agent


def _cache_window(window):
    session._atomic_write_json(auth.home() / "models.json", {
        "fetched": time.time(),
        "models": {"gpt-6.1-sol": {
            "context_window": window, "context_window_source": "openai-responses|https://api.openai.com/v1"}},
        "sources": {"openai-responses|https://api.openai.com/v1": {
            "fetched": time.time(), "models": {"gpt-6.1-sol": {"context_window": window}}}},
    })


def test_refresh_models_later_requires_the_official_address_and_a_plan_sign_in(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(session, "refresh_models", lambda *a, **kw: calls.append(a))
    monkeypatch.setattr(ui, "threading", SimpleNamespace(Thread=_SyncThread))
    interactive, _d, agent = _interactive(tmp_path, {"model": "gpt-6.1-sol"})
    interactive.refresh_models_later()
    assert calls == []
    signed_in_store(auth.home(), access="fixture-access")
    agent.cfg["api_base"] = "https://gateway.example/v1"
    interactive.refresh_models_later()
    assert calls == []
    assert agent.cfg["context_window"] == 500000


def test_refresh_models_later_applies_fresh_discovery_without_overrides(tmp_path, monkeypatch):
    signed_in_store(auth.home(), access="fixture-access")
    calls = []

    def fake(token, api_base, provider=providers.RESPONSES, timeout=60):
        calls.append((token, api_base))
        _cache_window(777777)

    monkeypatch.setattr(session, "refresh_models", fake)
    monkeypatch.setattr(ui, "threading", SimpleNamespace(Thread=_SyncThread))
    interactive, d, agent = _interactive(tmp_path, {"model": "gpt-6.1-sol"})
    interactive.refresh_models_later()
    assert calls == [("fixture-access", "https://api.openai.com/v1")]
    assert agent.cfg["context_window"] == 777777
    assert json.loads((d / "config.json").read_text())["context_window"] == 777777
    interactive.refresh_models_later()
    assert len(calls) == 1


@pytest.mark.parametrize("overrides", [
    {"model": "gpt-6.1-sol", "model_options": {"gpt-6.1-sol": {"context_window": 600000}}},
    {"model": "gpt-6.1-sol", "context_window": 600000},
])
def test_refresh_models_later_keeps_explicit_context_window_overrides(tmp_path, monkeypatch, overrides):
    signed_in_store(auth.home(), access="fixture-access")
    monkeypatch.setattr(session, "refresh_models", lambda *a, **kw: _cache_window(777777))
    monkeypatch.setattr(ui, "threading", SimpleNamespace(Thread=_SyncThread))
    interactive, d, agent = _interactive(tmp_path, overrides)
    interactive.refresh_models_later()
    assert agent.cfg["context_window"] == 600000
    assert json.loads((d / "config.json").read_text())["context_window"] == 600000


def test_refresh_models_later_aborts_when_the_connection_changes_during_refresh(tmp_path, monkeypatch):
    signed_in_store(auth.home(), access="fixture-access")
    holder = {}

    def fake(token, api_base, provider=providers.RESPONSES, timeout=60):
        _cache_window(777777)
        holder["agent"].cfg["api_base"] = "https://other.example/v1"

    monkeypatch.setattr(session, "refresh_models", fake)
    monkeypatch.setattr(ui, "threading", SimpleNamespace(Thread=_SyncThread))
    interactive, d, agent = _interactive(tmp_path, {"model": "gpt-6.1-sol"})
    holder["agent"] = agent
    interactive.refresh_models_later()
    assert agent.cfg["context_window"] == 500000
    assert json.loads((d / "config.json").read_text())["context_window"] == 500000
