"""R.5b session_history lookup: validation, bounded pages, originals, reports and cut ownership."""
from __future__ import annotations

import base64
import copy
import json
import re
from pathlib import Path

import pytest

from edit_helpers import (expected_webp, image_data_url, journal_records, make_png, read_transcript, user_item,
                          write_transcript)
from fakes import FakeResponses
from fake_providers import FakeChat
from freehand import session
from freehand.runtime.agent import Agent
from r5b_helpers import (CHAT, RESPONSES, assistant_msg_id, checkpoint_receipt, configure_fixed_summarizer,
                         item_text, last_tool_result, read_checkpoints, read_meta, reply, request_items, send,
                         start_agent, start_web, tool_call, visible_user_msg_id, write_meta)
from r5b_history_helpers import (append_journal, bash_job_records, replay_items, sha256_bytes,
                                 stored_webp_files, submit_history)
import test_subagent as subagent_fixtures
from test_server import Client
from test_subagent import _HoldGate, relay_config
from waiting import wait_until

relay = subagent_fixtures.relay

SEED_LONG = "SEED answer 0 " + "Z" * 13000
SEED_TEXT = "seed question 3"


def _provider_server(provider, script):
    return FakeResponses(script) if provider == RESPONSES else FakeChat(script)


def _observe(provider, steps, state):
    """Build provider script entries that record each previous tool payload and make the next call."""
    entries = []
    for key, make in steps:
        def run(body, key=key, make=make):
            if key is not None:
                state[key] = json.loads(last_tool_result(provider, body))
            return make()
        entries.append(run)
    return entries


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_session_history_validation_search_and_read_bounds(tmp_path, provider):
    """Selectors, search pages, read continuations and journal receipts stay bounded in both dialects."""
    state = {}
    root_holder = {}
    script = [
        lambda body: tool_call(provider, "checkpoint", 1, action="add", title="Design", content="alpha"),
        lambda body: reply(provider, SEED_LONG),
    ]
    script += [lambda body, n=n: reply(provider, f"SEED answer {n}") for n in range(1, 7)]
    srv = None
    try:
        srv = _provider_server(provider, script)
        root, agent = start_agent(tmp_path, provider, srv)
        root_holder["root"] = root
        assert agent.submit("SEED first question") == ("replied", SEED_LONG)
        for n in range(1, 7):
            assert agent.submit(f"seed question {n}") == ("replied", f"SEED answer {n}")
        long_id = assistant_msg_id(root, SEED_LONG)
        user_id = visible_user_msg_id(root, SEED_TEXT)
        steps = [
            (None, lambda: tool_call(provider, "session_history", 1, query="seeD")),
            ("page1", lambda: tool_call(provider, "session_history", 2, query="seeD", offset=12)),
            ("page2", lambda: tool_call(provider, "session_history", 3, query="checkpoint")),
            ("tool", lambda: tool_call(provider, "session_history", 4, query="assistant")),
            ("kind", lambda: tool_call(provider, "session_history", 5, query="session_history")),
            ("own", lambda: tool_call(provider, "session_history", 6, query="seeD", msg_id=user_id)),
            ("bad_multi", lambda: tool_call(provider, "session_history", 7, path="config.json")),
            ("bad_path", lambda: tool_call(provider, "session_history", 8, session="other")),
            ("bad_session", lambda: tool_call(provider, "session_history", 9, query="seed", window=1)),
            ("bad_window", lambda: tool_call(provider, "session_history", 10, msg_id=long_id)),
            ("read1", lambda: tool_call(provider, "session_history", 11, msg_id=long_id, offset=12000)),
            ("read2", lambda: tool_call(provider, "session_history", 12, msg_id=long_id, window=11)),
            ("bad_window_max", lambda: tool_call(provider, "session_history", 13, msg_id=user_id, window=2)),
            ("window", lambda: tool_call(provider, "session_history", 14, msg_id=user_id, window=0)),
            ("window0", lambda: reply(provider, "bounds done")),
        ]
        srv.script.extend(_observe(provider, steps, state))
        assert agent.submit("Run bounds checks") == ("replied", "bounds done")
    finally:
        if srv is not None:
            srv.close()
    root = root_holder["root"]

    page1 = state["page1"]
    assert page1["status"] == "ok" and len(page1["messages"]) == 12
    assert page1["next_offset"] == 12
    assert all(len(row["text"]) <= 320 for row in page1["messages"])
    assert any("SEED answer 0" in row["text"] for row in page1["messages"])
    page2 = state["page2"]
    assert page2["status"] == "ok" and len(page2["messages"]) == 2 and "next_offset" not in page2
    ids1 = {row["msg_id"] for row in page1["messages"]}
    ids2 = {row["msg_id"] for row in page2["messages"]}
    assert not ids1 & ids2 and len(ids1 | ids2) == 14

    tool_rows = state["tool"]["messages"]
    assert tool_rows and all(row.get("tool") == "checkpoint" for row in tool_rows)
    assert any(row["kind"] == "tool_call" and "checkpoint" not in row["text"] for row in tool_rows)
    kind_rows = state["kind"]["messages"]
    assert len(kind_rows) == 7 and all(row["kind"] == "assistant" for row in kind_rows)
    assert state["own"]["status"] == "ok" and state["own"]["messages"] == []

    root_text = str(root)
    for key in ("bad_multi", "bad_path", "bad_session", "bad_window", "bad_window_max"):
        assert state[key]["status"] == "error", key
        assert root_text not in state[key]["error"] and "config.json" not in state[key]["error"]
    read1 = state["read1"]
    assert read1["status"] == "ok" and len(read1["messages"]) == 1
    row = read1["messages"][0]
    assert row["offset"] == 0 and row["chars"] == len(SEED_LONG)
    assert row["text"] == SEED_LONG[:12000] and row["next_offset"] == 12000
    read2 = state["read2"]["messages"][0]
    assert read2["offset"] == 12000 and read2["text"] == SEED_LONG[12000:]
    assert "next_offset" not in read2
    window = state["window"]["messages"]
    assert len(window) == 5 and window[2]["msg_id"] == user_id
    assert all(len(row["text"]) <= 12000 // len(window) for row in window)
    assert all("images" not in row and "images_unbound" not in row for row in window)
    window0 = state["window0"]["messages"]
    assert len(window0) == 1 and window0[0]["msg_id"] == user_id
    assert window0[0]["text"] == SEED_TEXT

    receipts = [record for record in journal_records(root, "tool_result") + journal_records(root, "tool_error")
                if record.get("tool") == "session_history"]
    assert receipts
    for record in receipts:
        assert "messages" not in record
        assert "seeD" not in json.dumps(record, ensure_ascii=False)
        assert "SEED answer" not in json.dumps(record, ensure_ascii=False)
        assert isinstance(record.get("summary"), str)
        assert json.loads(record["summary"])["status"] in ("ok", "error")


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_session_history_report_original_and_tamper(tmp_path, monkeypatch, relay, provider):
    """A synchronous subagent answer keeps a job_id and its complete report, but tampering hides it."""
    full_answer = "FULL_REPORT_SENTINEL " + "R" * 300 + " TAIL_TOKEN"
    monkeypatch.setenv("FREEHAND_TEST_STUB_ANSWER", full_answer)
    state = {}
    script = [lambda body: tool_call(provider, "subagent", 1, description="Report", prompt="Inspect",
                                     model="route")]
    srv = None
    try:
        srv = _provider_server(provider, script)
        delegation = relay_config(relay.script, {"route": {"provider": "Pi", "model": "test/route"}},
                                  audit="off", max_output_chars=64)
        root, agent = start_agent(tmp_path, provider, srv, subagent=delegation)

        def call_read(body):
            result = json.loads(last_tool_result(provider, body))
            assert result["status"] == "ok" and result.get("job_id") and result["summary_truncated"] is True
            state["result"] = result
            return tool_call(provider, "session_history", 2, job_id=result["job_id"])

        def search_full(body):
            state["history"] = json.loads(last_tool_result(provider, body))
            return tool_call(provider, "session_history", 3, query="TAIL_TOKEN")

        def finish(body):
            state["search"] = json.loads(last_tool_result(provider, body))
            return reply(provider, "first done")

        srv.script.extend([call_read, search_full, finish])
        assert agent.submit("ask specialist") == ("replied", "first done")

        result = state["result"]
        job_id = result["job_id"]
        artifact = Path(result["artifact"])
        assert artifact.read_bytes() == full_answer.encode("utf-8")
        assert result["summary_truncated"] is True and result["max_output_chars"] == 64
        payload = state["history"]
        assert payload["status"] == "ok" and len(payload["messages"]) == 1
        assert payload["messages"][0]["text"] == full_answer
        assert payload["messages"][0]["job_id"] == job_id
        receipts = [record for record in journal_records(root, "tool_result")
                    if record.get("tool") == "session_history" and record.get("ok") is True]
        assert len(receipts) == 2
        for receipt in receipts:
            assert "messages" not in receipt and full_answer not in json.dumps(receipt, ensure_ascii=False)
            assert json.loads(receipt["summary"])["images"] == 0
        search = state["search"]
        assert search["status"] == "ok"
        hit, = [row for row in search["messages"] if row.get("job_id") == job_id]
        assert hit["msg_id"] == payload["messages"][0]["msg_id"]
        assert "TAIL_TOKEN" in hit["text"]

        def ask_read(number):
            def run(body):
                return tool_call(provider, "session_history", number, job_id=job_id)
            return run

        def collect(key):
            def run(body):
                state[key] = json.loads(last_tool_result(provider, body))
                return reply(provider, f"{key} done")
            return run

        for key, number in (("tampered", 4), ("disabled", 5)):
            if key == "tampered":
                artifact.write_text("TAMPERED_REPORT_SENTINEL", encoding="utf-8")
            else:
                artifact.write_bytes(full_answer.encode("utf-8"))
                path = root / "log" / "journal.jsonl"
                records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
                for record in records:
                    if (record.get("kind") == "subagent_job" and record.get("state") == "terminal"
                            and record.get("job_id") == job_id):
                        record["status"] = "error"
                path.write_text("".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
                                encoding="utf-8")
            srv.script.extend([ask_read(number), collect(key)])
            assert agent.submit(f"read {key}") == ("replied", f"{key} done")
            error = state[key]
            assert error["status"] == "error", key
            text = error["error"]
            assert str(root) not in text and str(artifact) not in text
            assert full_answer not in text and "TAMPERED" not in text
    finally:
        if srv is not None:
            srv.close()


def test_partial_fork_copies_verified_report_locally(tmp_path, monkeypatch, relay):
    """A partial copy keeps the report file locally and never follows the parent after it changes."""
    full_answer = "FORK_REPORT_SENTINEL " + "F" * 140
    monkeypatch.setenv("FREEHAND_TEST_STUB_ANSWER", full_answer)
    provider = RESPONSES
    state = {}
    script = [lambda body: tool_call(provider, "subagent", 1, description="Report", prompt="Inspect",
                                     model="route")]
    srv = None
    branch_agent = None
    try:
        srv = _provider_server(provider, script)
        delegation = relay_config(relay.script, {"route": {"provider": "Pi", "model": "test/route"}},
                                  audit="off")
        root, agent = start_agent(tmp_path, provider, srv, subagent=delegation)

        def capture(body):
            result = json.loads(last_tool_result(provider, body))
            assert result["status"] == "ok" and result["job_id"]
            state["result"] = result
            return reply(provider, "first reply")

        srv.script.extend([capture, lambda body: reply(provider, "second reply")])
        assert agent.submit("first question") == ("replied", "first reply")
        assert agent.submit("second question") == ("replied", "second reply")
        result = state["result"]
        job_id = result["job_id"]
        items = read_transcript(root)
        cut = next(i for i, item in enumerate(items)
                   if item.get("role") == "user" and "second question" in item_text(item))
        branch_dir = session.fork(root, items=items[:cut], acquire_lock=False)
        assert not any(item.get("role") == "user" and "second question" in item_text(item)
                       for item in read_transcript(branch_dir))
        copy_file = branch_dir / "subagents" / f"{job_id}.txt"
        assert copy_file.read_bytes() == full_answer.encode("utf-8")
        marker = journal_records(branch_dir, "fork")[-1]
        assert marker.get("session_id") == read_meta(root)["session_id"]
        assert sha256_bytes(full_answer.encode("utf-8")) in marker.get("reports", {}).values()

        Path(result["artifact"]).write_text("PARENT_REPORT_REPLACED", encoding="utf-8")

        def branch_read(body):
            return tool_call(provider, "session_history", 2, job_id=job_id)

        def branch_done(body):
            state["branch"] = json.loads(last_tool_result(provider, body))
            return reply(provider, "branch seen")

        srv.script.extend([branch_read, branch_done])
        branch_agent = Agent(branch_dir)
        branch_agent.log_to_stderr = False
        branch_agent.start()
        assert branch_agent.submit("branch inspect") == ("replied", "branch seen")
        payload = state["branch"]
        assert payload["status"] == "ok" and payload["messages"][0]["text"] == full_answer

        copy_file.write_text("BRANCH_COPY_REPLACED", encoding="utf-8")

        def branch_again_read(body):
            return tool_call(provider, "session_history", 3, job_id=job_id)

        def branch_again_done(body):
            state["branch_tampered"] = json.loads(last_tool_result(provider, body))
            return reply(provider, "branch checked")

        srv.script.extend([branch_again_read, branch_again_done])
        assert branch_agent.submit("branch again") == ("replied", "branch checked")
        error = state["branch_tampered"]
        assert error["status"] == "error"
        assert str(branch_dir) not in error["error"] and "BRANCH_COPY_REPLACED" not in error["error"]
    finally:
        if branch_agent is not None:
            branch_agent.cancel()
        if srv is not None:
            srv.close()


@pytest.mark.parametrize("tamper", ["foreign", "missing"])
def test_inherited_bash_tail_requires_verified_fork_owner(tmp_path, tamper):
    """A damaged fork marker hides only inherited command tails; local and ordinary messages stay visible."""
    tail_one = "INHERITED_TAIL_ONE"
    tail_two = "LOCAL_TAIL_TWO"
    job_one, job_two = "bjob_" + "1" * 32, "bjob_" + "2" * 32
    msg_one, msg_two = "a" * 32, "b" * 32
    srv = FakeResponses([])
    branch_agent = None
    nested_agent = None
    try:
        root, agent = start_agent(tmp_path, RESPONSES, srv)
        srv.script.append(lambda body: reply(RESPONSES, "owner reply"))
        assert agent.submit("OWNER_MESSAGE") == ("replied", "owner reply")
        owner = read_meta(root)["session_id"]
        owner_uid = visible_user_msg_id(root, "OWNER_MESSAGE")
        running, terminal = bash_job_records(root, owner, job_one, msg_one, tail_one)
        append_journal(root, [running])
        srv.script.append(lambda body: reply(RESPONSES, "late reply"))
        assert agent.submit("late turn") == ("replied", "late reply")
        append_journal(root, [terminal])
        source = submit_history(agent, srv, RESPONSES,
                                [{"query": "INHERITED_TAIL_ONE"}, {"msg_id": owner_uid, "window": 2}])
        assert source[0]["status"] == "ok"
        tail_row, = [row for row in source[0]["messages"] if row.get("kind") == "bash_job"]
        assert tail_row["msg_id"] == msg_one and tail_one in tail_row["text"]
        assert [row["msg_id"] for row in source[1]["messages"]].count(msg_one) == 1

        branch = session.fork(root, acquire_lock=False)
        branch_owner = read_meta(branch)["session_id"]
        append_journal(branch, list(bash_job_records(branch, branch_owner, job_two, msg_two, tail_two, turn=2)))

        path = branch / "log" / "journal.jsonl"
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        marker = next(record for record in records if record.get("kind") == "fork")
        if tamper == "foreign":
            marker["session_id"] = "foreign-owner"
        else:
            marker.pop("session_id", None)
        path.write_text("".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
                        encoding="utf-8")

        branch_agent = Agent(branch)
        branch_agent.log_to_stderr = False
        branch_agent.start()
        payloads = submit_history(branch_agent, srv, RESPONSES, [
            {"query": tail_one}, {"query": "OWNER_MESSAGE"}, {"query": tail_two}])
        assert payloads[0]["status"] == "ok" and payloads[0]["messages"] == []
        assert any("OWNER_MESSAGE" in row["text"] for row in payloads[1]["messages"])
        local_row, = [row for row in payloads[2]["messages"] if row.get("kind") == "bash_job"]
        assert local_row["msg_id"] == msg_two and tail_two in local_row["text"]

        nested = session.fork(branch, acquire_lock=False)
        nested_agent = Agent(nested)
        nested_agent.log_to_stderr = False
        nested_agent.start()
        nested_payloads = submit_history(nested_agent, srv, RESPONSES, [
            {"query": tail_one}, {"query": "OWNER_MESSAGE"}, {"query": tail_two}])
        assert nested_payloads[0]["status"] == "ok" and nested_payloads[0]["messages"] == []
        assert any("OWNER_MESSAGE" in row["text"] for row in nested_payloads[1]["messages"])
        assert any(row.get("kind") == "bash_job" and msg_two == row["msg_id"]
                   for row in nested_payloads[2]["messages"])
    finally:
        for extra in (branch_agent, nested_agent):
            if extra is not None:
                extra.cancel()
        srv.close()


def test_web_branch_and_partial_fork_keep_surviving_tail_and_owner(tmp_path):
    """A late surviving tail stays readable by query, id and window; a cut launch stays out on both copies."""
    survive = "SURVIVING_LOCAL_TAIL"
    cut = "CUT_LAUNCH_TAIL"
    job_survive, job_cut = "bjob_" + "3" * 32, "bjob_" + "4" * 32
    msg_survive, msg_cut = "c" * 32, "d" * 32
    state = {}
    srv = FakeResponses([])
    client = branch_agent = partial_agent = None
    try:
        client, sid, root, seen = start_web(tmp_path, RESPONSES, srv)
        srv.script.append(lambda body: reply(RESPONSES, "first reply"))
        send(client, sid, seen, "first question")
        owner = read_meta(root)["session_id"]
        first_uid = visible_user_msg_id(root, "first question")
        running, terminal = bash_job_records(root, owner, job_survive, msg_survive, survive, turn=1)
        append_journal(root, [running])
        srv.script.append(lambda body: reply(RESPONSES, "second reply"))
        send(client, sid, seen, "second question")
        append_journal(root, [terminal])
        running_cut, terminal_cut = bash_job_records(root, owner, job_cut, msg_cut, cut, turn=2)
        append_journal(root, [running_cut, terminal_cut])

        steps = [
            (None, lambda: tool_call(RESPONSES, "session_history", 1, query=survive)),
            ("source_survive", lambda: tool_call(RESPONSES, "session_history", 2, query=cut)),
            ("source_cut", lambda: tool_call(RESPONSES, "session_history", 3, msg_id=msg_survive)),
            ("source_id", lambda: tool_call(RESPONSES, "session_history", 4, msg_id=first_uid, window=4)),
            ("source_window", lambda: reply(RESPONSES, "source seen")),
        ]
        srv.script.extend(_observe(RESPONSES, steps, state))
        send(client, sid, seen, "inspect source")

        def tails(payload):
            return [row for row in payload["messages"] if row.get("kind") == "bash_job"]

        survive_row, = tails(state["source_survive"])
        assert state["source_survive"]["status"] == "ok"
        assert survive_row["msg_id"] == msg_survive and survive in survive_row["text"]
        assert tails(state["source_cut"])[0]["msg_id"] == msg_cut
        assert state["source_id"]["status"] == "ok"
        assert state["source_id"]["messages"][0]["msg_id"] == msg_survive
        window_ids = [row["msg_id"] for row in state["source_window"]["messages"]]
        assert window_ids.count(msg_survive) == 1

        status, branched = client.request(f"/api/sessions/{sid}/branch", {"n": 0})
        assert status == 200 and branched.get("id")
        branch_root = session.sessions_dir() / branched["id"]
        assert not (branch_root / "subagents").exists()
        marker = journal_records(branch_root, "fork")[-1]
        assert marker.get("session_id") == owner and "reports" not in marker
        client.close()
        client = None

        second_uid = visible_user_msg_id(root, "second question")
        reader_requests = [
            {"query": survive}, {"msg_id": msg_survive}, {"msg_id": first_uid, "window": 4},
            {"query": cut}, {"msg_id": msg_cut}, {"msg_id": second_uid},
        ]
        branch_agent = Agent(branch_root)
        branch_agent.log_to_stderr = False
        branch_agent.start()
        branch_payloads = submit_history(branch_agent, srv, RESPONSES, reader_requests)
        branch_agent.cancel()
        branch_agent = None

        items = read_transcript(root)
        cut_at = next(i for i, item in enumerate(items)
                      if item.get("role") == "user" and item_text(item) == "second question")
        partial = session.fork(root, items=items[:cut_at], acquire_lock=False)
        assert not (partial / "subagents").exists()
        partial_marker = journal_records(partial, "fork")[-1]
        assert partial_marker.get("session_id") == owner and "reports" not in partial_marker
        partial_agent = Agent(partial)
        partial_agent.log_to_stderr = False
        partial_agent.start()
        partial_payloads = submit_history(partial_agent, srv, RESPONSES, reader_requests)

        for payloads in (branch_payloads, partial_payloads):
            assert payloads[0]["status"] == "ok"
            row, = tails(payloads[0])
            assert row["msg_id"] == msg_survive and survive in row["text"]
            assert payloads[1]["status"] == "ok"
            assert payloads[1]["messages"][0]["msg_id"] == msg_survive
            assert survive in payloads[1]["messages"][0]["text"]
            window_ids = [row["msg_id"] for row in payloads[2]["messages"]]
            assert window_ids.count(msg_survive) == 1
            assert payloads[3]["status"] == "ok" and payloads[3]["messages"] == []
            assert payloads[4]["status"] == "error" and payloads[5]["status"] == "error"
    finally:
        for extra in (partial_agent, branch_agent):
            if extra is not None:
                extra.cancel()
        if client is not None:
            client.close()
        srv.close()


@pytest.mark.parametrize("tamper", ["foreign", "missing"])
def test_fork_with_bad_source_meta_hides_inherited_tail(tmp_path, tamper):
    """A fork records a bad source owner without granting inherited command tails; local output stays visible."""
    inherited = "INHERITED_BAD_OWNER_TAIL"
    local = "LOCAL_BRANCH_TAIL"
    job_one, job_two = "bjob_" + "5" * 32, "bjob_" + "6" * 32
    msg_one, msg_two = "e" * 32, "f" * 32
    srv = FakeResponses([])
    branch_agent = None
    try:
        root, agent = start_agent(tmp_path, RESPONSES, srv)
        srv.script.append(lambda body: reply(RESPONSES, "owner reply"))
        assert agent.submit("OWNER_MESSAGE") == ("replied", "owner reply")
        owner = read_meta(root)["session_id"]
        running, terminal = bash_job_records(root, owner, job_one, msg_one, inherited, turn=1)
        append_journal(root, [running, terminal])
        meta = read_meta(root)
        if tamper == "foreign":
            meta["session_id"] = "1" * 32
        else:
            meta.pop("session_id", None)
        write_meta(root, meta)

        branch = session.fork(root, acquire_lock=False)
        branch_owner = read_meta(branch)["session_id"]
        append_journal(branch, list(bash_job_records(branch, branch_owner, job_two, msg_two, local, turn=1)))
        branch_agent = Agent(branch)
        branch_agent.log_to_stderr = False
        branch_agent.start()
        payloads = submit_history(branch_agent, srv, RESPONSES, [
            {"query": inherited}, {"query": "OWNER_MESSAGE"}, {"query": local}])
        assert payloads[0]["status"] == "ok" and payloads[0]["messages"] == []
        assert any("OWNER_MESSAGE" in row["text"] for row in payloads[1]["messages"])
        local_row, = [row for row in payloads[2]["messages"] if row.get("kind") == "bash_job"]
        assert local_row["msg_id"] == msg_two and local in local_row["text"]
    finally:
        if branch_agent is not None:
            branch_agent.cancel()
        srv.close()


def test_fork_marker_null_reports_keep_local_report_and_message(tmp_path, monkeypatch, relay):
    """A null reports field in a fork marker hides inherited reports without breaking local proof or messages."""
    parent_answer = "PARENT_INHERITED_REPORT"
    local_answer = "LOCAL_BRANCH_REPORT"
    monkeypatch.setenv("FREEHAND_TEST_STUB_ANSWER", parent_answer)
    srv = FakeResponses([])
    branch_agent = None
    try:
        root, agent = start_agent(tmp_path, RESPONSES, srv,
                                  subagent=relay_config(relay.script,
                                                       {"route": {"provider": "Pi", "model": "test/route"}},
                                                       audit="off"))
        srv.script.append(lambda body: tool_call(RESPONSES, "subagent", 1, description="Parent",
                                                 prompt="Parent inspect", model="route"))
        parent_result = {}

        def parent_done(body):
            parent_result.update(json.loads(last_tool_result(RESPONSES, body)))
            return reply(RESPONSES, "parent done")

        srv.script.append(parent_done)
        assert agent.submit("parent question") == ("replied", "parent done")
        parent_job = parent_result["job_id"]
        branch = session.fork(root, acquire_lock=False)
        marker = journal_records(branch, "fork")[-1]
        assert marker.get("session_id") and isinstance(marker.get("reports"), dict)

        monkeypatch.setenv("FREEHAND_TEST_STUB_ANSWER", local_answer)
        branch_agent = Agent(branch)
        branch_agent.log_to_stderr = False
        branch_agent.start()
        srv.script.append(lambda body: tool_call(RESPONSES, "subagent", 1, description="Local",
                                                 prompt="Local inspect", model="route"))
        local_result = {}

        def local_done(body):
            local_result.update(json.loads(last_tool_result(RESPONSES, body)))
            return reply(RESPONSES, "local done")

        srv.script.append(local_done)
        assert branch_agent.submit("local question") == ("replied", "local done")
        local_job = local_result["job_id"]

        path = branch / "log" / "journal.jsonl"
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        marker = next(record for record in records if record.get("kind") == "fork")
        marker["reports"] = None
        path.write_text("".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
                        encoding="utf-8")
        payloads = submit_history(branch_agent, srv, RESPONSES, [
            {"job_id": local_job}, {"query": "local question"}, {"job_id": parent_job}])
        assert payloads[0]["status"] == "ok"
        assert payloads[0]["messages"][0]["text"] == local_answer
        assert payloads[1]["status"] == "ok" and any(row["text"] == "local question"
                                                      for row in payloads[1]["messages"])
        assert payloads[2]["status"] == "error"
        assert str(branch) not in payloads[2]["error"] and parent_answer not in payloads[2]["error"]
    finally:
        if branch_agent is not None:
            branch_agent.cancel()
        srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_session_history_visible_user_input_keeps_literals(tmp_path, provider):
    """Display wins over expansion and verbatim literal tags survive the lookup unchanged."""
    visible = "VISIBLE_DISPLAY_QUESTION"
    expanded = "<context>\n<environment>\nHIDDEN\n</environment>\n</context>\n\n" + visible
    literal = "<context>\n<environment>\nLITERAL_KEEP\n</invoked_skill> literal"
    srv = None
    try:
        srv = _provider_server(provider, [lambda body: reply(provider, "one"),
                                          lambda body: reply(provider, "two")])
        root, agent = start_agent(tmp_path, provider, srv)
        assert agent.submit(expanded, display=visible, source=visible) == ("replied", "one")
        assert agent.submit(literal) == ("replied", "two")
        display_id = visible_user_msg_id(root, visible)
        literal_id = visible_user_msg_id(root, literal)
        payloads = submit_history(agent, srv, provider,
                                  [{"msg_id": display_id}, {"msg_id": literal_id}])
    finally:
        if srv is not None:
            srv.close()
    assert payloads[0]["status"] == "ok"
    assert payloads[0]["messages"][0]["text"] == visible
    assert payloads[1]["status"] == "ok"
    assert payloads[1]["messages"][0]["text"] == literal


@pytest.mark.parametrize("text,expected", [
    ("<context>\n<environment>\nHIDDEN\n</environment>\n</context>\n\nLEGACY_VISIBLE", "LEGACY_VISIBLE"),
    ("<context>\n<environment>\nLITERAL_NO_CLOSE", "<context>\n<environment>\nLITERAL_NO_CLOSE"),
], ids=["proven", "literal"])
def test_session_history_legacy_first_turn_context_prefix(tmp_path, text, expected):
    """Public search assigns the legacy ID; reading that ID hides only a proven preamble."""
    query = "LITERAL_NO_CLOSE" if text.endswith("LITERAL_NO_CLOSE") else "LEGACY_VISIBLE"
    state = {}
    srv = FakeResponses([])
    try:
        root, agent = start_agent(tmp_path, RESPONSES, srv)
        srv.script.append(lambda body: reply(RESPONSES, "seeded"))
        assert agent.submit("seed question") == ("replied", "seeded")
        path = root / "log" / "journal.jsonl"
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        data = bytearray()
        for record in records:
            if record.get("kind") == "user":
                record = {"ts": record.get("ts", 1.0), "turn": record.get("turn", 1),
                          "kind": "user", "text": text, "images": 0}
            data.extend((json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8"))
        path.write_bytes(bytes(data))

        def search(body):
            return tool_call(RESPONSES, "session_history", 1, query=query)

        def read_found(body):
            state["search"] = json.loads(last_tool_result(RESPONSES, body))
            rows = state["search"]["messages"]
            assert state["search"]["status"] == "ok" and len(rows) == 1
            state["legacy_id"] = rows[0]["msg_id"]
            return tool_call(RESPONSES, "session_history", 2, msg_id=state["legacy_id"])

        def finish(body):
            state["read"] = json.loads(last_tool_result(RESPONSES, body))
            return reply(RESPONSES, "legacy read")

        srv.script.extend([search, read_found, finish])
        assert agent.submit("read legacy") == ("replied", "legacy read")
    finally:
        srv.close()
    assert state["read"]["status"] == "ok"
    row = state["read"]["messages"][0]
    assert row["msg_id"] == state["legacy_id"] and row["text"] == expected


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_session_history_images_direct_only_and_verified(tmp_path, provider):
    """Only a first-page anchor read reloads verified bytes; missing, changed and external images stay out."""
    png = make_png(4, 5, b"history-image")
    part = {"type": "input_image", "image_url": image_data_url(png)}
    state = {}
    srv = None
    try:
        srv = _provider_server(provider, [lambda body: reply(provider, "first answer")])
        root, agent = start_agent(tmp_path, provider, srv)
        assert agent.submit("first upload", [part]) == ("replied", "first answer")
        uid = visible_user_msg_id(root, "first upload")
        reply_id = assistant_msg_id(root, "first answer")
        files = stored_webp_files(root)
        assert len(files) == 1 and files[0].read_bytes() == expected_webp(png)

        def call(args):
            def run(body):
                return tool_call(provider, "session_history", 1, **args)
            return run

        def wrap(key, args, done="inspected"):
            def run(body):
                state[key] = replay_items(provider, body, uid)
                state[key + "_payload"] = json.loads(last_tool_result(provider, body))
                if args is None:
                    return reply(provider, done)
                return tool_call(provider, "session_history", 2, **args)
            return run

        srv.script.append(call({"msg_id": uid}))
        srv.script.extend([
            wrap("direct", {"msg_id": uid, "offset": 1}),
            wrap("continuation", {"query": "first upload"}),
            wrap("search", {"msg_id": reply_id, "window": 2}),
            wrap("window", None),
        ])
        assert agent.submit("inspect history") == ("replied", "inspected")
        direct = state["direct"]
        assert len(direct) == 1 and direct[0][0].startswith(f"[harness] session_history {uid} ")
        assert direct[0][1] == [expected_webp(png)]
        assert state["direct_payload"]["messages"][0]["text"] == "first upload"
        assert state["direct_payload"]["messages"][0].get("images") == 1
        assert len(state["continuation"]) == 1
        assert state["continuation_payload"]["messages"][0]["offset"] == 1
        assert len(state["search"]) == 1
        assert any("first upload" in row["text"] for row in state["search_payload"]["messages"])
        assert len(state["window"]) == 1
        window_ids = [row["msg_id"] for row in state["window_payload"]["messages"]]
        assert uid in window_ids and reply_id in window_ids

        for label, damage in (("changed", "change"), ("missing", "remove")):
            if damage == "change":
                files[0].write_bytes(expected_webp(make_png(2, 2, b"other-image")))
            else:
                files[0].unlink()
            srv.script.extend([call({"msg_id": uid}), wrap(label, None, f"read {label}")])
            assert agent.submit(f"read {label}") == ("replied", f"read {label}")
            assert len(state[label]) == 1
            payload = state[label + "_payload"]
            assert payload["status"] == "ok"
            assert payload["messages"][0].get("images_unavailable") is True
        files[0].write_bytes(expected_webp(png))

        external = {"type": "input_image", "image_url": "https://example.invalid/remote.png"}
        srv.script.append(lambda body: reply(provider, "external answer"))
        assert agent.submit("external image", [external]) == ("replied", "external answer")
        external_uid = visible_user_msg_id(root, "external image")
        payloads = submit_history(agent, srv, provider, [{"msg_id": external_uid}])
        row = payloads[0]["messages"][0]
        assert payloads[0]["status"] == "ok" and row["msg_id"] == external_uid
        assert row.get("images_unbound") is True
        assert replay_items(provider, srv.requests[-1], external_uid) == []
        request_text = json.dumps(request_items(provider, srv.requests[-1]), ensure_ascii=False)
        assert "https://example.invalid/remote.png" in request_text
        assert len(stored_webp_files(root)) == 1
        receipts = [record for record in journal_records(root, "tool_result")
                    if record.get("tool") == "session_history" and record.get("ok") is True]
        assert receipts and all("messages" not in record for record in receipts)
        assert all("first upload" not in record.get("summary", "") for record in receipts)
    finally:
        if srv is not None:
            srv.close()


def test_web_rewind_and_branch_keep_only_visible_images(tmp_path):
    """Web rewind hides cut turns and images from history; a branch reloads its own local copy."""
    png_one = make_png(4, 5, b"web-one")
    png_two = make_png(3, 3, b"web-two")
    srv = FakeResponses([])
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, RESPONSES, srv)
        upload = lambda png: [{"name": "pic.png", "data": base64.b64encode(png).decode()}]
        srv.script.append(lambda body: reply(RESPONSES, "first answer"))
        send(client, sid, seen, "first upload", images=upload(png_one))
        uid_one = visible_user_msg_id(root, "first upload")
        reply_one = assistant_msg_id(root, "first answer")
        srv.script.append(lambda body: reply(RESPONSES, "second answer"))
        send(client, sid, seen, "second cut question", images=upload(png_two))
        uid_two = visible_user_msg_id(root, "second cut question")

        def direct(body):
            return tool_call(RESPONSES, "session_history", 1, msg_id=uid_one)

        def search_first(body):
            state["replay_direct"] = replay_items(RESPONSES, body, uid_one)
            return tool_call(RESPONSES, "session_history", 2, query="first upload")

        def window_first(body):
            state["replay_search"] = replay_items(RESPONSES, body, uid_one)
            state["search_payload"] = json.loads(last_tool_result(RESPONSES, body))
            return tool_call(RESPONSES, "session_history", 3, msg_id=reply_one, window=2)

        def inspect_done(body):
            state["replay_window"] = replay_items(RESPONSES, body, uid_one)
            state["window_payload"] = json.loads(last_tool_result(RESPONSES, body))
            return reply(RESPONSES, "inspected")

        state = {}
        srv.script.extend([direct, search_first, window_first, inspect_done])
        send(client, sid, seen, "inspect history")
        assert len(state["replay_direct"]) == 1
        assert state["replay_direct"][0][1] == [expected_webp(png_one)]
        assert len(state["replay_search"]) == 1 and len(state["replay_window"]) == 1
        assert state["search_payload"]["messages"]
        window_ids = [row["msg_id"] for row in state["window_payload"]["messages"]]
        assert uid_one in window_ids and reply_one in window_ids

        status, body = client.request(f"/api/sessions/{sid}/rewind", {"n": 1, "what": "conversation"})
        assert status == 200 and body["conversation"] is True and body["text"] == "second cut question"
        assert not any(item.get("role") == "user" and "second cut question" in item_text(item)
                       for item in read_transcript(root))

        def after_cut_search(body):
            return tool_call(RESPONSES, "session_history", 1, query="second cut question")

        def after_cut_read(body):
            state["cut_search"] = json.loads(last_tool_result(RESPONSES, body))
            return tool_call(RESPONSES, "session_history", 2, msg_id=uid_two)

        def after_cut_window(body):
            state["cut_read"] = json.loads(last_tool_result(RESPONSES, body))
            return tool_call(RESPONSES, "session_history", 3, msg_id=uid_one, window=4)

        def after_cut_done(body):
            state["cut_window"] = json.loads(last_tool_result(RESPONSES, body))
            return reply(RESPONSES, "rewound")

        srv.script.extend([after_cut_search, after_cut_read, after_cut_window, after_cut_done])
        send(client, sid, seen, "after rewind")
        assert state["cut_search"]["status"] == "ok" and state["cut_search"]["messages"] == []
        assert state["cut_read"]["status"] == "error"
        assert all(row["msg_id"] != uid_two for row in state["cut_window"]["messages"])

        status, branched = client.request(f"/api/sessions/{sid}/branch", {"n": 0})
        assert status == 200 and branched.get("id")
        branch_sid = branched["id"]
        branch_root = session.sessions_dir() / branch_sid
        branch_image = branch_root / "images" / f"{stored_webp_files(root)[0].stem}.webp"
        assert branch_image.read_bytes() == expected_webp(png_one)
        (root / "images" / branch_image.name).write_bytes(expected_webp(png_two))

        branch_seen = []
        client.events(branch_sid, branch_seen)

        def branch_read(body):
            return tool_call(RESPONSES, "session_history", 1, msg_id=uid_one)

        def branch_search(body):
            state["branch_replay"] = replay_items(RESPONSES, body, uid_one)
            state["branch_payload"] = json.loads(last_tool_result(RESPONSES, body))
            return tool_call(RESPONSES, "session_history", 2, query="second cut question")

        def branch_done(body):
            state["branch_search"] = json.loads(last_tool_result(RESPONSES, body))
            return reply(RESPONSES, "branch seen")

        srv.script.extend([branch_read, branch_search, branch_done])
        send(client, branch_sid, branch_seen, "branch inspect")
        assert state["branch_payload"]["status"] == "ok"
        assert state["branch_payload"]["messages"][0]["text"] == "first upload"
        assert state["branch_replay"][0][1] == [expected_webp(png_one)]
        assert state["branch_search"]["status"] == "ok" and state["branch_search"]["messages"] == []
    finally:
        if client is not None:
            client.close()
        srv.close()


def test_late_background_report_stays_at_launch_turn(tmp_path, monkeypatch, relay):
    """A child that finishes turns later is found by session_history at the turn that launched it."""
    answer = "LATE_BACKGROUND_ANSWER"
    monkeypatch.setenv("FREEHAND_TEST_STUB_ANSWER", answer)
    gate = _HoldGate(monkeypatch)
    state = {}
    srv = FakeResponses([])
    child = None
    try:
        root, agent = start_agent(
            tmp_path, RESPONSES, srv,
            subagent=relay_config(relay.script, {"route": {"provider": "Pi", "model": "test/route"}},
                                  audit="off"))
        srv.script.append(lambda body: tool_call(RESPONSES, "subagent", 1, description="Late job",
                                                 prompt="Hold for a later turn", model="route",
                                                 background=True))

        def capture(body):
            state["result"] = json.loads(last_tool_result(RESPONSES, body))
            return reply(RESPONSES, "started")

        srv.script.extend([capture, lambda body: reply(RESPONSES, "second reply"),
                           lambda body: reply(RESPONSES, "third reply")])
        assert agent.submit("launch background") == ("replied", "started")
        job_id = state["result"]["job_id"]
        user_one = visible_user_msg_id(root, "launch background")
        child = gate.next()
        assert agent.submit("second question") == ("replied", "second reply")
        assert agent.submit("third question") == ("replied", "third reply")
        gate.release(child["pid"])
        child = None
        wait_until(lambda: any(record.get("kind") == "subagent_job" and record.get("state") == "terminal"
                               and record.get("job_id") == job_id for record in journal_records(root)),
                   timeout=30, what="the held child completion")

        def read_report(body):
            return tool_call(RESPONSES, "session_history", 1, job_id=job_id)

        def read_window(body):
            state["report"] = json.loads(last_tool_result(RESPONSES, body))
            return tool_call(RESPONSES, "session_history", 2, msg_id=user_one, window=4)

        def collect(body):
            state["window"] = json.loads(last_tool_result(RESPONSES, body))
            return reply(RESPONSES, "collected")

        srv.script.extend([read_report, read_window, collect])
        assert agent.submit("read report") == ("replied", "collected")
        report = state["report"]
        assert report["status"] == "ok" and len(report["messages"]) == 1
        assert report["messages"][0]["text"] == answer and report["messages"][0]["job_id"] == job_id
        rows = state["window"]["messages"]
        positions = [index for index, row in enumerate(rows) if row.get("job_id") == job_id]
        started = next(index for index, row in enumerate(rows)
                       if row.get("kind") == "assistant" and row["text"].strip() == "started")
        assert positions and positions[0] < started
        assert rows[positions[0]]["kind"] == "subagent_job" and rows[positions[0]]["text"] == answer
    finally:
        if child is not None:
            try:
                gate.release(child["pid"])
            except OSError:
                pass
        gate.close()
        srv.close()


def test_partial_fork_cut_duplicate_user_text_keeps_exact_ids(tmp_path):
    """Identical deliveries across a cut keep distinct IDs and only the surviving ID is readable."""
    srv = FakeResponses([])
    branch_agent = None
    try:
        root, agent = start_agent(tmp_path, RESPONSES, srv)
        srv.script.extend([lambda body: reply(RESPONSES, "first reply"),
                           lambda body: reply(RESPONSES, "second reply")])
        assert agent.submit("duplicate request") == ("replied", "first reply")
        assert agent.submit("duplicate request") == ("replied", "second reply")
        records = [record for record in journal_records(root, "user")
                   if record.get("text") == "duplicate request"]
        assert len(records) == 2 and records[0]["msg_id"] != records[1]["msg_id"]
        first_id, second_id = records[0]["msg_id"], records[1]["msg_id"]
        items = read_transcript(root)
        users = [index for index, item in enumerate(items)
                 if item.get("role") == "user" and item_text(item) == "duplicate request"]
        assert len(users) == 2
        branch = session.fork(root, items=items[:users[1]], acquire_lock=False)
        assert sum(item.get("role") == "user" and item_text(item) == "duplicate request"
                   for item in read_transcript(branch)) == 1
        branch_agent = Agent(branch)
        branch_agent.log_to_stderr = False
        branch_agent.start()
        payloads = submit_history(branch_agent, srv, RESPONSES, [
            {"msg_id": first_id}, {"msg_id": second_id}, {"query": "duplicate request"}])
        assert payloads[0]["status"] == "ok"
        assert payloads[0]["messages"][0]["text"] == "duplicate request"
        assert payloads[1]["status"] == "error"
        rows = payloads[2]["messages"]
        assert rows and all(row["msg_id"] != second_id for row in rows)
        assert any(row["msg_id"] == first_id for row in rows)
    finally:
        if branch_agent is not None:
            branch_agent.cancel()
        srv.close()


def test_context_update_notice_once_and_cached_prefix_stable(tmp_path):
    """External edits add one notice, self-writes add none, and earlier request elements stay unchanged."""
    project = tmp_path / "project"
    project.mkdir()
    instructions = project / "AGENTS.md"
    instructions.write_text("PROJECT_RULE_A\n", encoding="utf-8")
    skill = project / ".agents" / "skills" / "check" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: check\ndescription: fixture check\n---\nSKILL_BODY_A\n", encoding="utf-8")
    srv = FakeResponses([])
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, RESPONSES, srv)
        srv.script.append(lambda body: reply(RESPONSES, "first"))
        send(client, sid, seen, "first question")
        prefix = copy.deepcopy(request_items(RESPONSES, srv.requests[-1]))
        assert "PROJECT_RULE_A" in json.dumps(srv.requests[-1], ensure_ascii=False)

        def updates(body):
            text = json.dumps(request_items(RESPONSES, body), ensure_ascii=False)
            return re.findall(r"<context_update>.*?</context_update>", text, re.S)

        assert updates(srv.requests[0]) == []

        instructions.write_text("PROJECT_RULE_B\n", encoding="utf-8")
        srv.script.append(lambda body: reply(RESPONSES, "second"))
        send(client, sid, seen, "second question")
        body_two = srv.requests[-1]
        assert request_items(RESPONSES, body_two)[:len(prefix)] == prefix
        two_updates = updates(body_two)
        assert len(two_updates) == 1 and "PROJECT_RULE_B" in two_updates[0]

        def write_rule(body):
            return tool_call(RESPONSES, "write_file", 1, description="Update rules", path="AGENTS.md",
                             content="PROJECT_RULE_C\n")

        def wrote(body):
            state["after_write"] = body
            return reply(RESPONSES, "wrote")

        state = {}
        srv.script.extend([write_rule, wrote])
        send(client, sid, seen, "write the rules")
        assert len(updates(state["after_write"])) == 1 and all(
            "PROJECT_RULE_C" not in item for item in updates(state["after_write"]))

        srv.script.append(lambda body: reply(RESPONSES, "third"))
        send(client, sid, seen, "third question")
        body_three = srv.requests[-1]
        assert request_items(RESPONSES, body_three)[:len(prefix)] == prefix
        assert len(updates(body_three)) == 1
        assert instructions.read_text(encoding="utf-8") == "PROJECT_RULE_C\n"

        instructions.write_text("PROJECT_RULE_D\n", encoding="utf-8")
        srv.script.append(lambda body: reply(RESPONSES, "fourth"))
        send(client, sid, seen, "fourth question")
        body_four = srv.requests[-1]
        assert request_items(RESPONSES, body_four)[:len(prefix)] == prefix
        four_updates = updates(body_four)
        assert len(four_updates) == 2
        assert any("PROJECT_RULE_B" in item for item in four_updates)
        assert any("PROJECT_RULE_D" in item for item in four_updates)
        assert all("PROJECT_RULE_C" not in item for item in four_updates)
    finally:
        if client is not None:
            client.close()
        srv.close()


def _kept_files(root):
    names = ("transcript.json", ".state/meta.json", ".state/transcript.last_good.json",
             "log/journal.jsonl", "messages.json", "checkpoints.json")
    return {name: (root / name).read_bytes() if (root / name).is_file() else None for name in names}


@pytest.mark.parametrize("form", ["inline", "reference"])
def test_web_cut_refuses_manual_image_moved_before_late_acceptance(tmp_path, form):
    """Moving a late manual image or its compact link to an earlier turn refuses rewind before mutation."""
    png = make_png(3, 4, b"moved-manual")
    srv = FakeResponses([])
    client = reopened = None
    try:
        client, sid, root, seen = start_web(tmp_path, RESPONSES, srv)
        srv.script.append(lambda body: reply(RESPONSES, "first reply"))
        send(client, sid, seen, "first question")

        def write_edit(body):
            items = read_transcript(root)
            items.append(user_item(RESPONSES, "manual image turn", [png]))
            return tool_call(RESPONSES, "write_file", 1, description="Add manual image",
                             path=str(root / "transcript.json"),
                             content=json.dumps({"items": items}, ensure_ascii=False))

        srv.script.extend([write_edit, lambda body: reply(RESPONSES, "second reply")])
        send(client, sid, seen, "second question")
        if form == "reference":
            srv.script.extend([lambda body: tool_call(RESPONSES, "checkpoint", 2, action="compact",
                                                      keep_recent_turns=0),
                               lambda body: reply(RESPONSES, "compacted")])
            send(client, sid, seen, "compact the image")
        client.close()
        client = None

        items = read_transcript(root)
        first_user = next(item for item in items
                          if item.get("role") == "user" and "first question" in item_text(item))
        source = next(item for item in items
                      if item.get("role") == "user" and "manual image turn" in item_text(item))
        moved = []
        kept = []
        for part in source["content"]:
            is_image = isinstance(part, dict) and part.get("type") == "input_image"
            is_link = (isinstance(part, dict) and part.get("type") in ("input_text", "text")
                       and "[image msg_id=" in str(part.get("text", "")))
            (moved if (is_image if form == "inline" else is_link) else kept).append(part)
        assert len(moved) == 1
        source["content"] = kept
        first_user["content"] = [*first_user["content"], *moved]
        write_transcript(root, items)

        reopened = Client(tmp_path / "project")
        at = f"/api/sessions/{sid}"
        assert reopened.request(at)[0] == 200
        before = _kept_files(root)
        sessions_before = sorted(path.name for path in session.sessions_dir().iterdir() if path.is_dir())
        status, body = reopened.request(at + "/rewind", {"n": 1, "what": "conversation"})
        assert status == 409 and body.get("code") == "refused", (status, body.get("code"), body.get("error"))
        assert _kept_files(root) == before
        assert sorted(path.name for path in session.sessions_dir().iterdir() if path.is_dir()) == sessions_before
    finally:
        if reopened is not None:
            reopened.close()
        if client is not None:
            client.close()
        srv.close()


def test_identical_replies_card_once_survives_dialect_switch_drop(tmp_path):
    """An identical reply in two turns becomes one card for its exact ID; drop after switch keeps the original."""
    repeated = "IDENTICAL_REPLY_TEXT"
    main = FakeResponses([])
    summary = FakeChat([{"content": "repeated card"}])
    chat = FakeChat([])
    try:
        configure_fixed_summarizer(summary)
        main.script.extend([lambda body: reply(RESPONSES, repeated),
                            lambda body: reply(RESPONSES, repeated)])
        root, agent = start_agent(tmp_path, RESPONSES, main)
        assert agent.submit("first question") == ("replied", repeated)
        assert agent.submit("second question") == ("replied", repeated)
        ids = [record["msg_id"] for record in journal_records(root, "assistant")
               if record.get("text") == repeated]
        assert len(ids) == 2 and ids[0] != ids[1]
        state = {}

        def summarize(body):
            return tool_call(RESPONSES, "checkpoint", 1, action="compact", summarize=[ids[1]],
                             keep_recent_turns=10)

        def carded(body):
            state["receipt"] = checkpoint_receipt(last_tool_result(RESPONSES, body))
            return reply(RESPONSES, "carded")

        main.script.extend([summarize, carded])
        assert agent.submit("card it") == ("replied", "carded")
        receipt = state["receipt"]
        assert receipt["status"] == "ok" and len(receipt["cards"]) == 1
        card = receipt["cards"][0]
        assert card["summary"] == "repeated card" and card["msg_ids"] == [ids[1]]
        items_after = read_transcript(root)
        user_positions = [index for index, item in enumerate(items_after)
                          if item.get("role") == "user"
                          and item_text(item) in ("first question", "second question")]
        copy_positions = [index for index, item in enumerate(items_after)
                          if item.get("role") == "assistant" and item_text(item) == repeated]
        assert len(user_positions) == 2 and user_positions[0] < user_positions[1]
        assert len(copy_positions) == 1
        assert user_positions[0] < copy_positions[0] < user_positions[1]
        checks = read_checkpoints(root)
        assert [entry["id"] for entry in checks["cards"]] == [card["id"]]

        agent.switch_api("fake-chat-model", CHAT, api_base=chat.url, auth="none", api_key_env=None)

        def drop_card(body):
            return tool_call(CHAT, "checkpoint", 2, action="compact", drop_cards=[card["id"]],
                             keep_recent_turns=10)

        def after_drop(body):
            state["drop"] = checkpoint_receipt(last_tool_result(CHAT, body))
            return tool_call(CHAT, "session_history", 3, msg_id=ids[1])

        def finish(body):
            state["original"] = json.loads(last_tool_result(CHAT, body))
            return reply(CHAT, "dropped")

        chat.script.extend([drop_card, after_drop, finish])
        assert agent.submit("drop it") == ("replied", "dropped")
        assert state["drop"]["status"] == "ok" and state["drop"]["dropped_cards"] == 1
        assert read_checkpoints(root)["cards"] == []
        assert state["original"]["status"] == "ok"
        assert state["original"]["messages"][0]["text"] == repeated
        assert len(summary.requests) == 1
    finally:
        main.close()
        summary.close()
        chat.close()


def _legacy_assistant_session(tmp_path, provider):
    """Build real provider history with an old prefix, a short old reply and a digest-bound exact-size reply."""
    verified_start = "VERIFIED_4000_BEGIN_"
    verified = verified_start + "V" * (4000 - len(verified_start) - 3) + "END"
    legacy_marker = "LEGACY_PREFIX_SENTINEL"
    legacy = legacy_marker + "L" * (4000 - len(legacy_marker))
    short = "SHORT_LEGACY_READABLE"
    after = "VALID_AFTER_LEGACY"
    srv = _provider_server(provider, [])
    try:
        root, agent = start_agent(tmp_path, provider, srv)
        srv.script.extend([lambda body: reply(provider, verified), lambda body: reply(provider, after)])
        assert agent.submit("verified question") == ("replied", verified)
        verified_id = assistant_msg_id(root, verified)
        verified_record = next(record for record in journal_records(root, "assistant")
                               if record.get("msg_id") == verified_id)
        assert len(verified) == len(legacy) == 4000
        assert verified_record.get("text_sha256") == sha256_bytes(verified.encode("utf-8"))
        append_journal(root, [
            {"ts": verified_record["ts"], "turn": verified_record["turn"],
             "kind": "assistant", "text": legacy},
            {"ts": verified_record["ts"], "turn": verified_record["turn"],
             "kind": "assistant", "text": short},
        ])
        assert agent.submit("after question") == ("replied", after)
        return {
            "root": root, "agent": agent, "srv": srv, "provider": provider,
            "verified": verified, "verified_id": verified_id,
            "legacy": legacy, "legacy_marker": legacy_marker, "short": short, "after": after,
            "anchor_id": visible_user_msg_id(root, "after question"),
            "after_id": assistant_msg_id(root, after),
        }
    except BaseException:
        srv.close()
        raise


def _legacy_window(history):
    """Discover position-based legacy IDs through the public window, never through a search hit."""
    payload, = submit_history(history["agent"], history["srv"], history["provider"],
                              [{"msg_id": history["anchor_id"], "window": 3}])
    assert payload["status"] == "ok"
    rows = payload["messages"]
    anchor = next((index for index, row in enumerate(rows)
                   if row.get("msg_id") == history["anchor_id"]), None)
    assert anchor is not None and anchor >= 3 and anchor + 1 < len(rows)
    return payload, rows, anchor


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_session_history_legacy_prefix_direct_read_and_offset(tmp_path, provider):
    """An unverified old prefix is not an original at any character offset."""
    history = _legacy_assistant_session(tmp_path, provider)
    try:
        _, rows, anchor = _legacy_window(history)
        legacy_id = rows[anchor - 2]["msg_id"]
        assert re.fullmatch(r"legacy-\d+-[0-9a-f]{16}", legacy_id)
        payloads = submit_history(history["agent"], history["srv"], provider, [
            {"msg_id": legacy_id},
            {"msg_id": legacy_id, "offset": 1},
            {"msg_id": legacy_id, "offset": 4000},
        ])
    finally:
        history["srv"].close()

    assert [payload["status"] for payload in payloads] == ["error", "error", "error"]
    for payload in payloads:
        error = payload.get("error")
        assert isinstance(error, str) and error
        serialized = json.dumps(payload, ensure_ascii=False)
        assert str(history["root"]) not in serialized
        assert history["legacy_marker"] not in serialized


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_session_history_legacy_prefix_window(tmp_path, provider):
    """A window marks only the unverified prefix unavailable and keeps its valid neighbors readable."""
    history = _legacy_assistant_session(tmp_path, provider)
    try:
        payload, rows, anchor = _legacy_window(history)
    finally:
        history["srv"].close()

    verified_row = rows[anchor - 3]
    legacy_row = rows[anchor - 2]
    short_row = rows[anchor - 1]
    assert verified_row.get("msg_id") == history["verified_id"]
    assert verified_row.get("unavailable") is not True and verified_row["chars"] == 4000
    assert verified_row["text"] == history["verified"][:len(verified_row["text"])]
    assert short_row.get("unavailable") is not True and short_row["text"] == history["short"]
    assert rows[anchor].get("unavailable") is not True and rows[anchor]["text"] == "after question"
    assert rows[anchor + 1].get("msg_id") == history["after_id"]
    assert rows[anchor + 1].get("unavailable") is not True
    assert rows[anchor + 1]["text"] == history["after"]
    assert legacy_row.get("unavailable") is True
    assert "text" not in legacy_row
    assert history["legacy_marker"] not in json.dumps(legacy_row, ensure_ascii=False)


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_session_history_legacy_prefix_search(tmp_path, provider):
    """Search does not present an unverified prefix as an original but still finds a short old reply."""
    history = _legacy_assistant_session(tmp_path, provider)
    try:
        _, rows, anchor = _legacy_window(history)
        legacy_id = rows[anchor - 2]["msg_id"]
        short_id = rows[anchor - 1]["msg_id"]
        long_search, short_search = submit_history(history["agent"], history["srv"], provider, [
            {"query": history["legacy_marker"]},
            {"query": history["short"]},
        ])
    finally:
        history["srv"].close()

    assert short_search["status"] == "ok"
    assert any(row.get("msg_id") == short_id and history["short"] in row.get("text", "")
               for row in short_search["messages"])
    assert long_search["status"] == "ok"
    assert all(row.get("msg_id") != legacy_id for row in long_search["messages"])
    assert history["legacy_marker"] not in json.dumps(long_search["messages"], ensure_ascii=False)


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_session_history_legacy_prefix_verified_and_short_controls(tmp_path, provider):
    """The exact-size guard admits a new digest-bound reply and a short legacy reply, including at EOF."""
    history = _legacy_assistant_session(tmp_path, provider)
    try:
        _, rows, anchor = _legacy_window(history)
        short_id = rows[anchor - 1]["msg_id"]
        assert re.fullmatch(r"legacy-\d+-[0-9a-f]{16}", short_id)
        verified_read, verified_eof, short_read = submit_history(history["agent"], history["srv"], provider, [
            {"msg_id": history["verified_id"]},
            {"msg_id": history["verified_id"], "offset": 4000},
            {"msg_id": short_id},
        ])
    finally:
        history["srv"].close()

    assert verified_read["status"] == "ok"
    verified_row = verified_read["messages"][0]
    assert verified_row["text"] == history["verified"] and verified_row["chars"] == 4000
    assert "next_offset" not in verified_row
    assert verified_eof["status"] == "ok"
    eof_row = verified_eof["messages"][0]
    assert eof_row["offset"] == eof_row["chars"] == 4000 and eof_row["text"] == ""
    assert "next_offset" not in eof_row
    assert short_read["status"] == "ok"
    assert short_read["messages"][0]["text"] == history["short"]


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_legacy_prefix_summarizer_rejects_before_service(tmp_path, provider):
    """Checkpoint resolves the old original locally and rejects it without calling the summarizer."""
    history = _legacy_assistant_session(tmp_path, provider)
    summary = FakeChat([])
    state = {}
    try:
        configure_fixed_summarizer(summary)
        _, rows, anchor = _legacy_window(history)
        legacy_id = rows[anchor - 2]["msg_id"]
        before = read_transcript(history["root"])

        def summarize(body):
            return tool_call(provider, "checkpoint", 1, action="compact", summarize=[legacy_id],
                             keep_recent_turns=10)

        def finish(body):
            state["receipt"] = checkpoint_receipt(last_tool_result(provider, body))
            return reply(provider, "rejected")

        history["srv"].script.extend([summarize, finish])
        assert history["agent"].submit("summarize legacy") == ("replied", "rejected")
        after = read_transcript(history["root"])
    finally:
        history["srv"].close()
        summary.close()

    assert state["receipt"]["status"] == "error"
    assert summary.requests == []
    assert after[:len(before)] == before
    assert not (history["root"] / "checkpoints.json").exists()
