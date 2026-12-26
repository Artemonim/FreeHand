"""Model request retry: overload recovery and continuing a failed request from saved state."""
from __future__ import annotations

import base64
import contextlib
import json
import os
from pathlib import Path
import re
import threading
import urllib.request

import pytest

from edit_helpers import journal_records, request_notes
from fake_providers import FakeChat
from fakes import FakeResponses, call, load_runtime, make_session, say
from freehand import cli, session
from freehand.runtime.agent import Agent
from waiting import wait_until
from test_server import Client

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5E"
                       "rkJggg==")
PNG_B64 = base64.b64encode(PNG).decode()
RESPONSES = "openai-responses"
OVERLOAD_ANTHROPIC = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
OVERLOAD_STREAM = {"type": "error", "error": {"type": "service_unavailable_error",
                                              "code": "server_is_overloaded", "message": "Server is overloaded"}}


@pytest.fixture()
def project(tmp_path):
    c = Client(tmp_path / "project")
    yield c
    c.close()


def response_code(payload):
    """Return a stable error code key without surfacing human-readable messages."""
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    return payload.get("code") or (error.get("code") if isinstance(error, dict) else None)


def rest_status(client, path, body=None):
    """Send one REST request and surface transport failures by exception class only."""
    try:
        return client.request(path, body)
    except Exception as exc:  # ! Never leak URLs, paths, tokens or messages into the assertion.
        raise AssertionError(
            f"REST status=None, code=None, exception={type(exc).__name__}, body_type=None") from exc


def detail_error_class(payload):
    """Return the error class from a refusal detail only when it is a safe exception identifier."""
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if not isinstance(detail, str) or ":" not in detail:
        return None
    name = detail.split(":", 1)[0].strip()
    return name if len(name) <= 64 and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*Error", name) else None


def rest_ok(client, path, body=None):
    """Return a REST payload only after confirming HTTP 200."""
    status, payload = rest_status(client, path, body)
    detail = detail_error_class(payload)
    assert status == 200, (
        f"REST status={status}, code={response_code(payload)!r}, exception=HTTPError, "
        f"detail_error={detail!r}, body_type={type(payload).__name__}")
    return payload


def session_view(client, at):
    """Read the session snapshot only after confirming HTTP 200 and a state object."""
    payload = rest_ok(client, at)
    assert isinstance(payload.get("state"), dict), (
        f"REST status=200, code={response_code(payload)!r}, exception=None, "
        f"body_type={type(payload).__name__}: session snapshot has no state")
    return payload


def loaded_agent(h, monkeypatch):
    mod = load_runtime(h)
    monkeypatch.setattr(mod.random, "uniform", lambda a, b: 1.0)
    agent = mod.Agent(h)
    agent.log_to_stderr = False
    agent.start()
    waits, events = [], []
    agent._sleep = waits.append
    agent.observer = lambda kind, data: events.append((kind, data))
    return mod, agent, waits, events


def chat_session(tmp_path, url, monkeypatch, **config):
    monkeypatch.setenv("FH_ANTHROPIC_KEY", "sk-ant-test")
    return make_session(tmp_path, url, provider="openai-chat", model="claude-opus-5-5",
                        api_key_env="FH_ANTHROPIC_KEY", pricing_per_token=None, **config)


def sse_read(base, token, path, *, headers=None, stop=None, timeout=3.0):
    request = urllib.request.Request(base + path,
                                     headers={"Authorization": f"Bearer {token}", **(headers or {})})
    events = []
    response = urllib.request.urlopen(request, timeout=timeout)
    try:
        while True:
            try:
                raw = response.readline()
            except (OSError, TimeoutError):
                break
            if not raw:
                break
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))
                if stop is not None and stop(events):
                    break
            elif stop is not None and stop(events):
                break
    finally:
        with contextlib.suppress(OSError):
            response.close()
    return events


def test_retry_keeps_the_original_undo_boundary_and_reports_combined_changes(project):
    """Continuing a failed request must neither start a new undo turn nor hide the failed turn's files."""
    cwd = project.hub.cwd
    srv = FakeResponses([
        [call("bash", 1, command="echo A > a.txt")],
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}}),
        [call("bash", 2, command="echo B > b.txt")],
        [say("done")],
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(cwd, True)
        sid = rest_ok(project, "/api/sessions", {})["id"]
        at = f"/api/sessions/{sid}"
        rest_ok(project, at + "/message", {"text": "first"})
        wait_until(lambda: (s := session_view(project, at)["state"])["retry_id"] and not s["busy"],
                   what="the failed turn")
        rid = session_view(project, at)["state"]["retry_id"]
        assert rid and (cwd / "a.txt").read_text().strip() == "A"
        assert rest_ok(project, at + "/retry", {"retry_id": rid}) == {"result": "started"}
        wait_until(lambda: not session_view(project, at)["state"]["busy"] and len(srv.requests) == 4,
                   what="the continued turn")
        assert (cwd / "b.txt").read_text().strip() == "B"
        since = rest_ok(project, at + "/changes")
        assert since["label"] == "first"
        assert sorted(f["path"] for f in since["files"]) == ["a.txt", "b.txt"]
        undone = rest_ok(project, at + "/undo", {})
        assert sorted(f["path"] for f in undone["files"]) == ["a.txt", "b.txt"]
        assert not (cwd / "a.txt").exists() and not (cwd / "b.txt").exists()
    finally:
        srv.close()


def test_http_200_stream_overload_retries_fast_then_long_and_recovers(tmp_path, monkeypatch):
    srv = FakeResponses([("sse", [OVERLOAD_STREAM])] * 4 + [[say("Recovered")]])
    h = make_session(tmp_path, srv.url, stream_max_retries=2)
    try:
        mod, agent, waits, events = loaded_agent(h, monkeypatch)
        assert agent.submit("hello") == ("replied", "Recovered")
    finally:
        srv.close()
    assert len(srv.requests) == 5
    assert waits == pytest.approx([.2, .4, 30, 90])
    retries = [data for kind, data in events if kind == "retry"]
    assert [(r["layer"], r["wait_s"], r["max_retries"], r["attempt"]) for r in retries] == [
        ("stream", .2, 2, 1), ("stream", .4, 2, 2), ("overload", 30, 3, 1), ("overload", 90, 3, 2)]
    assert agent.meta["throttle_waits"] == 2 and agent.meta["throttle_wait_s"] == pytest.approx(120)


def test_stream_overload_needs_the_structured_code_and_terminal_errors_win(tmp_path, monkeypatch):
    non_overload = {"type": "error", "error": {"type": "unknown_error", "code": "unknown_error",
                                               "message": "overloaded"}}
    srv = FakeResponses([("sse", [non_overload]), [say("fast recovery")]])
    h = make_session(tmp_path, srv.url, stream_max_retries=1)
    try:
        mod, agent, waits, events = loaded_agent(h, monkeypatch)
        assert agent.submit("hello") == ("replied", "fast recovery")
    finally:
        srv.close()
    assert len(srv.requests) == 2 and waits == pytest.approx([.2])
    assert all(data["layer"] != "overload" for kind, data in events if kind == "retry")

    terminal = {"type": "error", "error": {"type": "invalid_request_error", "code": "insufficient_quota",
                                           "message": "overloaded"}}
    srv = FakeResponses([("sse", [terminal])])
    terminal_dir = tmp_path / "terminal"
    terminal_dir.mkdir()
    h = make_session(terminal_dir, srv.url, stream_max_retries=2)
    try:
        mod, agent, waits, events = loaded_agent(h, monkeypatch)
        with pytest.raises(mod.ModelError):
            agent.call_model()
    finally:
        srv.close()
    assert len(srv.requests) == 1 and waits == []
    assert not [data for kind, data in events if kind == "retry"]


