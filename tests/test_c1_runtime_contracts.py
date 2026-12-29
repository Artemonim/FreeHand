"""C1 contracts: clean Stop journal, queue vs steering labels, session_history window diagnostics,
Windows shell diagnostics and command-shell context, and bash_jobs(wait) journal parity."""
from __future__ import annotations

import json
import os
import re
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fake_providers import _Server
from fakes import FakeResponses, call, make_session, say, send_json, send_sse, stream_events
from r5b_helpers import RESPONSES, assistant_msg_id, start_agent
from r5b_history_helpers import submit_history
from waiting import wait_until

from freehand import cli, control, diag, session
from freehand.runtime.agent import Agent, Cancelled, ModelError
from test_time_awareness import (
    LOCAL_NOON,
    harness_notes,
    human_texts,
    local_ts,
    wire_items,
)
from test_time_awareness import (
    rig as _time_rig,
)

# * Reuse the controlled-clock fixture; assigning keeps pytest collection and pyflakes usage explicit.
rig = _time_rig

EXPECTED_DIAG_TOOLS = {"edit_file", "write_file", "bash", "powershell", "cmd"}


def _rows(h: Path, kind: str | None = None) -> list[dict]:
    path = h / "log" / "journal.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return [row for row in rows if row.get("kind") == kind] if kind else rows


def _completed(text: str) -> dict:
    return {
        "id": "resp_ok", "status": "completed", "model": "fake", "output": [say(text)],
        "usage": {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 5},
    }


def _fault_reply(handler, kind: str) -> None:
    if kind == "truncated_json":
        payload, ctype = b'{"id": "resp_cut", "status": "completed", "output": [{"type": "message"', "application/json"
    elif kind == "bad_utf8":
        payload, ctype = b'{"id": "resp_cut", "output": "\xff\xfe\xfa', "application/json"
    elif kind == "incomplete_length":
        payload, ctype = b'{"id": "resp_cut"', "application/json"
    else:
        payload, ctype = (
            b'event: response.created\ndata: {"type": "response.created", '
            b'"response": {"id": "r1", "status": "in_progress", "output": []}}\n\n'
            b'data: {"type": "response.output_text',
            "text/event-stream",
        )
    handler.send_response(200)
    handler.send_header("Content-Type", ctype)
    if kind == "incomplete_length":
        handler.send_header("Content-Length", "2048")
    handler.send_header("Connection", "close")
    handler.end_headers()
    handler.wfile.write(payload)
    handler.wfile.flush()
    handler.close_connection = True


@pytest.mark.parametrize(
    "kind", ["truncated_json", "bad_utf8", "incomplete_length", "sse_cut"],
    ids=["nonstream-truncated-json", "nonstream-bad-utf8", "content-length-incomplete", "sse-cut"],
)
def test_stop_during_transport_fault_leaves_clean_journal_and_clean_next_turn(tmp_path, kind):
    stream = kind == "sse_cut"
    partial_sent, release = threading.Event(), threading.Event()

    def respond(handler, k, body):
        if k == 0:
            _fault_reply(handler, kind)
            partial_sent.set()
            assert release.wait(15)
            return
        if stream:
            send_sse(handler, stream_events(_completed("clean after stop")))
        else:
            send_json(handler, 200, _completed("clean after stop"))

    srv = _Server(respond)
    try:
        h = make_session(tmp_path, srv.url, stream=stream, auth="none", status_line=False,
                         request_max_retries=3, stream_max_retries=3)
        agent = Agent(h)
        agent.log_to_stderr = False
        agent.start()
        try:
            pool = ThreadPoolExecutor(max_workers=1)
            try:
                fut = pool.submit(agent.submit, "interruptible transport turn")
                assert partial_sent.wait(10)
                agent.cancel(wait=False)
                release.set()
                with pytest.raises(Cancelled):
                    fut.result(timeout=20)
            finally:
                release.set()
                pool.shutdown(wait=True)

            assert len(srv.requests) == 1
            assert len(_rows(agent.h, "interrupt")) == 1
            assert _rows(agent.h, "model_error") == []
            assert not [r for r in _rows(agent.h, "turn_end") if r.get("status") == "error"]

            # * interrupted() clears _cancel so the next user turn starts clean on the same session.
            assert agent.submit("next clean turn") == ("replied", "clean after stop")
            assert len(srv.requests) == 2
            assert len(_rows(agent.h, "interrupt")) == 1
            assert _rows(agent.h, "model_error") == []
        finally:
            agent.cancel()
    finally:
        release.set()
        srv.close()


