"""Context window: from the model list (cached) or the built-in table, in the status line and bar; overflow."""
from __future__ import annotations

import json
import re
import time
from http.server import BaseHTTPRequestHandler

import pytest

from fakes import FakeAuth, FakeResponses, call, developer_texts, say, load_runtime, make_session, send_json, transcript
from edit_helpers import edit_transcript, expected_edit_estimate, read_transcript, user_item
from freehand import session, ui
from freehand.runtime import providers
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