def test_chat_529_overload_uses_request_retry_then_three_delayed_attempts(tmp_path, monkeypatch):
    srv = FakeChat([("error", 529, OVERLOAD_ANTHROPIC)] * 4 + [{"content": "Recovered"}])
    h = chat_session(tmp_path, srv.url, monkeypatch, request_max_retries=1)
    try:
        mod, agent, waits, events = loaded_agent(h, monkeypatch)
        assert agent.submit("hello") == ("replied", "Recovered")
    finally:
        srv.close()
    assert len(srv.requests) == 5
    assert waits == pytest.approx([.2, 30, 90, 180])
    retries = [data for kind, data in events if kind == "retry"]
    assert [(r["layer"], r["wait_s"], r["max_retries"], r["attempt"]) for r in retries] == [
        ("request", .2, 1, 1), ("overload", 30, 3, 1), ("overload", 90, 3, 2), ("overload", 180, 3, 3)]
    assert agent.meta["throttle_waits"] == 4 and agent.meta["throttle_wait_s"] == pytest.approx(300.2)


@pytest.mark.parametrize("retry_after,config,failures,requests_sent,waits", [
    (700, {"request_max_retries": 0, "stream_max_retries": 0}, 3, 3, [700, 90]),
    (950, {"request_max_retries": 0, "stream_max_retries": 0}, 1, 1, []),
    (None, {"request_max_retries": 0, "stream_max_retries": 0, "retry_budget_s": 60}, 2, 2, [30]),
    (None, {"request_max_retries": 0, "stream_max_retries": 0, "overload_max_retries": 0}, 1, 1, []),
], ids=["retry-after-cap", "retry-after-too-large", "turn-budget", "opt-out"])
def test_overload_honors_retry_after_cap_budget_and_opt_out(tmp_path, monkeypatch, retry_after, config, failures,
                                                               requests_sent, waits):
    error = ("error", 529, OVERLOAD_ANTHROPIC,
             {"Retry-After": str(retry_after)}) if retry_after else ("error", 529, OVERLOAD_ANTHROPIC)
    script = [error] + [("error", 529, OVERLOAD_ANTHROPIC)] * (failures - 1) + [{"content": "never"}]
    srv = FakeChat(script)
    h = chat_session(tmp_path, srv.url, monkeypatch, **config)
    try:
        mod, agent, observed, events = loaded_agent(h, monkeypatch)
        agent.items = [agent.provider.user([{"type": "input_text", "text": "hello"}])]
        with pytest.raises(mod.ModelError):
            agent.call_model()
    finally:
        srv.close()
    assert len(srv.requests) == requests_sent and observed == pytest.approx(waits)


def test_stop_during_overload_wait_does_not_send_another_request(tmp_path, monkeypatch):
    srv = FakeResponses([("sse", [OVERLOAD_STREAM]), [say("never")]])
    h = make_session(tmp_path, srv.url, stream_max_retries=0)
    try:
        mod, agent, waits, events = loaded_agent(h, monkeypatch)
        agent.items = [agent.provider.user([{"type": "input_text", "text": "hello"}])]

        def stop_on_wait(seconds):
            waits.append(seconds)
            agent.cancel()

        agent._sleep = stop_on_wait
        with pytest.raises(mod.Cancelled):
            agent.call_model()
    finally:
        srv.close()
    assert len(srv.requests) == 1 and waits == [30]
    retries = [data for kind, data in events if kind == "retry"]
    assert len(retries) == 1 and retries[0]["layer"] == "overload" and retries[0]["wait_s"] == 30


def test_overload_wait_budget_is_shared_across_tool_steps(tmp_path, monkeypatch):
    srv = FakeResponses([
        ("sse", [OVERLOAD_STREAM]),
        [call("bash", 1, command="echo ok")],
        ("sse", [OVERLOAD_STREAM]),
        [say("done")],
    ])
    h = make_session(tmp_path, srv.url, stream_max_retries=0)
    try:
        mod, agent, waits, events = loaded_agent(h, monkeypatch)
        assert agent.submit("do work") == ("replied", "done")
    finally:
        srv.close()
    assert len(srv.requests) == 4 and waits == pytest.approx([30, 90])
    retries = [data for kind, data in events if kind == "retry"]
    assert [(r["layer"], r["attempt"], r["max_retries"], r["wait_s"]) for r in retries] == [
        ("overload", 1, 3, 30), ("overload", 2, 3, 90)]


def test_compaction_summary_and_auto_title_do_not_extend_overload_waits(tmp_path, monkeypatch):
    overload = {"error": {"type": "overloaded_error", "code": "overloaded_error", "message": "Overloaded"}}
    srv = FakeResponses([("error", 529, overload), [say("finished")]])
    h = make_session(tmp_path / "compaction", srv.url,
                     compaction={"enabled": True, "threshold_tokens": 2000, "keep_recent_tokens": 200},
                     request_max_retries=0, overload_max_retries=3)
    try:
        mod, agent, waits, events = loaded_agent(h, monkeypatch)
        agent.items = [
            {"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": "old user request\n" + "x" * 12000}]},
            say("old progress\n" + "y" * 6000),
            {"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": "recent request\n" + "z" * 1200}]},
        ]
        agent.save_transcript()
        agent.save_meta()
        assert agent.run_turn(interactive=True) == ("replied", "finished")
    finally:
        srv.close()
    assert len(srv.requests) == 2 and waits == []
    assert not [data for kind, data in events if kind == "retry"]

    srv = FakeResponses([[say("Use a bisect.")], ("error", 529, overload)])
    try:
        session.save_setting("api_base", srv.url)
        session.save_setting("request_max_retries", 0)
        session.save_setting("stream_max_retries", 0)
        cwd = tmp_path / "titles"
        cwd.mkdir()
        session.set_trust(cwd, True)
        d = session.create(cwd, interactive=True)
        agent = Agent(d)
        agent.log_to_stderr = False
        agent.start()
        assert agent.submit("how do I find the slow commit?") == ("replied", "Use a bisect.")
        sleeps = []
        monkeypatch.setattr("freehand.runtime.agent.Agent._sleep", lambda self, seconds: sleeps.append(seconds))
        assert session.auto_title(d) is None
    finally:
        srv.close()
    assert len(srv.requests) == 2 and sleeps == []