@pytest.mark.parametrize(
    "kind", ["truncated_json", "bad_utf8", "incomplete_length", "sse_cut"],
    ids=["nonstream-truncated-json", "nonstream-bad-utf8", "content-length-incomplete", "sse-cut"],
)
def test_transport_fault_without_stop_is_not_silenced(tmp_path, kind):
    stream = kind == "sse_cut"

    def respond(handler, k, body):
        _fault_reply(handler, kind)

    srv = _Server(respond)
    try:
        h = make_session(tmp_path, srv.url, stream=stream, auth="none", status_line=False,
                         request_max_retries=0, stream_max_retries=0)
        agent = Agent(h)
        agent.log_to_stderr = False
        agent.start()
        try:
            agent._sleep = lambda seconds: None
            try:
                outcome = agent.submit("fault without stop")
            except Cancelled:
                pytest.fail("turn without Stop raised Cancelled")
            except (ModelError, ValueError):
                outcome = None
            assert outcome is None or outcome[0] == "error"
        finally:
            agent.cancel()
    finally:
        srv.close()

    assert _rows(agent.h, "interrupt") == []
    errors = _rows(agent.h, "model_error")
    assert errors and any(row["terminal"] is True for row in errors)


def test_stop_during_retry_after_real_429_keeps_429_and_skips_abort_error(tmp_path):
    second_started, release = threading.Event(), threading.Event()
    rate_limited = {"error": {"code": "rate_limit_exceeded", "message": "real rate limit"}}

    def respond(handler, k, body):
        if k == 0:
            send_json(handler, 429, rate_limited, {"Retry-After": "1"})
            return
        if k >= 2:
            send_json(handler, 200, _completed("recovered after stop"))
            return
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(b'{"id": "cut_retry"')
        handler.wfile.flush()
        handler.close_connection = True
        second_started.set()
        assert release.wait(15)

    srv = _Server(respond)
    try:
        h = make_session(tmp_path, srv.url, stream=False, auth="none", status_line=False,
                         request_max_retries=3, stream_max_retries=3)
        agent = Agent(h)
        agent.log_to_stderr = False
        agent.start()
        try:
            agent._sleep = lambda seconds: None
            pool = ThreadPoolExecutor(max_workers=1)
            try:
                fut = pool.submit(agent.submit, "stop after real 429")
                assert second_started.wait(10)
                assert len(_rows(agent.h, "model_error")) == 1
                agent.cancel(wait=False)
                release.set()
                with pytest.raises(Cancelled):
                    fut.result(timeout=20)
            finally:
                release.set()
                pool.shutdown(wait=True)

            assert len(srv.requests) == 2
            errors = _rows(agent.h, "model_error")
            waits = _rows(agent.h, "model_retry_wait")
            assert len(errors) == 1 and errors[0]["status"] == 429 and errors[0]["terminal"] is False
            assert len(waits) == 1 and waits[0]["status"] == 429
            assert len(_rows(agent.h, "interrupt")) == 1

            assert agent.submit("fresh turn after 429 stop") == ("replied", "recovered after stop")
            assert len(srv.requests) == 3
            assert len(_rows(agent.h, "model_error")) == 1
        finally:
            agent.cancel()
    finally:
        release.set()
        srv.close()


