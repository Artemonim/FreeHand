"""R.5 delivery keeps each child's complete final report in the parent conversation."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import threading

import pytest

import test_subagent as fixtures

relay = fixtures.relay
relay_gate = fixtures.relay_gate
job_session = fixtures.job_session
_MISSING = object()


@pytest.fixture(autouse=True)
def _isolated_freehand_home(tmp_path, monkeypatch):
    """Keep child state in a unique delegated temporary home, never the operator's home."""
    root = os.environ.get("AGENTRELAY_TEMP")
    if root:
        home = Path(tempfile.mkdtemp(prefix="r5-delivery-", dir=root))
    else:
        home = tmp_path / "freehand-home"
        home.mkdir()
    monkeypatch.setenv("FREEHAND_HOME", str(home))


def _strings(value: object):
    """Yield strings, including strings nested in JSON-encoded tool outputs."""
    if isinstance(value, str):
        yield value
        candidates = [value]
        if "\n" in value:
            candidates.append(value.split("\n", 1)[1])
        for candidate in candidates:
            try:
                decoded = json.loads(candidate)
            except (TypeError, ValueError):
                continue
            if decoded != candidate:
                yield from _strings(decoded)
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _strings(key)
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _request_text(request: dict) -> str:
    return "\n".join(_strings(request["input"]))


def _tool_output(server, call_id: str) -> tuple[dict, dict]:
    """Find a tool result in the actual subsequent model request."""
    for request in server.requests:
        for item in request["input"]:
            if item.get("type") == "function_call_output" and item.get("call_id") == call_id:
                return json.loads(item["output"]), request
    raise AssertionError(f"No parent request contains {call_id}")


def _long_final(marker: str) -> str:
    text = "\n\n".join(f"{marker}-{index:04d}-" + "x" * 180 for index in range(120))
    assert len(text) > 20_000
    return text