def test_legacy_cold_reopen_retry_reuses_failed_request_and_defers_origin_report(tmp_path):
    """R3: a cold-loaded legacy origin check waits for ordinary steps instead of changing a retried request."""
    srv = FakeResponses([
        [say("seed")],
        [call("bash", 1, command="echo step")],
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}}),
        [say("Recovered")],
        [say("Next answer")],
        [say("Again")],
    ])
    # * Without step status lines each new input adds one arrival clock, independently of the origin report.
    clock = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d [+-]\d\d:\d\d")
    h = make_session(tmp_path, srv.url, status_line=False)
    try:
        agent = Agent(h)
        agent.log_to_stderr = False
        agent.start()
        assert agent.submit("old untracked message") == ("replied", "seed")
        path = h / ".state" / "meta.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data.pop("user_origins", None)
        path.write_text(json.dumps(data), encoding="utf-8")

        agent = Agent(h)
        agent.log_to_stderr = False
        assert agent.start() is True
        loaded = journal_records(h, "user_origin_check")
        assert len(loaded) == 1 and loaded[0]["original_users_complete"] is False
        assert loaded[0]["original_users_missing"] == 0
        assert agent.submit("new message")[0] == "error"
        rid = agent.model_retry_id()
        assert rid
        tool_notes = request_notes(srv.requests[1], RESPONSES)
        assert len(tool_notes) == 2 and clock.search(tool_notes[0]) and not clock.search(tool_notes[1])
        failed = srv.requests[2]
        failed_notes = request_notes(failed, RESPONSES)
        assert failed_notes == tool_notes

        agent = Agent(h)
        agent.log_to_stderr = False
        assert agent.start() is True
        assert agent.model_retry_id() == rid
        reopened = journal_records(h, "user_origin_check")
        assert len(reopened) == 2 and reopened[-1]["original_users_complete"] is False
        with agent.submission(retry_id=rid):
            status, reply = agent.submit(None)
        assert (status, reply) == ("replied", "Recovered")
        retry = srv.requests[3]
        assert retry["input"] == failed["input"] and retry["tools"] == failed["tools"]
        assert request_notes(retry, RESPONSES) == failed_notes

        assert agent.submit("follow up") == ("replied", "Next answer")
        ordinary = request_notes(srv.requests[4], RESPONSES)
        assert ordinary[:len(failed_notes)] == failed_notes and len(ordinary) == len(failed_notes) + 2
        assert clock.search(ordinary[-2]) and not clock.search(ordinary[-1])
        assert agent.submit("one more") == ("replied", "Again")
        subsequent = request_notes(srv.requests[5], RESPONSES)
        assert subsequent[:-1] == ordinary and clock.search(subsequent[-1])
    finally:
        srv.close()


def test_hot_retry_honors_tools_disabled_after_the_failed_request(tmp_path):
    """R1: retrying a failed request picks up the tool configuration current at retry time."""
    srv = FakeResponses([
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}}),
        [say("Recovered with fewer tools")],
    ])
    h = make_session(tmp_path, srv.url)
    try:
        agent = Agent(h)
        agent.log_to_stderr = False
        agent.start()
        assert agent.submit("new message")[0] == "error"
        rid = agent.model_retry_id()
        assert rid
        failed_tools = {tool.get("name") for tool in srv.requests[0].get("tools", [])}
        assert {"bash", "view_image", "write_file", "edit_file", "todo", "checkpoint"} <= failed_tools
        cfg = json.loads((h / "config.json").read_text(encoding="utf-8"))
        for key in ("file_tools", "todo_tool", "checkpoint_tool"):
            cfg.setdefault(key, {})["enabled"] = False
        (h / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        with agent.submission(retry_id=rid):
            status, reply = agent.submit(None)
    finally:
        srv.close()
    assert (status, reply) == ("replied", "Recovered with fewer tools")
    assert len(srv.requests) == 2
    retry_tools = {tool.get("name") for tool in srv.requests[1].get("tools", [])}
    assert {"bash", "view_image"} <= retry_tools
    assert not {"write_file", "edit_file", "todo", "checkpoint"} & retry_tools


def test_rest_retry_continues_after_tools_and_delivered_queue_without_replay(project):
    cwd = project.hub.cwd
    started, release = threading.Event(), threading.Event()

    def first(body):
        started.set()
        assert release.wait(10)
        return [call("bash", 1, command="printf 'tool\\n' >> ran.txt")]

    srv = FakeResponses([first, ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad"}}),
                         [say("Recovered.")]])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(cwd, True)
        sid = rest_ok(project, "/api/sessions", {})["id"]
        at = f"/api/sessions/{sid}"
        message = {"text": "first message", "images": [{"name": "dot.png", "data": PNG_B64}]}
        assert rest_ok(project, at + "/message", message) == {"result": "started"}
        assert started.wait(10)
        assert rest_ok(project, at + "/message", {"text": "queued follow-up"}) == {"result": "queued"}
        release.set()
        wait_until(lambda: (s := session_view(project, at)["state"])["retry_id"] and not s["busy"],
                   what="the failed turn")
        rid = session_view(project, at)["state"]["retry_id"]
        assert rid and (cwd / "ran.txt").read_text() == "tool\n"
        failed_request = srv.requests[1]
        assert "queued follow-up" in json.dumps(failed_request["input"])
        assert "data:image/webp;base64" in json.dumps(failed_request["input"])
        controller = project.hub.controller(sid)
        before_cost = controller.agent.meta["cost_usd"]
        assert before_cost > 0
        before_history = session_view(project, at)["history"]
        assert sorted(e["text"] for e in before_history if e["type"] == "user") == [
            "first message", "queued follow-up"]
        assert sum(e["type"] == "tool" for e in before_history) == 1

        assert rest_ok(project, at + "/retry", {"retry_id": rid}) == {"result": "started"}
        wait_until(lambda: not session_view(project, at)["state"]["busy"] and len(srv.requests) == 3,
                   what="the continued turn")
    finally:
        srv.close()
    assert srv.requests[2]["input"] == failed_request["input"]
    assert (cwd / "ran.txt").read_text() == "tool\n"
    history = session_view(project, at)["history"]
    assert sorted(e["text"] for e in history if e["type"] == "user") == ["first message", "queued follow-up"]
    assert sum(e["type"] == "tool" for e in history) == 1
    assert any(e["type"] == "assistant" and e["text"] == "Recovered." for e in history)
    assert controller.agent.meta["cost_usd"] > before_cost
    assert session_view(project, at)["state"]["retry_id"] is None


def test_retry_nonce_is_single_use_and_changes_on_another_attempt(project):
    srv = FakeResponses([
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "first failure"}}),
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "second failure"}}),
        [say("Third time.")],
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(project.hub.cwd, True)
        sid = rest_ok(project, "/api/sessions", {})["id"]
        at = f"/api/sessions/{sid}"
        rest_ok(project, at + "/message", {"text": "hello"})
        wait_until(lambda: session_view(project, at)["state"]["retry_id"], what="the first failure")
        first_id = session_view(project, at)["state"]["retry_id"]
        assert rest_ok(project, at + "/retry", {"retry_id": first_id}) == {"result": "started"}
        wait_until(lambda: (s := session_view(project, at)["state"])["retry_id"] and not s["busy"],
                   what="the second failure")
        second_id = session_view(project, at)["state"]["retry_id"]
        assert second_id and second_id != first_id and len(srv.requests) == 2
        assert rest_status(project, at + "/retry", {"retry_id": first_id})[0] == 409
        assert len(srv.requests) == 2
        assert rest_ok(project, at + "/retry", {"retry_id": second_id}) == {"result": "started"}
        wait_until(lambda: not session_view(project, at)["state"]["busy"] and len(srv.requests) == 3,
                   what="the successful retry")
        history = session_view(project, at)["history"]
        assert [e["text"] for e in history if e["type"] == "user"] == ["hello"]
        assert any(e["type"] == "assistant" and e["text"] == "Third time." for e in history)
        assert rest_status(project, at + "/retry", {"retry_id": second_id})[0] == 409
        assert len(srv.requests) == 3
    finally:
        srv.close()