def test_controller_queue_label_always_delivered_and_plain_input_untouched(rig):
    entered, release = threading.Event(), threading.Event()
    q_msg = "queued-deferred-marker-51c9"
    plain_msg = "plain-direct-marker-72ab"

    def hold_turn(body):
        entered.set()
        assert release.wait(15)
        return [say("first turn done")]

    srv = rig.add_server(FakeResponses([hold_turn, [say("queue turn done")], [say("plain turn done")]]))
    h = rig.session_dir(srv.url)
    cwd = Path(json.loads((h / "config.json").read_text(encoding="utf-8"))["workdir"])
    t_q = LOCAL_NOON + 100
    t_plain = LOCAL_NOON + 300
    with closing(control.Controller(h, cwd)) as c:
        rig.clock.wall = LOCAL_NOON
        assert c.send("turn one start") == "started"
        try:
            assert entered.wait(10)
            rig.clock.wall = t_q
            assert c.send(q_msg, mode="queue") == "queued"
            rig.clock.wall = t_q + 5
            release.set()
            wait_until(lambda: not c.busy and any(
                q_msg in human_texts(wire_items(r)) for r in srv.requests[1:]),
                what="queued turn delivered")
        finally:
            release.set()
        rig.clock.wall = t_plain
        assert c.send(plain_msg) == "started"
        def plain_turn_done() -> bool:
            saved = json.loads((h / "transcript.json").read_text(encoding="utf-8"))["items"]
            return not c.busy and any(plain_msg in text for item in saved for text in human_texts([item]))

        wait_until(plain_turn_done, what="plain follow-up turn delivered")

    items = json.loads((h / "transcript.json").read_text(encoding="utf-8"))["items"]
    # * Filter to message-arrival notes first so same-timestamp status lines never count as arrivals.
    arrival_notes = [
        note for note in harness_notes(items)
        if note.startswith("[harness] ") and " message received " in note
    ]
    assert len(arrival_notes) == 2
    q_notes = [note for note in arrival_notes if local_ts(t_q) in note]
    assert len(q_notes) == 1
    assert q_notes[0].startswith("[harness] queued user message received ")
    assert f"delivered {local_ts(t_q + 5)}" in q_notes[0]

    plain_notes = [note for note in arrival_notes if local_ts(t_plain) in note]
    assert len(plain_notes) == 1
    assert plain_notes[0].startswith("[harness] user message received ")
    assert "| delivered" not in plain_notes[0]


def test_leftover_steer_label_is_not_queued(rig):
    p_wall = LOCAL_NOON
    leftover_msg = "leftover-steer-marker-4d21"
    srv = rig.add_server(FakeResponses([
        [call("timer", 1, action="list")],
        [say("turn 1 final")],
        [say("leftover steer turn reply")],
    ]))
    h = rig.session_dir(srv.url)
    cwd = Path(json.loads((h / "config.json").read_text(encoding="utf-8"))["workdir"])
    original_reply = srv.script[1]
    holder = {}

    with closing(control.Controller(h, cwd)) as c:
        def queue_inside_reply(body):
            rig.clock.wall = p_wall + 50
            holder["send_result"] = c.send(leftover_msg, mode="steer")
            rig.clock.wall = p_wall + 115
            return original_reply

        srv.script[1] = queue_inside_reply
        rig.clock.wall = p_wall
        assert c.send("turn one") == "started"
        wait_until(lambda: not c.busy and holder.get("send_result") == "queued" and any(
            leftover_msg in human_texts(wire_items(r)) for r in srv.requests),
            what="leftover steer handoff turn")

    items = json.loads((h / "transcript.json").read_text(encoding="utf-8"))["items"]
    notes = [note for note in harness_notes(items) if local_ts(p_wall + 50) in note and "message received" in note]
    assert len(notes) == 1
    assert notes[0].startswith("[harness] steering message received ")
    assert "queued user message received" not in notes[0]
    assert f"delivered {local_ts(p_wall + 115)}" in notes[0]


def test_session_history_window_diagnostics_via_agent(tmp_path):
    srv = FakeResponses([[say("seed-window-answer")]])
    try:
        root, agent = start_agent(tmp_path, RESPONSES, srv)
        assert agent.submit("seed-window-token question") == ("replied", "seed-window-answer")
        anchor = assistant_msg_id(root, "seed-window-answer")

        valid_requests = [
            {"query": "seed-window-token"},
            {"query": "seed-window-token", "window": 0},
            {"msg_id": anchor, "window": 0},
            {"msg_id": anchor, "window": 10},
        ]
        valid = submit_history(agent, srv, RESPONSES, valid_requests, text="valid window bounds")
        for payload in valid:
            assert payload["status"] == "ok"
        assert valid[0]["messages"] and valid[3]["messages"]

        bad_windows = [1.5, -1, 11, True]
        range_requests = [{"msg_id": anchor, "window": value} for value in bad_windows]
        combo_requests = [
            {"query": "seed-window-token", "window": 1},
            {"query": "seed-window-token", "window": 10},
            {"batch_id": "batch_" + "0" * 32, "window": 1},
        ]
        invalid = submit_history(agent, srv, RESPONSES, range_requests + combo_requests, text="bad windows")

        range_errors = [payload["error"] for payload in invalid[:len(range_requests)]]
        assert all(payload["status"] == "error" for payload in invalid)
        for message in range_errors:
            assert "window" in message and re.search(r"\b0\b", message) and re.search(r"\b10\b", message)
            assert "query" not in message and "batch_id" not in message

        combo_payloads = invalid[len(range_requests):]
        query_err_1, query_err_10, batch_err = [payload["error"] for payload in combo_payloads]
        assert all("window" in message for message in (query_err_1, query_err_10, batch_err))
        assert "query" in query_err_1 and "query" in query_err_10 and "batch_id" in batch_err
        assert query_err_1 != batch_err
        for message in (query_err_1, query_err_10, batch_err):
            assert message not in range_errors and "10" not in message and not re.search(r"\b0\b", message)
    finally:
        srv.close()