def _set_report(monkeypatch, *, answer: str, final_answer=_MISSING, status: str = "ok",
                exit_code: int = 0, reason: str = "") -> None:
    """Use separate relay inputs because Windows limits each environment variable to 32767 chars."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_ANSWER", answer)
    overrides = {"status": status}
    if final_answer is not _MISSING:
        overrides["final_answer"] = final_answer
    if reason:
        overrides["reason"] = reason
    monkeypatch.setenv("FREEHAND_TEST_STUB_REPORT_JSON", json.dumps(overrides))
    if exit_code:
        monkeypatch.setenv("FREEHAND_TEST_STUB_REPORT_EXIT", str(exit_code))
    else:
        monkeypatch.delenv("FREEHAND_TEST_STUB_REPORT_EXIT", raising=False)


def _route(provider: str = "Kimi") -> dict:
    return {"route": {"provider": provider, "model": f"test/{provider.lower()}"}}


def _run_foreground(job_session, *, provider: str = "Kimi", limit: int = 1_000_000):
    agent, server, pool = job_session([
        [fixtures.call("subagent", 1, description="Deliver", prompt="Return the report", model="route")],
        [fixtures.say("finished")],
    ], _route(provider), settings={"max_output_chars": limit})
    assert pool.submit(agent.submit, "Delegate the report").result(timeout=20) == ("replied", "finished")
    return _tool_output(server, "call_subagent_1")


def _assert_full_delivery(result: dict, request: dict, final: str, progress: str) -> None:
    assert result["status"] == "ok"
    assert result["summary"] == final
    assert result["summary_truncated"] is False
    assert Path(result["artifact"]).read_text(encoding="utf-8") == final
    delivered = _request_text(request)
    assert final in delivered
    assert progress not in delivered


@pytest.mark.parametrize("provider", ["Kimi", "Dsh"])
def test_foreground_acp_final_answer_reaches_next_parent_request_uncut(
        job_session, monkeypatch, provider):
    """ACP progress stays out of the answer while a multi-paragraph final report survives intact."""
    final = _long_final("FOREGROUND-" + provider)
    progress = f"PROGRESS-BEFORE-TOOL-CALL-{provider}\nTOOL_CALL-{provider}"
    _set_report(monkeypatch, answer=progress + "\n\n" + final, final_answer=final)

    result, request = _run_foreground(job_session, provider=provider, limit=30_000)

    _assert_full_delivery(result, request, final, progress)
    assert result["answer_chars"] == len(final)
    assert result["max_output_chars"] == 30_000


def test_parallel_fanout_does_not_divide_the_per_result_delivery_budget(
        job_session, relay_gate, monkeypatch):
    """Every parallel child gets the same whole final report rather than a fraction of one budget."""
    final = _long_final("FANOUT")
    progress = "PROGRESS-FANOUT-BEFORE-TOOL-CALL"
    _set_report(monkeypatch, answer=progress + "\n\n" + final, final_answer=final)
    names = ["alpha", "beta", "gamma"]
    routes = {name: {"provider": "Kimi", "model": f"test/{name}"} for name in names}
    agent, server, pool = job_session([
        [fixtures.call("subagent", 1, description="Fanout", prompt="Return each report", models=names)],
        [fixtures.say("finished")],
    ], routes, settings={"max_parallel": 2, "max_output_chars": 30_000})

    running = pool.submit(agent.submit, "Delegate one prompt")
    first, second = relay_gate.next(), relay_gate.next()
    relay_gate.release(first["pid"])
    third = relay_gate.next()
    relay_gate.release(second["pid"])
    relay_gate.release(third["pid"])
    assert running.result(timeout=20) == ("replied", "finished")

    batch, request = _tool_output(server, "call_subagent_1")
    assert (batch["status"], batch["count"], batch["succeeded"], batch["failed"]) == ("ok", 3, 3, 0)
    assert len(batch["results"]) == 3
    for result in batch["results"]:
        _assert_full_delivery(result, request, final, progress)
        assert result["max_output_chars"] == 30_000


def test_job_wait_delivers_the_full_final_report(job_session, relay_gate, monkeypatch):
    """Waiting on a real background job returns the complete ACP final answer to the parent."""
    final = _long_final("WAIT")
    progress = "PROGRESS-WAIT-BEFORE-TOOL-CALL"
    _set_report(monkeypatch, answer=progress + "\n\n" + final, final_answer=final)
    agent, server, pool = job_session([
        [fixtures.call("subagent", 1, description="Child", prompt="report", model="route", background=True)],
        [fixtures.call("subagent_jobs", 2, action="wait", timeout_s=30)],
        [fixtures.say("finished")],
    ], _route(), settings={"max_output_chars": 30_000, "audit": "off"})
    waiting = threading.Event()

    def observe(kind, event):
        if kind == "tool_start" and event.get("call_id") == "call_subagent_jobs_2":
            waiting.set()

    agent.observer = observe
    running = pool.submit(agent.submit, "Start and wait")
    child = relay_gate.next()
    assert waiting.wait(20)
    relay_gate.release(child["pid"])
    assert running.result(timeout=20) == ("replied", "finished")

    waited, request = _tool_output(server, "call_subagent_jobs_2")
    assert waited["status"] == "ok" and waited["running"] == []
    completed, = waited["completed"]
    _assert_full_delivery(completed, request, final, progress)


@pytest.mark.parametrize("limit,truncated", [(30_000, False), (64, True)], ids=["whole", "guarded"])
def test_automatic_note_preserves_full_output_or_marks_its_own_artifact(
        job_session, relay_gate, monkeypatch, limit, truncated):
    """Automatic delivery uses one guard per result and retains the complete artifact on truncation."""
    final = _long_final("NOTE")
    progress = "PROGRESS-NOTE-BEFORE-TOOL-CALL"
    _set_report(monkeypatch, answer=progress + "\n\n" + final, final_answer=final)
    other_tool = fixtures.call("write_file", 2, description="Write marker", path="parent.txt", content="parent")
    agent, server, pool = job_session([
        [fixtures.call("subagent", 1, description="Child", prompt="report", model="route", background=True),
         other_tool],
        [fixtures.say("finished")],
    ], _route(), settings={"max_output_chars": limit, "audit": "off"}, file_tools={"enabled": True})
    parent_tool, allow_parent, terminal = threading.Event(), threading.Event(), threading.Event()

    def observe(kind, event):
        if kind == "tool_end" and event.get("call_id") == other_tool["call_id"]:
            parent_tool.set()
            allow_parent.wait(20)
        if kind == "subagent_job" and event.get("state") == "terminal":
            terminal.set()

    agent.observer = observe
    running = pool.submit(agent.submit, "Finish a job during the parent tool")
    child = relay_gate.next()
    try:
        assert parent_tool.wait(20)
        relay_gate.release(child["pid"])
        assert terminal.wait(20)
    finally:
        allow_parent.set()
    assert running.result(timeout=20) == ("replied", "finished")

    request = next(request for request in server.requests if fixtures.job_notices(request))
    notice, = fixtures.job_notices(request)
    assert notice["status"] == "ok"
    assert Path(notice["artifact"]).read_text(encoding="utf-8") == final
    if truncated:
        assert notice["summary_truncated"] is True
        assert notice["max_output_chars"] == limit
        assert notice["summary"].startswith(final[:limit])
        assert notice["artifact"] in notice["summary"]
        assert notice["summary"] != final
    else:
        _assert_full_delivery(notice, request, final, progress)


def test_uncollected_long_final_is_delivered_after_reopen(job_session, relay, relay_gate, monkeypatch):
    """Recovery from the pending journal delivers the same complete report on the next real model request."""
    final = _long_final("REOPEN")
    progress = "PROGRESS-REOPEN-BEFORE-TOOL-CALL"
    _set_report(monkeypatch, answer=progress + "\n\n" + final, final_answer=final)
    agent, server, pool = job_session([
        [fixtures.call("subagent", 1, description="Child", prompt="report", model="route", background=True)],
        [fixtures.say("started")],
    ], _route(), settings={"max_output_chars": 30_000, "audit": "off"})
    running = pool.submit(agent.submit, "Start in the background")
    child = relay_gate.next()
    assert running.result(timeout=20) == ("replied", "started")
    started, _ = _tool_output(server, "call_subagent_1")
    job_id = started["job_id"]
    relay_gate.release(child["pid"])
    pool.submit(agent.drain_subagents).result(timeout=20)

    reopened = fixtures.Agent(agent.h)
    assert reopened.start()
    server.script.extend([[fixtures.say("received")]])
    try:
        assert pool.submit(reopened.submit, "Collect the result").result(timeout=20) == ("replied", "received")
        request = next(request for request in server.requests if fixtures.job_notices(request))
        notice, = fixtures.job_notices(request)
        assert notice["job_id"] == job_id
        _assert_full_delivery(notice, request, final, progress)
        assert len(fixtures.traces(relay)) == 1
    finally:
        reopened.cancel()


def test_present_empty_acp_final_does_not_fall_back_to_progress(job_session, monkeypatch):
    """A present empty final_answer is meaningful and must not be replaced by the legacy answer."""
    legacy = "PROGRESS-EMPTY-FINAL\n\nLEGACY-MUST-NOT-BE-DELIVERED"
    _set_report(monkeypatch, answer=legacy, final_answer="")

    result, request = _run_foreground(job_session)

    assert result["status"] == "ok" and result["summary"] == ""
    assert result["answer_chars"] == 0 and result["summary_truncated"] is False
    assert Path(result["artifact"]).read_text(encoding="utf-8") == ""
    assert legacy not in _request_text(request)


def test_absent_acp_final_uses_the_legacy_answer(job_session, monkeypatch):
    """Older successful ACP relays without final_answer retain their legacy answer behavior."""
    legacy = "LEGACY-FALLBACK-FINAL\n\nSECOND-PARAGRAPH"
    _set_report(monkeypatch, answer=legacy)

    result, request = _run_foreground(job_session)

    assert result["status"] == "ok" and result["summary"] == legacy
    assert Path(result["artifact"]).read_text(encoding="utf-8") == legacy
    assert legacy in _request_text(request)


def test_failed_null_acp_final_keeps_legacy_diagnostics(job_session, monkeypatch):
    """A failed report cannot use a null final_answer to erase its legacy diagnostic output."""
    diagnostics = "LEGACY-DIAGNOSTIC-7f2\nDIAGNOSTIC-DETAIL-7f2"
    reason = "SYSTEM-ERROR-7f2"
    _set_report(monkeypatch, answer=diagnostics, final_answer=None, status="failed", exit_code=1, reason=reason)

    result, request = _run_foreground(job_session)

    assert result["status"] != "ok"
    assert diagnostics in result["summary"]
    assert diagnostics in _request_text(request)
    assert result["reason"] == reason


def test_automatic_note_applies_the_guard_per_result_not_per_batch(
        job_session, relay_gate, monkeypatch):
    """Two results in one notification retain independent limits, markers, and complete artifacts."""
    final = _long_final("MULTI-NOTE")
    progress = "PROGRESS-MULTI-NOTE-BEFORE-TOOL-CALL"
    limit = 64
    _set_report(monkeypatch, answer=progress + "\n\n" + final, final_answer=final)
    parent_tool = fixtures.call("write_file", 3, description="Write marker", path="parent.txt", content="parent")
    agent, server, pool = job_session([
        [fixtures.call("subagent", 1, description="One", prompt="first", model="route", background=True),
         fixtures.call("subagent", 2, description="Two", prompt="second", model="route", background=True),
         parent_tool],
        [fixtures.say("finished")],
    ], _route(), settings={"max_parallel": 2, "max_output_chars": limit, "audit": "off"},
        file_tools={"enabled": True})
    parent_started, allow_parent, both_terminal = threading.Event(), threading.Event(), threading.Event()
    terminal_count = 0
    terminal_lock = threading.Lock()

    def observe(kind, event):
        nonlocal terminal_count
        if kind == "tool_end" and event.get("call_id") == parent_tool["call_id"]:
            parent_started.set()
            allow_parent.wait(20)
        if kind == "subagent_job" and event.get("state") == "terminal":
            with terminal_lock:
                terminal_count += 1
                if terminal_count == 2:
                    both_terminal.set()

    agent.observer = observe
    running = pool.submit(agent.submit, "Finish two jobs during the parent tool")
    first, second = relay_gate.next(), relay_gate.next()
    try:
        assert parent_started.wait(20)
        relay_gate.release(first["pid"])
        relay_gate.release(second["pid"])
        assert both_terminal.wait(20)
    finally:
        allow_parent.set()
    assert running.result(timeout=20) == ("replied", "finished")

    request = next(request for request in server.requests if len(fixtures.job_notices(request)) == 2)
    notices = fixtures.job_notices(request)
    assert len({notice["job_id"] for notice in notices}) == 2
    assert len({notice["artifact"] for notice in notices}) == 2
    for notice in notices:
        assert notice["summary_truncated"] is True
        assert notice["max_output_chars"] == limit
        assert notice["summary"].startswith(final[:limit])
        assert notice["artifact"] in notice["summary"]
        assert Path(notice["artifact"]).read_text(encoding="utf-8") == final