def test_retry_requires_the_lease_and_current_history(project):
    srv = FakeResponses([
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "failed"}}),
        [say("Recovered.")],
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "failed again"}}),
        [say("After new message.")],
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(project.hub.cwd, True)
        sid = rest_ok(project, "/api/sessions", {})["id"]
        at = f"/api/sessions/{sid}"
        rest_ok(project, at + "/message", {"text": "first"})
        wait_until(lambda: session_view(project, at)["state"]["retry_id"], what="the first failure")
        rid = session_view(project, at)["state"]["retry_id"]
        controller = project.hub.controller(sid)
        other = Agent(controller.dir)
        other.log_to_stderr = False
        other.start()
        with other.submission():
            assert rest_status(project, at + "/retry", {"retry_id": rid})[0] == 409
        assert len(srv.requests) == 1
        assert rest_ok(project, at + "/retry", {"retry_id": rid}) == {"result": "started"}
        wait_until(lambda: not session_view(project, at)["state"]["busy"] and len(srv.requests) == 2,
                   what="the leased retry")
        assert rest_ok(project, at + "/message", {"text": "fails again"}) == {"result": "started"}
        wait_until(lambda: (s := session_view(project, at)["state"])["retry_id"] and not s["busy"],
                   what="the next failure")
        stale = session_view(project, at)["state"]["retry_id"]
        assert rest_ok(project, at + "/message", {"text": "new history"}) == {"result": "started"}
        wait_until(lambda: not session_view(project, at)["state"]["busy"] and len(srv.requests) == 4,
                   what="the new-history turn")
        assert rest_status(project, at + "/retry", {"retry_id": stale})[0] == 409
        assert len(srv.requests) == 4
    finally:
        srv.close()


def test_sse_jobs_after_replays_returned_draft_with_seq_and_drops_stale_ones(project):
    arrived, release = threading.Event(), threading.Event()

    def hold(body):
        arrived.set()
        assert release.wait(10)
        return [say("never sent")]

    srv = FakeResponses([hold])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(project.hub.cwd, True)
        sid, seen = rest_ok(project, "/api/sessions", {})["id"], []
        at = f"/api/sessions/{sid}"
        project.events(sid, seen)
        rest_ok(project, at + "/message", {"text": "wait"})
        assert arrived.wait(10)
        queued = {"text": "back to the input", "images": [{"name": "shot.png", "data": PNG_B64}]}
        assert rest_ok(project, at + "/message", queued) == {"result": "queued"}
        base = session_view(project, at)["job_seq"]
        assert rest_ok(project, at + "/interrupt", {}) == {"ok": True}
        wait_until(lambda: any(e["type"] == "turn_end" and e["status"] == "interrupted" for e in seen),
                   what="the stopped turn")
        ended = next(e for e in seen if e["type"] == "turn_end" and e["status"] == "interrupted")
        assert ended["give_back"] == ["back to the input"]
        assert len(ended["returned_images"]) == 1 and ended["returned_images"][0]["name"] == "shot.png"
        hello, = sse_read(project.base, project.hub.token, f"{at}/events?jobs_after={base}",
                          stop=lambda found: bool(found))
        assert hello["jobs_resync"] is True
        returned = hello["returned"]
        assert len(returned) == 1 and returned[0]["seq"] == ended["seq"]
        assert returned[0]["texts"] == ["back to the input"] and len(returned[0]["images"]) == 1
        assert returned[0]["not_sent"] == ["back to the input"]

        for query in ("jobs_after=invalid", f"jobs_after={session_view(project, at)['job_seq'] + 1000}"):
            bad, = sse_read(project.base, project.hub.token, f"{at}/events?{query}",
                            stop=lambda found: bool(found))
            assert bad["jobs_resync"] is True and "returned" not in bad

        controller = project.hub.controller(sid)
        for _ in range(501):
            controller.emit({"type": "keepalive", "keepalive": {}})
        evicted, = sse_read(project.base, project.hub.token, f"{at}/events?jobs_after={base}",
                            stop=lambda found: bool(found))
        assert evicted["jobs_resync"] is True and "returned" not in evicted
        controller.emit({"type": "returned", "texts": ["fresh after eviction"], "images": []})
        current, = sse_read(project.base, project.hub.token, f"{at}/events?jobs_after={base}",
                            stop=lambda found: bool(found))
        assert current["jobs_resync"] is True
        assert [item["texts"] for item in current["returned"]] == [["fresh after eviction"]]

        rest_ok(project, at + "/rewind", {"n": 0, "what": "conversation"})
        controller.emit({"type": "returned", "texts": ["fresh after rewind"], "images": []})
        rewound, = sse_read(project.base, project.hub.token, f"{at}/events?jobs_after={base}",
                            stop=lambda found: bool(found))
        assert rewound["jobs_resync"] is True
        assert [item["texts"] for item in rewound["returned"]] == [["fresh after rewind"]]
    finally:
        release.set()
        srv.close()


def test_last_event_id_gap_restores_buffered_returned_draft_once(project):
    """A cursor older than the replay ring must still recover a returned draft that remains buffered."""
    session.set_trust(project.hub.cwd, True)
    sid = rest_ok(project, "/api/sessions", {})["id"]
    controller = project.hub.controller(sid)
    controller.emit({"type": "keepalive", "keepalive": {}})
    controller.emit({"type": "keepalive", "keepalive": {}})
    controller.emit({"type": "returned", "texts": ["gap draft"], "images": []})
    returned_seq = controller.seq
    for _ in range(499):
        controller.emit({"type": "keepalive", "keepalive": {}})
    hello, = sse_read(project.base, project.hub.token, f"/api/sessions/{sid}/events",
                      headers={"Last-Event-ID": "0"}, stop=lambda found: bool(found))
    assert hello["type"] == "hello" and hello["resumed"] is False
    assert hello["jobs_resync"] is True
    assert hello["returned"] == [{"type": "returned", "seq": returned_seq,
                                  "texts": ["gap draft"], "images": []}]


def failed_retry_id(project, at):
    wait_until(lambda: (s := session_view(project, at)["state"])["retry_id"] and not s["busy"],
               what="the failed turn")
    return session_view(project, at)["state"]["retry_id"]


@pytest.mark.parametrize("operation", ["undo", "revert-files"])
def test_file_restore_entry_points_cancel_pending_retry_before_cold_reopen(project, operation):
    """Undo and selective revert both discard a pending retry before writing files, visibly after restart."""
    cwd = project.hub.cwd
    srv = FakeResponses([
        [call("bash", 1, command="echo A > a.txt")],
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}}),
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(cwd, True)
        sid = rest_ok(project, "/api/sessions", {})["id"]
        at = f"/api/sessions/{sid}"
        rest_ok(project, at + "/message", {"text": "first"})
        rid = failed_retry_id(project, at)
        assert rid and (cwd / "a.txt").read_text() == "A\n"
        path = at + ("/undo" if operation == "undo" else "/revert-files")
        payload = rest_ok(project, path, {} if operation == "undo" else {"paths": ["a.txt"]})
        assert [row["path"] for row in payload["files"]] == ["a.txt"], payload
        assert not (cwd / "a.txt").exists()
        assert session_view(project, at)["state"]["retry_id"] is None
        assert rest_status(project, at + "/retry", {"retry_id": rid})[0] == 409
        assert len(srv.requests) == 2
        reopened = Agent(session.sessions_dir() / sid)
        reopened.log_to_stderr = False
        assert reopened.start() is True
        try:
            assert reopened.model_retry_id() is None
        finally:
            reopened.cancel()
    finally:
        srv.close()