def _write_subagent_job(home: Path, folder: str, job_id: str, route: str, tools: dict, errors: dict | None = None):
    diag_data: dict = {"tool_calls_by_name": tools}
    if errors is not None:
        diag_data["tool_errors_by_name"] = errors
    meta = {
        "job_id": job_id, "status": "ok", "route": route, "provider": "Freehand", "model": "m1",
        "reasoning": "high", "started_at": datetime.now(UTC).isoformat(), "duration_s": 3, "diagnostics": diag_data,
    }
    path = home / "sessions" / "s1" / "subagents" / folder / "meta.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(meta), encoding="utf-8")


def test_diag_powershell_cmd_distinct_zero_shells_hidden_table_but_five_in_json(tmp_path, monkeypatch, capsys):
    home = tmp_path / "diag-home"
    monkeypatch.setenv("FREEHAND_HOME", str(home))
    _write_subagent_job(home, "c1", "job_" + "1" * 32, "SWE-Pwsh", {"powershell": 4, "edit_file": 1},
                        {"powershell": {"total": 1, "by_kind": {"timeout": 1}}})
    _write_subagent_job(home, "c2", "job_" + "2" * 32, "SWE-Cmd", {"cmd": 3})
    _write_subagent_job(home, "c3", "job_" + "3" * 32, "SWE-Quiet", {"edit_file": 2})

    groups = diag.collect(home, 7, None, None)
    by_route = {row["route"]: row for row in groups}
    assert set(by_route) == {"SWE-Pwsh", "SWE-Cmd", "SWE-Quiet"}
    for row in groups:
        assert set(row["tools"]) == EXPECTED_DIAG_TOOLS

    assert by_route["SWE-Pwsh"]["tools"]["powershell"]["calls"] == 4
    assert by_route["SWE-Pwsh"]["tools"]["powershell"]["errors"] == 1
    assert by_route["SWE-Cmd"]["tools"]["cmd"]["calls"] == 3
    # * A recorded tool_calls_by_name map proves absent tools ran 0 times; None means stats were missing.
    assert by_route["SWE-Cmd"]["tools"]["powershell"]["calls"] == 0

    text = diag.table(groups)
    assert "bash 0" not in text and "bash -" not in text
    for route in by_route:
        lines = text.splitlines()
        index = next(i for i, line in enumerate(lines) if line.startswith(f"{route} / "))
        tools_line = lines[index + 2]
        if route == "SWE-Pwsh":
            assert re.search(r"\bpowershell 4\b", tools_line) and not re.search(r"\b(bash|cmd)\b", tools_line)
        elif route == "SWE-Cmd":
            assert re.search(r"\bcmd 3\b", tools_line) and not re.search(r"\b(bash|powershell)\b", tools_line)
        else:
            assert "edit_file 2" in tools_line and not re.search(r"\b(bash|powershell|cmd)\b", tools_line)

    assert cli.main(["diag"]) == 0
    cli_text = capsys.readouterr().out
    assert "bash 0" not in cli_text and "powershell 0" not in cli_text and "cmd 0" not in cli_text
    assert re.search(r"\bpowershell 4\b", cli_text) and re.search(r"\bcmd 3\b", cli_text)

    assert cli.main(["diag", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert len(report["groups"]) == 3
    for row in report["groups"]:
        assert set(row["tools"]) == EXPECTED_DIAG_TOOLS


def _tool_item(name: str, call_id: str, arguments: dict) -> dict:
    return {"type": "function_call", "id": "fc_" + call_id, "call_id": call_id,
            "name": name, "arguments": json.dumps(arguments)}


def _launch_receipt(body: dict, call_id: str) -> dict:
    for item in body.get("input") or []:
        if item.get("type") == "function_call_output" and item.get("call_id") == call_id:
            return json.loads(item["output"])
    raise AssertionError(f"no launch receipt for {call_id}")


def test_bash_jobs_wait_positive_and_idle_timeout_are_journal_tool_results(tmp_path):
    from test_bash_jobs import host_shell, py_cmd, tool_for

    shell = host_shell()
    tool = tool_for(shell)
    work = tmp_path / "s" / "work"
    work.mkdir(parents=True)
    (work / "quick_worker.py").write_text("print('quick done')\n", encoding="utf-8")
    (work / "gate_worker.py").write_text(
        "import socket, sys\n"
        "with socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=30) as sock:\n"
        "    sock.recv(1)\n", encoding="utf-8")

    gate_listener = socket.create_server(("127.0.0.1", 0), backlog=4)
    gate_listener.settimeout(20)
    port = gate_listener.getsockname()[1]

    held_ids: list[str] = []

    def queries(body):
        held = _launch_receipt(body, f"call_{tool}_1")["job_id"]
        quick = _launch_receipt(body, f"call_{tool}_2")["job_id"]
        held_ids.append(held)
        return [
            _tool_item("bash_jobs", "bj_pos", {"action": "wait", "job_ids": [quick], "timeout_s": 20}),
            _tool_item("bash_jobs", "bj_timeout", {"action": "wait", "job_ids": [held], "timeout_s": 1}),
            _tool_item("bash_jobs", "bj_idle", {
                "action": "wait", "job_ids": [held], "timeout_s": 20, "idle_timeout_s": 1,
            }),
        ]

    srv = FakeResponses([
        [call(tool, 1, command=py_cmd(shell, "gate_worker.py", str(port)), background=True,
              description="silent held worker"),
         call(tool, 2, command=py_cmd(shell, "quick_worker.py"), background=True,
              description="quick worker")],
        queries,
        [say("waits finished")],
    ])
    try:
        h = make_session(tmp_path / "s", srv.url, auth="none", status_line=False, workdir=str(work),
                         command_shell=shell, bash_jobs={"enabled": True, "auto_background": False})
        agent = Agent(h)
        agent.log_to_stderr = False
        agent.start()
        try:
            assert agent.submit("run and wait") == ("replied", "waits finished")
            conn, _addr = gate_listener.accept()
            conn.close()
        finally:
            gate_listener.close()
            agent.cancel()
    finally:
        srv.close()

    rows = _rows(agent.h)
    expected = (("bj_pos", "ok"), ("bj_timeout", "timed_out"), ("bj_idle", "timed_out"))
    for call_id, expected_status in expected:
        matches = [r for r in rows if r.get("call_id") == call_id and r["kind"] in ("tool_result", "tool_error")]
        assert len(matches) == 1 and matches[0]["kind"] == "tool_result"
        row = matches[0]
        assert "error_kind" not in row and row["result"]["status"] == expected_status
        if call_id == "bj_pos":
            assert any(entry.get("exit_code") == 0 for entry in row["result"]["completed"])
        elif call_id == "bj_timeout":
            assert row["result"].get("reason") == "timeout"
            assert row["result"]["completed"] == [] and row["result"]["running"]
            assert all(entry["job_id"] == held_ids[0] for entry in row["result"]["running"])
        else:
            assert row["result"].get("reason") == "idle_timeout" and row["result"]["running"]
        model_item = next(it for it in json.loads((agent.h / "transcript.json").read_text(encoding="utf-8"))["items"]
                          if it.get("type") == "function_call_output" and it.get("call_id") == call_id)
        assert json.loads(model_item["output"]) == row["result"]


def test_bash_jobs_wait_cancelled_by_stop_stays_tool_error_interrupted(tmp_path):
    from test_bash_jobs import host_shell, py_cmd, tool_for

    shell = host_shell()
    tool = tool_for(shell)
    work = tmp_path / "s" / "work"
    work.mkdir(parents=True)
    (work / "gate_worker.py").write_text(
        "import socket, sys\n"
        "with socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=30) as sock:\n"
        "    sock.recv(1)\n", encoding="utf-8")

    gate_listener = socket.create_server(("127.0.0.1", 0), backlog=4)
    gate_listener.settimeout(3)
    port = gate_listener.getsockname()[1]

    def wait_query(body):
        held = _launch_receipt(body, f"call_{tool}_1")["job_id"]
        return [_tool_item("bash_jobs", "bj_cancel_wait", {"action": "wait", "job_ids": [held], "timeout_s": 20})]

    srv = FakeResponses([
        [call(tool, 1, command=py_cmd(shell, "gate_worker.py", str(port)), background=True,
              description="held worker before stop")],
        wait_query,
        [say("should not finish normally")],
    ])
    agent = None
    try:
        h = make_session(tmp_path / "s", srv.url, auth="none", status_line=False, workdir=str(work),
                         command_shell=shell, bash_jobs={"enabled": True, "auto_background": False})
        agent = Agent(h)
        agent.log_to_stderr = False
        agent.start()

        def stop_on_wait(kind, data):
            if kind == "tool_start" and data.get("call_id") == "bj_cancel_wait":
                agent.cancel(wait=False)

        agent.observer = stop_on_wait
        with pytest.raises(Cancelled):
            agent.submit("start wait and stop")
    finally:
        if agent is not None:
            agent.cancel()
        try:
            conn, _addr = gate_listener.accept()
            conn.close()
        except (OSError, socket.timeout):
            pass
        gate_listener.close()
        srv.close()

    rows = _rows(agent.h)
    matches = [r for r in rows if r.get("call_id") == "bj_cancel_wait" and r["kind"] in ("tool_result", "tool_error")]
    assert len(matches) == 1 and matches[0]["kind"] == "tool_error"
    assert matches[0]["error_kind"] == "interrupted" and matches[0]["result"]["status"] == "cancelled"
    assert len(_rows(agent.h, "interrupt")) == 1


def _part_texts(content: list) -> str:
    return "".join(part.get("text", "") for part in content if isinstance(part, dict))


def _shell_lines(text: str) -> list[str]:
    match = re.search(r"<environment>\n(.*?)\n</environment>", text, re.S)
    assert match is not None
    return [line for line in match.group(1).splitlines() if line.startswith("shell: ")]


def _raw_shell_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith("shell: ")]


def test_shell_environment_default_bash_login_hint_and_native_names(tmp_path, monkeypatch):
    monkeypatch.setenv("SHELL", "/usr/bin/zsh")
    for kind in (None, "bash"):
        raw = session.environment(tmp_path, command_shell=kind)
        lines = _raw_shell_lines(raw)
        assert "<environment>" not in raw and "</environment>" not in raw
        assert lines == ["shell: zsh (commands run in bash -lc)"]
        tag_lines = _shell_lines(session.context_block(tmp_path, project=False, command_shell=kind))
        assert tag_lines == lines

    for kind in ("powershell", "pwsh", "cmd"):
        raw = session.environment(tmp_path, command_shell=kind)
        assert "<environment>" not in raw and _raw_shell_lines(raw) == [f"shell: {kind}"]
        assert _shell_lines(session.context_block(tmp_path, project=False, command_shell=kind)) == [f"shell: {kind}"]


@pytest.mark.skipif(os.name != "nt", reason="native command_shell is Windows-only")
@pytest.mark.parametrize("kind", ["pwsh", "cmd"])
def test_controller_first_context_reports_native_shell_on_windows(tmp_path, kind):
    srv = FakeResponses([[say("native context reply")]])
    try:
        work = tmp_path / "work"
        work.mkdir()
        h = session.create(work, interactive=True, overrides={
            "api_base": srv.url, "model": "fake", "auth": "none", "api_key_env": None,
            "status_line": False, "command_shell": kind, "session_titles": "off",
        })
        cwd = Path(json.loads((h / "config.json").read_text(encoding="utf-8"))["workdir"])
        with closing(control.Controller(h, cwd)) as c:
            assert c.send("first native turn") == "started"
            wait_until(lambda: not c.busy and srv.requests, what="first native turn completed")
        user_item = next(it for it in srv.requests[0]["input"] if it.get("role") == "user")
        content = user_item["content"]
        text = content if isinstance(content, str) else _part_texts(content)
        assert _shell_lines(text) == [f"shell: {kind}"]
    finally:
        srv.close()


def test_controller_first_context_default_keeps_bash_login_hint(tmp_path):
    srv = FakeResponses([[say("default context reply")]])
    try:
        work = tmp_path / "work-default"
        work.mkdir()
        h = session.create(work, interactive=True, overrides={
            "api_base": srv.url, "model": "fake", "auth": "none", "api_key_env": None,
            "status_line": False, "session_titles": "off",
        })
        cwd = Path(json.loads((h / "config.json").read_text(encoding="utf-8"))["workdir"])
        with closing(control.Controller(h, cwd)) as c:
            assert c.send("first default turn") == "started"
            wait_until(lambda: not c.busy and srv.requests, what="first default turn completed")
        user_item = next(it for it in srv.requests[0]["input"] if it.get("role") == "user")
        content = user_item["content"]
        text = content if isinstance(content, str) else _part_texts(content)
        lines = _shell_lines(text)
        assert len(lines) == 1 and lines[0].endswith(" (commands run in bash -lc)")
    finally:
        srv.close()