def test_empty_undo_consumes_checkpoint_and_cancels_pending_retry(project):
    """Consuming a checkpoint with no net file changes still invalidates its pending retry."""
    cwd = project.hub.cwd
    srv = FakeResponses([
        [say("first ok")],
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}}),
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(cwd, True)
        sid = rest_ok(project, "/api/sessions", {})["id"]
        at = f"/api/sessions/{sid}"
        rest_ok(project, at + "/message", {"text": "first"})
        wait_until(lambda: not session_view(project, at)["state"]["busy"]
                   and session_view(project, at)["state"]["model_calls"] == 1, what="the first turn")
        rest_ok(project, at + "/message", {"text": "second fails"})
        rid = failed_retry_id(project, at)
        payload = rest_ok(project, at + "/undo", {})
        assert payload["files"] == []
        assert session_view(project, at)["state"]["retry_id"] is None
        assert rest_status(project, at + "/retry", {"retry_id": rid})[0] == 409
        assert len(srv.requests) == 2
        reopened = Agent(session.sessions_dir() / sid)
        reopened.log_to_stderr = False
        assert reopened.start() is True
        try:
            assert reopened.model_retry_id() is None
        finally:
            reopened.cancel()
    finally:
        srv.close()


def test_put_back_cancels_pending_retry_before_cold_reopen(project):
    """Putting back overwritten manual files invalidates a pending model retry before writing."""
    cwd = project.hub.cwd
    (cwd / "keep.txt").write_text("base\n")
    srv = FakeResponses([
        [call("bash", 1, command="printf 'agent\\n' > keep.txt")],
        [say("first done")],
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}}),
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(cwd, True)
        sid = rest_ok(project, "/api/sessions", {})["id"]
        at = f"/api/sessions/{sid}"
        rest_ok(project, at + "/message", {"text": "first"})
        wait_until(lambda: not session_view(project, at)["state"]["busy"]
                   and session_view(project, at)["state"]["model_calls"] == 2, what="the first turn")
        assert (cwd / "keep.txt").read_text() == "agent\n"
        (cwd / "keep.txt").write_text("human\n")
        forced = rest_ok(project, at + "/rewind", {"n": 0, "what": "code", "force": True})
        assert forced["overwritten"] == ["keep.txt"]
        assert (cwd / "keep.txt").read_text() == "base\n"
        rest_ok(project, at + "/message", {"text": "fails"})
        rid = failed_retry_id(project, at)
        assert len(srv.requests) == 3
        payload = rest_ok(project, at + "/put-back", {})
        assert [row["path"] for row in payload["files"]] == ["keep.txt"]
        assert (cwd / "keep.txt").read_text() == "human\n"
        assert payload["state"]["retry_id"] is None
        assert rest_status(project, at + "/retry", {"retry_id": rid})[0] == 409
        assert len(srv.requests) == 3
        reopened = Agent(session.sessions_dir() / sid)
        reopened.log_to_stderr = False
        assert reopened.start() is True
        try:
            assert reopened.model_retry_id() is None
        finally:
            reopened.cancel()
    finally:
        srv.close()


def test_both_rewind_cancels_retry_even_when_conversation_publication_fails(project, monkeypatch):
    """Restored files must not leave a stale retry when the following conversation publication fails."""
    cwd = project.hub.cwd
    srv = FakeResponses([
        [call("bash", 1, command="echo A > a.txt")],
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}}),
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(cwd, True)
        sid = rest_ok(project, "/api/sessions", {})["id"]
        at = f"/api/sessions/{sid}"
        rest_ok(project, at + "/message", {"text": "first"})
        rid = failed_retry_id(project, at)
        calls = []

        replace = os.replace
        transcript = session.sessions_dir() / sid / "transcript.json"

        def fail_publication(src, dst, *args, **kwargs):
            if Path(dst) == transcript and not calls:
                calls.append(True)
                raise OSError("conversation publication failed")
            return replace(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, "replace", fail_publication)
        status, refused = rest_status(project, at + "/rewind", {"n": 0, "what": "both"})
        assert status == 409, (status, refused)
        assert calls == [True]
        assert not (cwd / "a.txt").exists()
        assert session_view(project, at)["state"]["retry_id"] is None
        assert rest_status(project, at + "/retry", {"retry_id": rid})[0] == 409
        assert len(srv.requests) == 2
        reopened = Agent(session.sessions_dir() / sid)
        reopened.log_to_stderr = False
        assert reopened.start() is True
        try:
            assert reopened.model_retry_id() is None
        finally:
            reopened.cancel()
    finally:
        srv.close()


def test_code_rewind_with_only_manual_change_cancels_retry_when_checkpoint_is_consumed(project):
    """An empty agent restore plan must still invalidate a retry when the rewind drops its checkpoint."""
    cwd = project.hub.cwd
    srv = FakeResponses([
        [say("first ok")],
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}}),
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(cwd, True)
        sid = rest_ok(project, "/api/sessions", {})["id"]
        at = f"/api/sessions/{sid}"
        rest_ok(project, at + "/message", {"text": "first"})
        wait_until(lambda: not session_view(project, at)["state"]["busy"]
                   and session_view(project, at)["state"]["model_calls"] == 1, what="the first turn")
        (cwd / "user.txt").write_text("manual\n")
        rest_ok(project, at + "/message", {"text": "second fails"})
        rid = failed_retry_id(project, at)
        result = rest_ok(project, at + "/rewind", {"n": 0, "what": "code"})
        assert result["files"] == 0 and result["overwritten"] == [], result
        assert (cwd / "user.txt").read_text() == "manual\n"
        assert session_view(project, at)["state"]["retry_id"] is None
        assert rest_status(project, at + "/retry", {"retry_id": rid})[0] == 409
        assert len(srv.requests) == 2
        reopened = Agent(session.sessions_dir() / sid)
        reopened.log_to_stderr = False
        assert reopened.start() is True
        try:
            assert reopened.model_retry_id() is None
        finally:
            reopened.cancel()
    finally:
        srv.close()


def test_web_retry_fails_closed_when_message_snapshot_binding_is_missing(project):
    """A missing Web message record must not turn a snapshot-backed failure into a headless no-snapshot retry."""
    cwd = project.hub.cwd
    srv = FakeResponses([
        [call("bash", 1, command="echo A > a.txt")],
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}}),
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(cwd, True)
        sid = rest_ok(project, "/api/sessions", {})["id"]
        at = f"/api/sessions/{sid}"
        rest_ok(project, at + "/message", {"text": "first"})
        rid = failed_retry_id(project, at)
        (session.sessions_dir() / sid / "messages.json").unlink()
        status, refused = rest_status(project, at + "/retry", {"retry_id": rid})
        assert status == 409, (status, refused)
        assert len(srv.requests) == 2
        assert (cwd / "a.txt").read_text() == "A\n"
    finally:
        srv.close()


def test_retry_after_manual_edit_keeps_one_undo_boundary_and_preserves_the_edit(project):
    """A continuation after an intervening edit must undo together with the failed part, not over the edit."""
    cwd = project.hub.cwd
    srv = FakeResponses([
        [call("bash", 1, command="echo A > a.txt")],
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}}),
        [call("bash", 2, command="echo B > b.txt")],
        [say("done")],
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(cwd, True)
        sid = rest_ok(project, "/api/sessions", {})["id"]
        at = f"/api/sessions/{sid}"
        rest_ok(project, at + "/message", {"text": "first"})
        rid = failed_retry_id(project, at)
        assert rid and (cwd / "a.txt").read_text() == "A\n"
        (cwd / "c.txt").write_text("C\n")
        assert rest_ok(project, at + "/retry", {"retry_id": rid}) == {"result": "started"}
        wait_until(lambda: not session_view(project, at)["state"]["busy"] and len(srv.requests) == 4,
                   what="the continued turn")
        assert [(cwd / name).read_text() for name in ("a.txt", "b.txt", "c.txt")] == ["A\n", "B\n", "C\n"]
        undone = rest_ok(project, at + "/undo", {})
        assert sorted(f["path"] for f in undone["files"]) == ["a.txt", "b.txt"]
        assert not (cwd / "a.txt").exists() and not (cwd / "b.txt").exists()
        assert (cwd / "c.txt").read_text() == "C\n"
    finally:
        srv.close()


def test_repeated_retry_keeps_every_continuation_inside_the_original_undo_boundary(project):
    """Each failed retry and its continuation belong to the same user turn, including a second manual edit."""
    cwd = project.hub.cwd
    failure = ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}})
    srv = FakeResponses([
        [call("bash", 1, command="echo A > a.txt")], failure,
        [call("bash", 2, command="echo B > b.txt")], failure,
        [call("bash", 3, command="echo D > d.txt")], [say("done")],
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(cwd, True)
        sid = rest_ok(project, "/api/sessions", {})["id"]
        at = f"/api/sessions/{sid}"
        rest_ok(project, at + "/message", {"text": "first"})
        first = failed_retry_id(project, at)
        assert first and (cwd / "a.txt").read_text() == "A\n"
        (cwd / "c.txt").write_text("C1\n")
        assert rest_ok(project, at + "/retry", {"retry_id": first}) == {"result": "started"}
        wait_until(lambda: len(srv.requests) == 4 and not session_view(project, at)["state"]["busy"]
                   and session_view(project, at)["state"]["retry_id"] not in (None, first),
                   what="the repeated failure")
        second = session_view(project, at)["state"]["retry_id"]
        assert [(cwd / name).read_text() for name in ("a.txt", "b.txt", "c.txt")] == ["A\n", "B\n", "C1\n"]
        (cwd / "c.txt").write_text("C2\n")
        assert rest_ok(project, at + "/retry", {"retry_id": second}) == {"result": "started"}
        wait_until(lambda: not session_view(project, at)["state"]["busy"] and len(srv.requests) == 6,
                   what="the repeated continuation")
        assert [(cwd / name).read_text() for name in ("a.txt", "b.txt", "c.txt", "d.txt")] == [
            "A\n", "B\n", "C2\n", "D\n"]
        undone = rest_ok(project, at + "/undo", {})
        assert sorted(f["path"] for f in undone["files"]) == ["a.txt", "b.txt", "d.txt"]
        assert not any((cwd / name).exists() for name in ("a.txt", "b.txt", "d.txt"))
        assert (cwd / "c.txt").read_text() == "C2\n"
    finally:
        srv.close()


def test_conflicting_manual_edit_refuses_undo_before_any_file_or_boundary_changes(project):
    """A same-file conflict rejects the whole grouped undo first, leaving files and the turn boundary intact."""
    cwd = project.hub.cwd
    (cwd / "shared.txt").write_text("base\n")
    srv = FakeResponses([
        [call("bash", 1, command="printf 'agent-1\\n' > shared.txt && echo A > a.txt")],
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}}),
        [call("bash", 2, command="printf 'agent-2\\n' > shared.txt && echo B > b.txt")],
        [say("done")],
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(cwd, True)
        sid = rest_ok(project, "/api/sessions", {})["id"]
        at = f"/api/sessions/{sid}"
        rest_ok(project, at + "/message", {"text": "first"})
        rid = failed_retry_id(project, at)
        assert rid and (cwd / "shared.txt").read_text() == "agent-1\n"
        (cwd / "shared.txt").write_text("human\n")
        assert rest_ok(project, at + "/retry", {"retry_id": rid}) == {"result": "started"}
        wait_until(lambda: not session_view(project, at)["state"]["busy"] and len(srv.requests) == 4,
                   what="the continued turn")
        assert [(cwd / name).read_text() for name in ("shared.txt", "a.txt", "b.txt")] == [
            "agent-2\n", "A\n", "B\n"]
        for _ in range(2):
            status, refused = rest_status(project, at + "/undo", {})
            assert status == 409 and refused.get("code") == "refused"
            assert [(cwd / name).read_text() for name in ("shared.txt", "a.txt", "b.txt")] == [
                "agent-2\n", "A\n", "B\n"]
        since = rest_ok(project, at + "/changes")
        assert since["label"] == "first"
        assert {"a.txt", "b.txt", "shared.txt"} <= {f["path"] for f in since["files"]}
    finally:
        srv.close()


def test_rewind_across_a_retried_turn_uses_logical_boundaries_and_keeps_manual_edits(project):
    """Rewind to code at the next message and to both before the retried turn keep the manual edit."""
    cwd = project.hub.cwd
    srv = FakeResponses([
        [call("bash", 1, command="echo A > a.txt")],
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}}),
        [call("bash", 2, command="echo B > b.txt")],
        [say("first done")],
        [call("bash", 3, command="echo E > e.txt")],
        [say("second done")],
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(cwd, True)
        sid = rest_ok(project, "/api/sessions", {})["id"]
        at = f"/api/sessions/{sid}"
        rest_ok(project, at + "/message", {"text": "first"})
        rid = failed_retry_id(project, at)
        assert rid
        (cwd / "c.txt").write_text("C\n")
        assert rest_ok(project, at + "/retry", {"retry_id": rid}) == {"result": "started"}
        wait_until(lambda: not session_view(project, at)["state"]["busy"] and len(srv.requests) == 4,
                   what="the continued first turn")
        rest_ok(project, at + "/message", {"text": "second"})
        wait_until(lambda: not session_view(project, at)["state"]["busy"] and len(srv.requests) == 6,
                   what="the second turn")
        assert all((cwd / name).exists() for name in ("a.txt", "b.txt", "c.txt", "e.txt"))
        back = rest_ok(project, at + "/rewind", {"n": 1, "what": "code"})
        assert back["files"] == 1 and not (cwd / "e.txt").exists()
        assert all((cwd / name).exists() for name in ("a.txt", "b.txt", "c.txt"))
        back = rest_ok(project, at + "/rewind", {"n": 0, "what": "both"})
        assert back["text"] == "first" and back["files"] == 2
        assert not [e for e in back["history"] if e["type"] == "user"]
        assert not (cwd / "a.txt").exists() and not (cwd / "b.txt").exists()
        assert (cwd / "c.txt").read_text() == "C\n"
    finally:
        srv.close()


def test_incomplete_continuation_refuses_undo_until_its_end_checkpoint_exists(tmp_path):
    """A continuation without a verified end checkpoint must refuse undo before touching files or dropping it."""
    from freehand.snapshots import SnapshotError, Snapshots
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("base\n")
    sess = tmp_path / "session"
    sess.mkdir()
    snaps = Snapshots(sess, work)
    commit = snaps.checkpoint("first")
    assert commit
    (work / "a.txt").write_text("A\n")
    snaps.finish(commit, snaps.diff(commit, max_chars=0)["to"])
    (work / "c.txt").write_text("C\n")
    resumed = snaps.resume(commit)
    assert resumed and resumed != commit
    (work / "b.txt").write_text("B\n")
    with pytest.raises(SnapshotError):
        snaps.undo(require_end=True)
    assert [(work / name).read_text() for name in ("a.txt", "b.txt", "c.txt")] == ["A\n", "B\n", "C\n"]
    with pytest.raises(SnapshotError):
        snaps.resume(commit)
    snaps.finish(resumed, snaps.diff(resumed, max_chars=0)["to"])
    snaps.undo(require_end=True)
    assert (work / "a.txt").read_text() == "base\n" and not (work / "b.txt").exists()
    assert (work / "c.txt").read_text() == "C\n"


def test_undo_refuses_when_manual_content_occupies_a_deleted_files_path(project):
    """An undo that would replace a manual directory must refuse before touching anything."""
    cwd = project.hub.cwd
    (cwd / "x").write_text("before\n")
    srv = FakeResponses([
        [call("bash", 1, command="rm x")],
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}}),
        [call("bash", 2, command="echo B > b.txt")],
        [say("done")],
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(cwd, True)
        sid = rest_ok(project, "/api/sessions", {})["id"]
        at = f"/api/sessions/{sid}"
        rest_ok(project, at + "/message", {"text": "first"})
        rid = failed_retry_id(project, at)
        assert rid and not (cwd / "x").exists()
        (cwd / "x").mkdir()
        (cwd / "x" / "manual.txt").write_text("manual\n")
        assert rest_ok(project, at + "/retry", {"retry_id": rid}) == {"result": "started"}
        wait_until(lambda: not session_view(project, at)["state"]["busy"] and len(srv.requests) == 4,
                   what="the continued turn")
        assert (cwd / "b.txt").read_text() == "B\n"
        for _ in range(2):
            status, refused = rest_status(project, at + "/undo", {})
            assert status == 409 and refused.get("code") == "refused"
            assert (cwd / "x").is_dir()
            assert (cwd / "x" / "manual.txt").read_text() == "manual\n"
            assert (cwd / "b.txt").read_text() == "B\n"
        since = rest_ok(project, at + "/changes")
        assert since["label"] == "first"
    finally:
        srv.close()


@pytest.mark.parametrize("what", ["code", "both"])
def test_rewind_restores_manual_file_cancelled_out_by_a_retry(project, what):
    """A retry deleting its own file and a manual one leaves no net diff; rewind restores the manual file."""
    cwd = project.hub.cwd
    srv = FakeResponses([
        [call("bash", 1, command="echo A > a.txt")],
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}}),
        [call("bash", 2, command="rm a.txt c.txt")],
        [say("first done")],
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(cwd, True)
        sid = rest_ok(project, "/api/sessions", {})["id"]
        at = f"/api/sessions/{sid}"
        rest_ok(project, at + "/message", {"text": "first"})
        rid = failed_retry_id(project, at)
        assert rid and (cwd / "a.txt").read_text() == "A\n"
        (cwd / "c.txt").write_text("C\n")
        assert rest_ok(project, at + "/retry", {"retry_id": rid}) == {"result": "started"}
        wait_until(lambda: not session_view(project, at)["state"]["busy"] and len(srv.requests) == 4,
                   what="the continued turn")
        assert not (cwd / "a.txt").exists() and not (cwd / "c.txt").exists()
        since = rest_ok(project, at + "/changes")
        assert since["label"] == "first" and since["files"] == []
        back = rest_ok(project, at + "/rewind", {"n": 0, "what": what})
        assert back["files"] == 1
        assert not (cwd / "a.txt").exists()
        assert (cwd / "c.txt").read_text() == "C\n"
        users = [e["text"] for e in back["history"] if e["type"] == "user"]
        if what == "both":
            assert back["text"] == "first" and users == []
        else:
            assert users == ["first"]
    finally:
        srv.close()


def test_undo_refuses_when_ignored_manual_file_replaces_a_deleted_file_after_retry(project):
    """Undo must not overwrite an ignored manual file restoring a path the failed turn deleted."""
    cwd = project.hub.cwd
    (cwd / "x").write_text("original\n")
    srv = FakeResponses([
        [call("bash", 1, command="rm x")],
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}}),
        [call("bash", 2, command="echo B > b.txt")],
        [say("done")],
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(cwd, True)
        sid = rest_ok(project, "/api/sessions", {})["id"]
        at = f"/api/sessions/{sid}"
        rest_ok(project, at + "/message", {"text": "first"})
        rid = failed_retry_id(project, at)
        assert rid and not (cwd / "x").exists()
        (cwd / ".gitignore").write_text("x\n")
        (cwd / "x").write_text("manual\n")
        assert rest_ok(project, at + "/retry", {"retry_id": rid}) == {"result": "started"}
        wait_until(lambda: not session_view(project, at)["state"]["busy"] and len(srv.requests) == 4,
                   what="the continued turn")
        assert (cwd / "x").read_text() == "manual\n" and (cwd / "b.txt").read_text() == "B\n"
        assert (cwd / ".gitignore").read_text() == "x\n"
        for _ in range(2):
            status, refused = rest_status(project, at + "/undo", {})
            assert status == 409 and refused.get("code") == "refused"
            assert (cwd / "x").read_text() == "manual\n"
            assert (cwd / "b.txt").read_text() == "B\n"
            assert (cwd / ".gitignore").read_text() == "x\n"
        since = rest_ok(project, at + "/changes")
        assert since["label"] == "first"
        users = [e["text"] for e in session_view(project, at)["history"] if e["type"] == "user"]
        assert users == ["first"]
    finally:
        srv.close()


def test_mixed_web_headless_same_text_refuses_file_rewind_for_headless_turn(project, monkeypatch):
    """Identical Web and headless prompts must keep the Web snapshot bound to its own turn."""
    cwd = project.hub.cwd
    (cwd / "original.txt").write_text("base\n")
    srv = FakeResponses([
        [call("bash", 1, command="printf 'web\\n' > original.txt && echo created > web_only.txt")],
        [say("web ready")],
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "headless failure"}}),
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "retry failure"}}),
        [say("replayed by web")],
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(cwd, True)
        sid = rest_ok(project, "/api/sessions", {})["id"]
        at = f"/api/sessions/{sid}"
        rest_ok(project, at + "/message", {"text": "same question"})
        wait_until(lambda: not session_view(project, at)["state"]["busy"]
                   and (cwd / "web_only.txt").exists()
                   and (cwd / "original.txt").read_text() == "web\n", what="the web turn")
        folder = session.sessions_dir() / sid
        records = json.loads((folder / "messages.json").read_text(encoding="utf-8"))
        assert records and records[-1].get("commit")
        monkeypatch.chdir(cwd)
        assert cli.main(["--resume", sid, "-p", "same question"]) == 1
        wait_until(lambda: (s := session_view(project, at)["state"])["retry_id"] and not s["busy"], timeout=10,
                   what="the headless failure")
        first = session_view(project, at)["state"]["retry_id"]
        assert rest_ok(project, at + "/retry", {"retry_id": first}) == {"result": "started"}
        wait_until(lambda: len(srv.requests) == 4 and not session_view(project, at)["state"]["busy"]
                   and session_view(project, at)["state"]["retry_id"] not in (None, first), timeout=15,
                   what="the failed web retry")
        second = session_view(project, at)["state"]["retry_id"]
        assert rest_ok(project, at + "/retry", {"retry_id": second}) == {"result": "started"}
        wait_until(lambda: len(srv.requests) == 5 and not session_view(project, at)["state"]["busy"],
                   timeout=15, what="the recovered retry")
        users = [e["text"] for e in session_view(project, at)["history"] if e["type"] == "user"]
        assert users == ["same question", "same question"]
        # * The headless message has no snapshot; it must not borrow the Web turn's checkpoint.
        preview = rest_ok(project, at + "/rewind-preview?n=1")
        assert preview["files"] == [] and preview.get("off")
        for what in ("code", "both"):
            status, refused = rest_status(project, at + "/rewind", {"n": 1, "what": what})
            assert status == 409, (what, status, refused)
            assert (cwd / "original.txt").read_text() == "web\n"
            assert (cwd / "web_only.txt").read_text() == "created\n"
        assert [e["text"] for e in session_view(project, at)["history"] if e["type"] == "user"] == [
            "same question", "same question"]
        web_preview = rest_ok(project, at + "/rewind-preview?n=0")
        assert {row["path"] for row in web_preview["files"]} == {"original.txt", "web_only.txt"}
        rest_ok(project, at + "/rewind", {"n": 0, "what": "code"})
        assert (cwd / "original.txt").read_text() == "base\n"
        assert not (cwd / "web_only.txt").exists()
    finally:
        srv.close()


def test_force_rewind_refuses_to_remove_ignored_manual_file_created_between_attempts(project):
    """A forced rewind must not delete an ignored manual file that occupies a path absent from the snapshot."""
    cwd = project.hub.cwd
    srv = FakeResponses([
        [call("bash", 1, command="echo agent > x")],
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}}),
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}}),
        [call("bash", 2, command="echo B > b.txt")],
        [say("done")],
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(cwd, True)
        sid = rest_ok(project, "/api/sessions", {})["id"]
        at = f"/api/sessions/{sid}"
        rest_ok(project, at + "/message", {"text": "first"})
        rid = failed_retry_id(project, at)
        assert rid and (cwd / "x").read_text() == "agent\n"
        folder = session.sessions_dir() / sid
        records = json.loads((folder / "messages.json").read_text(encoding="utf-8"))
        assert records and records[-1].get("commit")
        (cwd / ".gitignore").write_text("x\n")
        (cwd / "x").unlink()
        assert rest_ok(project, at + "/retry", {"retry_id": rid}) == {"result": "started"}
        wait_until(lambda: len(srv.requests) == 3 and not session_view(project, at)["state"]["busy"]
                   and session_view(project, at)["state"]["retry_id"] not in (None, rid), timeout=15,
                   what="the tool-free retry failure")
        second = session_view(project, at)["state"]["retry_id"]
        (cwd / "x").write_text("manual\n")
        assert rest_ok(project, at + "/retry", {"retry_id": second}) == {"result": "started"}
        wait_until(lambda: len(srv.requests) == 5 and not session_view(project, at)["state"]["busy"],
                   what="the continued turn")
        status, refused = rest_status(project, at + "/rewind", {"n": 0, "what": "code", "force": True})
        assert status == 409 and refused.get("code") == "refused", (status, refused)
        assert (cwd / "x").read_text() == "manual\n"
        assert (cwd / "b.txt").read_text() == "B\n"
        assert (cwd / ".gitignore").read_text() == "x\n"
        users = [e["text"] for e in session_view(project, at)["history"] if e["type"] == "user"]
        assert users == ["first"]
    finally:
        srv.close()


@pytest.mark.parametrize("mode", ["messages-read", "snapshot-publish"])
def test_retry_preflight_failure_runs_no_tools_and_keeps_retry_retryable(project, monkeypatch, mode):
    """A single external read or snapshot-publication failure must abort before tools and remain retryable."""
    cwd = project.hub.cwd
    srv = FakeResponses([
        [call("bash", 1, command="echo A > a.txt")],
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}}),
        [call("bash", 2, command="echo B > b.txt")],
        [say("done")],
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(cwd, True)
        sid = rest_ok(project, "/api/sessions", {})["id"]
        at = f"/api/sessions/{sid}"
        rest_ok(project, at + "/message", {"text": "first"})
        rid = failed_retry_id(project, at)
        assert rid and (cwd / "a.txt").read_text() == "A\n"
        folder = session.sessions_dir() / sid
        if mode == "messages-read":
            messages = folder / "messages.json"
            original_read = Path.read_text
            denied = []

            def read_text(path, *args, **kwargs):
                if path == messages and not denied:
                    denied.append(True)
                    raise PermissionError("messages read denied at the OS boundary")
                return original_read(path, *args, **kwargs)

            monkeypatch.setattr(Path, "read_text", read_text)
        else:
            index = folder / "snapshots.json"
            before = index.read_bytes()
            original_replace = os.replace
            failed = []

            def replace(src, dst, *args, **kwargs):
                if Path(dst) == index and not failed:
                    failed.append(True)
                    raise OSError("snapshots publication failed at the OS boundary")
                return original_replace(src, dst, *args, **kwargs)

            monkeypatch.setattr(os, "replace", replace)
        status, refused = rest_status(project, at + "/retry", {"retry_id": rid})
        assert status == 409, (status, refused)
        if mode == "messages-read":
            assert denied == [True]
        else:
            assert failed == [True] and index.read_bytes() == before
        assert len(srv.requests) == 2
        assert not (cwd / "b.txt").exists()
        assert (cwd / "a.txt").read_text() == "A\n"
        state = session_view(project, at)["state"]
        assert not state["busy"] and state["retry_id"] == rid
        assert rest_ok(project, at + "/retry", {"retry_id": rid}) == {"result": "started"}
        wait_until(lambda: len(srv.requests) == 4 and not session_view(project, at)["state"]["busy"],
                   what="the retried turn")
        assert (cwd / "b.txt").read_text() == "B\n"
        undone = rest_ok(project, at + "/undo", {})
        assert sorted(row["path"] for row in undone["files"]) == ["a.txt", "b.txt"]
        assert not (cwd / "a.txt").exists() and not (cwd / "b.txt").exists()
    finally:
        srv.close()


def test_retry_receipt_revoked_when_binding_messages_write_fails_before_cold_reopen(project, monkeypatch):
    """A failed messages binding must revoke the retry receipt instead of leaving an unsafe cold retry."""
    cwd = project.hub.cwd
    srv = FakeResponses([
        [call("bash", 1, command="echo A > a.txt")],
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}}),
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(cwd, True)
        sid = rest_ok(project, "/api/sessions", {})["id"]
        at = f"/api/sessions/{sid}"
        folder = session.sessions_dir() / sid
        messages_path = folder / "messages.json"
        original_replace = os.replace
        failed = []

        def replace(src, dst, *args, **kwargs):
            if Path(dst) == messages_path and not failed:
                records = json.loads(Path(src).read_text(encoding="utf-8"))
                if records and records[-1].get("retry_id"):
                    failed.append(records[-1]["commit"])
                    raise OSError("messages binding write failed at the OS boundary")
            return original_replace(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, "replace", replace)
        rest_ok(project, at + "/message", {"text": "first"})
        wait_until(lambda: len(srv.requests) == 2 and not session_view(project, at)["state"]["busy"],
                   what="the failed turn")
        assert failed == [json.loads(messages_path.read_text(encoding="utf-8"))[-1]["commit"]]
        assert (cwd / "a.txt").read_text() == "A\n"
        assert session_view(project, at)["state"]["retry_id"] is None
        meta = json.loads((folder / ".state" / "meta.json").read_text(encoding="utf-8"))
        assert "model_retry" not in meta
        reopened = Agent(folder)
        reopened.log_to_stderr = False
        assert reopened.start() is True
        try:
            assert reopened.model_retry_id() is None
        finally:
            reopened.cancel()
    finally:
        srv.close()
