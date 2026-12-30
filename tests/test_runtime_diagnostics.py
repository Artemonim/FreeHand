"""Structured transport, error, and tool diagnostics through real Agent entry points."""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import queue
import shutil
import socket
import struct
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fake_providers import FakeChat
from fake_ws import GUID, _frame, _read_frame
from fakes import FakeResponses, call, make_session, say, stream_events
from test_reborn_r5b_recovery import _partial_journal_write

from freehand import cli, export
from freehand.runtime import diagnostics, session_history
from freehand.runtime.agent import USAGE_LIMIT_CODE, Agent, Cancelled

PRIVATE_SERVER_TEXT = "private-server-detail-7f9a2c-should-not-be-journaled"


def _rows(h: Path, kind: str | None = None) -> list[dict]:
    lines = (h / "log" / "journal.jsonl").read_text(encoding="utf-8").splitlines()
    rows = [json.loads(line) for line in lines]
    return [r for r in rows if r.get("kind") == kind] if kind else rows


def _new_agent(tmp_path, srv, name="s", **config) -> Agent:
    config.setdefault("auth", "none")
    config.setdefault("status_line", False)
    h = make_session(tmp_path / name, srv.url, **config)
    agent = Agent(h)
    agent.log_to_stderr = False
    agent.start()
    return agent


def _tool_item(name: str, call_id: str, arguments) -> dict:
    raw = arguments if isinstance(arguments, str) else json.dumps(arguments)
    return {"type": "function_call", "id": "fc_" + call_id, "call_id": call_id,
            "name": name, "arguments": raw}


def _wire_reasoning_count(items: list) -> int:
    return sum(1 for item in items if isinstance(item, dict) and item.get("type") == "reasoning")


def _has_key(value, key: str) -> bool:
    if isinstance(value, dict):
        return key in value or any(_has_key(v, key) for v in value.values())
    if isinstance(value, list):
        return any(_has_key(v, key) for v in value)
    return False


@pytest.mark.parametrize("mode,expected_auth", [("none", "none"), ("api_key", "api_key"), ("chatgpt", "chatgpt")])
def test_http_model_call_matches_wire_sendable_reasoning_and_auth(
        tmp_path, monkeypatch, mode, expected_auth):
    script = [
        [{"type": "reasoning", "id": "unencrypted-out", "summary": []}, say("first answer")],
        [say("second answer")],
    ]
    srv = FakeResponses(script)
    try:
        monkeypatch.setenv("FH_DIAG_TEST_KEY", "dummy-test-key-not-a-live-credential")
        agent = _new_agent(tmp_path, srv, auth="api_key" if mode == "api_key" else mode,
                           api_key_env="FH_DIAG_TEST_KEY" if mode == "api_key" else None)
        if mode == "chatgpt":
            monkeypatch.setattr("freehand.runtime.providers.official_responses",
                                lambda cfg: str(cfg.get("api_base", "")).rstrip("/") == srv.url)
            monkeypatch.setattr(agent, "credentials",
                                lambda force_refresh=False: ("dummy-test-token-not-live", "chatgpt"))
        assert agent.submit("first question") == ("replied", "first answer")
        # * Reasoning blocks without ciphertext stay in transcript history but are unsendable on the wire.
        agent.items.append({"type": "reasoning", "id": "manual-unencrypted", "summary": []})
        agent.save_transcript()
        assert agent.submit("follow-up") == ("replied", "second answer")
    finally:
        srv.close()

    calls = _rows(agent.h, "model_call")
    assert len(calls) == 2 and len(srv.requests) == 2
    # * FakeResponses emits one encrypted item while the script adds one plaintext reasoning item.
    assert calls[0]["reasoning_items_out"] == 2
    assert calls[1]["reasoning_items_out"] == 1
    assert calls[0]["reasoning_items_in"] == 0
    wire_in = [_wire_reasoning_count(body["input"]) for body in srv.requests]
    assert wire_in == [0, 1]
    assert [row["reasoning_items_in"] for row in calls] == wire_in
    assert sum(1 for it in agent.items if it.get("type") == "reasoning") >= 2
    for row in calls:
        assert row["transport"] == "http" and row["auth_kind"] == expected_auth
        for key in ("reasoning_items_in", "reasoning_items_out"):
            assert type(row[key]) is int and row[key] >= 0
            assert PRIVATE_SERVER_TEXT not in json.dumps(row[key])
    assert not _has_key(json.loads((agent.h / "transcript.json").read_text()), "reasoning_items_in")


def test_summary_call_has_compaction_purpose_and_usage_pair(tmp_path):
    usage = lambda body, k: {"input_tokens": 700 + 10 * k, "input_tokens_details": {"cached_tokens": 50 * k},
                             "output_tokens": 20 + k, "output_tokens_details": {"reasoning_tokens": 3}}
    main_replies = iter(["one", "two", "three", "after summary"])

    def respond(body):
        # * Summary calls are tool-less; main turns carry tool specs regardless of the summary part count.
        if not body.get("tools"):
            return [say("s")]
        return [say(next(main_replies, "unexpected extra main call"))]

    srv = FakeResponses([respond] * 64, usage=usage)
    try:
        agent = _new_agent(tmp_path, srv, context_window=32000,
                           compaction={"enabled": False, "keep_recent_tokens": 20, "reserve_tokens": 5})
        _asymmetric_history(agent)
        assert agent.compact_context(force=True) is True
        assert agent.submit("turn after compact") == ("replied", "after summary")
    finally:
        srv.close()

    rows = _rows(agent.h, "model_call")
    assert len(rows) == len(srv.requests)
    summary_indices = [i for i, row in enumerate(rows) if row.get("purpose") == "compaction"]
    plain_indices = [i for i, row in enumerate(rows) if row.get("purpose") != "compaction"]
    assert summary_indices and len(summary_indices) + len(plain_indices) == len(rows)
    assert all(not srv.requests[i].get("tools") for i in summary_indices)
    assert all(srv.requests[i].get("tools") for i in plain_indices)
    for i, row in enumerate(rows):
        assert row["input_tokens"] == 700 + 10 * i and row["output_tokens"] == 20 + i
        assert row["cached_tokens"] == 50 * i
        assert row["reasoning_items_in"] == _wire_reasoning_count(srv.requests[i]["input"])
    saved = json.loads((agent.h / ".state" / "meta.json").read_text(encoding="utf-8"))
    assert saved["input_tokens"] == sum(r["input_tokens"] for r in rows)
    assert saved["output_tokens"] == sum(r["output_tokens"] for r in rows)


def test_ws_steered_chain_counts_each_segment_out_and_full_in_once(tmp_path):
    from fake_ws import FakeResponsesWS

    rs = lambda rid: {"type": "reasoning", "id": rid, "summary": [], "encrypted_content": "enc-" + rid}
    first = [rs("r1"), rs("r2"), say("initial done")]
    held = {"output": [rs("r3"), say("partial before steer")], "hold": True,
            "continue": [rs("r4"), rs("r5"), say("steered continuation")]}
    srv = FakeResponsesWS([first, held])
    try:
        h = make_session(tmp_path, srv.url, mid_turn_steering=True, auth="none", status_line=False)
        agent = Agent(h)
        agent.log_to_stderr = False
        agent.start()
        agent.steerable = True

        def steer():
            assert srv.holding.wait(10)
            agent.queue_message("change direction")

        worker = threading.Thread(target=steer, daemon=True)
        worker.start()
        assert agent.submit("start ws") == ("replied", "initial done")
        status, reply = agent.submit("steerable turn")
        assert status == "replied" and "partial before steer" in reply and reply.endswith("steered continuation")
        worker.join(timeout=15)
        assert not worker.is_alive()
    finally:
        srv.close()

    rows = _rows(agent.h, "model_call")
    assert len(rows) == 3 and len(srv.creates) == 2 and len(srv.steers) == 1
    assert all(row["transport"] == "websocket" and row["auth_kind"] == "none" for row in rows)
    assert not rows[0].get("ws_continuation") and not rows[1].get("ws_continuation")
    assert rows[2].get("ws_continuation") is True
    assert rows[0]["reasoning_items_out"] == 2 and rows[0]["reasoning_items_in"] == 0
    assert rows[1]["reasoning_items_out"] == 1
    assert rows[1]["reasoning_items_in"] == _wire_reasoning_count(srv.creates[1]["input"])
    assert rows[1]["reasoning_items_in"] >= 2
    # * Continuation segments report only new reasoning output, never concatenated chain input.
    assert rows[2]["reasoning_items_in"] == 0 and rows[2]["reasoning_items_out"] == 2
    saved = json.loads((agent.h / ".state" / "meta.json").read_text(encoding="utf-8"))
    assert saved["model_calls"] == 3


def test_ws_handshake_refusal_falls_back_once_without_repeating(tmp_path):
    from fake_ws import FakeResponsesWS

    srv = FakeResponsesWS([[say("http answer one")], [say("http answer two")]], refuse=403)
    try:
        h = make_session(tmp_path, srv.url, mid_turn_steering=True, auth="none", status_line=False)
        agent = Agent(h)
        agent.log_to_stderr = False
        agent.start()
        agent.steerable = True
        assert agent.submit("go over http") == ("replied", "http answer one")
        assert agent.submit("stay on http") == ("replied", "http answer two")
    finally:
        srv.close()

    errors = _rows(agent.h, "model_error")
    fallbacks = _rows(agent.h, "transport_fallback")
    calls = _rows(agent.h, "model_call")
    assert len(errors) == 1 and errors[0]["terminal"] is False
    assert errors[0]["status"] == 403 and errors[0]["error_type"] == "HandshakeError"
    assert errors[0]["transport"] in ("websocket", "http") and errors[0]["auth_kind"] == "none"
    assert len(fallbacks) == 1
    assert fallbacks[0]["from_transport"] == "websocket" and fallbacks[0]["to_transport"] == "http"
    assert len(srv.http) == 2 and len(calls) == 2
    assert all(row["transport"] == "http" for row in calls)
    saved = json.loads((agent.h / ".state" / "meta.json").read_text(encoding="utf-8"))
    assert saved["ws_fallbacks"] == 1 and saved["model_calls"] == 2


def test_retry_wait_and_model_error_events_one_per_failed_attempt(tmp_path):
    created_only = [{"type": "response.created", "response": {"id": "cut", "status": "in_progress", "output": []}}]
    srv = FakeResponses([
        ("error", 503, {"error": {"code": "server_error", "message": PRIVATE_SERVER_TEXT}}),
        ("sse", created_only),
        ("error", 429, {"error": {"code": "rate_limit_exceeded", "message": PRIVATE_SERVER_TEXT}}),
        [say("recovered after retries")],
    ])
    try:
        agent = _new_agent(tmp_path, srv, request_max_retries=4, stream_max_retries=5)
        waits = []
        agent._sleep = waits.append
        assert agent.submit("retry please") == ("replied", "recovered after retries")
    finally:
        srv.close()

    raw_journal = (agent.h / "log" / "journal.jsonl").read_text(encoding="utf-8")
    errors = _rows(agent.h, "model_error")
    retry_waits = _rows(agent.h, "model_retry_wait")
    assert len(srv.requests) == 4
    assert len(errors) == 3 and all(row["terminal"] is False for row in errors)
    assert len(retry_waits) == 3 and len(waits) == 3
    assert PRIVATE_SERVER_TEXT not in raw_journal
    assert retry_waits[0]["layer"] == "request" and retry_waits[0]["status"] == 503
    assert retry_waits[0]["code"] == "server_error" and retry_waits[0]["attempt"] == 1
    assert errors[0]["status"] == 503 and errors[0]["code"] == "server_error"
    assert errors[1]["status"] in (0, 200) and errors[1]["status"] != 503
    assert retry_waits[2]["status"] == 429 and retry_waits[2]["code"] == "rate_limit_exceeded"
    for row in retry_waits:
        assert row["layer"] in ("request", "stream", "connection", "overload")
        assert type(row["attempt"]) is int and row["attempt"] >= 1
        assert row["status"] is None or type(row["status"]) is int
        assert row["code"] is None or isinstance(row["code"], str)
        assert isinstance(row["wait_s"], (int, float)) and round(row["wait_s"], 2) == row["wait_s"]
    for row in errors:
        assert row["transport"] == "http" and row["auth_kind"] == "none"
        assert type(row["input_tokens_last"]) is int and isinstance(row["retried_s"], (int, float))
    saved = json.loads((agent.h / ".state" / "meta.json").read_text(encoding="utf-8"))
    assert saved["retry_waits"] == 3
    assert saved["throttle_waits"] == 2
    expected_throttle = sum(r["wait_s"] for r in retry_waits if r["status"] in (429, 503))
    assert saved["throttle_wait_s"] == pytest.approx(expected_throttle, abs=0.05)
    assert saved["last_error_status"] == 429 and saved["last_error_code"] == "rate_limit_exceeded"


@pytest.mark.parametrize("config", [
    {"request_max_retries": 0, "stream_max_retries": 0},
    {"request_max_retries": 4, "retry_budget_s": 0.05},
], ids=["zero_retries", "tiny_budget"])
def test_exhausted_budget_records_single_terminal_model_error(tmp_path, config):
    srv = FakeResponses([("error", 503, {"error": {"code": "server_error", "message": PRIVATE_SERVER_TEXT}})])
    try:
        agent = _new_agent(tmp_path, srv, **config)
        agent._sleep = lambda seconds: None
        status, _ = agent.submit("cannot retry")
        assert status == "error"
    finally:
        srv.close()

    errors = _rows(agent.h, "model_error")
    assert len(srv.requests) == 1 and len(errors) == 1
    assert not _rows(agent.h, "model_retry_wait")
    row = errors[0]
    assert row["terminal"] is True and row["status"] == 503
    assert row["transport"] == "http" and row["auth_kind"] == "none"
    assert row["retried_s"] == 0 and type(row["input_tokens_last"]) is int
    assert row["error_type"] in ("HTTPStatusError", "ModelError")
    assert isinstance(row["message"], str) and PRIVATE_SERVER_TEXT not in json.dumps(row)
    saved = json.loads((agent.h / ".state" / "meta.json").read_text(encoding="utf-8"))
    assert saved["retry_waits"] == 0 and saved["last_error_status"] == 503


@pytest.mark.parametrize("transport_case,http_status", [("http", 403), ("http", 429), ("stream", None)])
def test_usage_limit_terminal_fields_meta_and_no_retry(tmp_path, transport_case, http_status):
    warm_usage = {"input_tokens": 1234, "input_tokens_details": {"cached_tokens": 50},
                  "output_tokens": 12, "output_tokens_details": {"reasoning_tokens": 2}}
    body = {"error": {"code": USAGE_LIMIT_CODE, "type": "subscription_limit",
                      "message": PRIVATE_SERVER_TEXT}}
    if transport_case == "http":
        failing = ("error", http_status, body)
    else:
        failing = ("sse", [{"type": "response.created",
                            "response": {"id": "u", "status": "in_progress", "output": []}},
                           {"type": "response.failed",
                            "response": {"id": "u", "status": "failed", "error": body["error"]}}])
    srv = FakeResponses([[say("warmup reply")], failing], usage=warm_usage)
    try:
        agent = _new_agent(tmp_path, srv, auth="none")
        assert agent.submit("warmup")[0] == "replied"
        requests_before = len(srv.requests)
        status, _ = agent.submit("hit the plan limit")
        assert status == "stopped_usage_limit"
        assert len(srv.requests) == requests_before + 1
    finally:
        srv.close()

    errors = _rows(agent.h, "model_error")
    assert len(errors) == 1 and not _rows(agent.h, "model_retry_wait")
    row = errors[0]
    assert row["terminal"] is True and row["code"] == USAGE_LIMIT_CODE
    assert row["transport"] == "http" and row["auth_kind"] == "none"
    assert row["input_tokens_last"] == 1234 and isinstance(row["retried_s"], (int, float))
    assert row["status"] == (http_status if transport_case == "http" else 429)
    assert row["error_type"] == ("HTTPStatusError" if transport_case == "http" else "StreamFailure")
    for key in ("status", "code", "error_type", "transport", "auth_kind", "input_tokens_last", "retried_s", "message"):
        assert key in row
    assert PRIVATE_SERVER_TEXT not in json.dumps(row)
    assert PRIVATE_SERVER_TEXT not in (agent.h / "log" / "journal.jsonl").read_text(encoding="utf-8")
    saved = json.loads((agent.h / ".state" / "meta.json").read_text(encoding="utf-8"))
    assert saved["status"] == "stopped_usage_limit"
    assert saved["last_error_code"] == USAGE_LIMIT_CODE and saved["last_error_status"] == row["status"]
    assert saved["retry_waits"] == 0


def test_chatgpt_401_refresh_intercepts_once_without_retry_wait(tmp_path, monkeypatch):
    srv = FakeResponses([
        ("error", 401, {"error": {"code": "authentication_error", "message": PRIVATE_SERVER_TEXT}}),
        [say("after token refresh")],
    ])
    try:
        agent = _new_agent(tmp_path, srv, auth="chatgpt")
        monkeypatch.setattr("freehand.runtime.providers.official_responses",
                            lambda cfg: str(cfg.get("api_base", "")).rstrip("/") == srv.url)
        tokens = []

        def credentials(force_refresh=False):
            token = "dummy-token-2-not-live" if force_refresh else "dummy-token-1-not-live"
            tokens.append((force_refresh, token))
            return token, "chatgpt"

        monkeypatch.setattr(agent, "credentials", credentials)
        assert agent.submit("needs refresh") == ("replied", "after token refresh")
    finally:
        srv.close()

    errors = _rows(agent.h, "model_error")
    calls = _rows(agent.h, "model_call")
    assert len(srv.requests) == 2 and len(tokens) == 2 and tokens[1][0] is True
    assert len(errors) == 1 and errors[0]["terminal"] is False and errors[0]["status"] == 401
    assert errors[0]["auth_kind"] == "chatgpt" and errors[0]["transport"] == "http"
    assert not _rows(agent.h, "model_retry_wait")
    assert len(calls) == 1 and calls[0]["auth_kind"] == "chatgpt"
    assert PRIVATE_SERVER_TEXT not in json.dumps(errors)


def test_chat_stream_options_400_is_intercepted_and_not_retried_as_turn(tmp_path):
    details = [{"type": "reasoning.encrypted", "data": "cipher-block", "index": 0}]

    def first_rejects(body):
        if "stream_options" in body:
            return ("error", 400, {"error": {"message": "stream_options " + PRIVATE_SERVER_TEXT}})
        return {"content": "chat ok", "reasoning_details": details}

    srv = FakeChat([first_rejects, {"content": "chat ok", "reasoning_details": details}])
    try:
        agent = _new_agent(tmp_path, srv, provider="openai-chat", model="some/model")
        assert agent.submit("chat request") == ("replied", "chat ok")
    finally:
        srv.close()

    assert len(srv.requests) == 2
    assert "stream_options" in srv.requests[0] and "stream_options" not in srv.requests[1]
    errors = _rows(agent.h, "model_error")
    calls = _rows(agent.h, "model_call")
    assert len(errors) == 1 and errors[0]["terminal"] is False and errors[0]["status"] == 400
    assert errors[0]["error_type"] == "HTTPStatusError" and errors[0]["transport"] == "http"
    assert not _rows(agent.h, "model_retry_wait")
    assert len(calls) == 1 and calls[0]["reasoning_items_out"] == 1
    assert PRIVATE_SERVER_TEXT not in json.dumps(errors)


def test_chat_reasoning_details_priority_and_real_input_output_pair(tmp_path, monkeypatch):
    details = [{"type": "reasoning.encrypted", "data": f"cipher-{i}", "index": i} for i in range(2)]
    sig_extra = {"extra_content": {"google": {"thought_signature": "sig-123"}}}
    counter = {"n": 0}

    def usage(_body):
        k = counter["n"]
        counter["n"] += 1
        return {"prompt_tokens": 400 + 10 * k, "completion_tokens": 30 + k,
                "prompt_tokens_details": {"cached_tokens": 20 * k}}

    srv = FakeChat([
        {"reasoning": "textual thought", "reasoning_details": details,
         "tool_calls": [("write_file", {"path": "p1.txt", "content": "a"}, sig_extra)]},
        {"reasoning": "second text thought", "content": "chat finished"},
    ], usage=usage)
    try:
        monkeypatch.setenv("FH_CHAT_DIAG_KEY", "dummy-api-key-not-live")
        agent = _new_agent(tmp_path, srv, provider="openai-chat", model="vendor/model",
                           auth="api_key", api_key_env="FH_CHAT_DIAG_KEY", file_tools={"enabled": True})
        assert agent.submit("first chat") == ("replied", "chat finished")
    finally:
        srv.close()

    calls = _rows(agent.h, "model_call")
    assert len(calls) == 2 and len(srv.requests) == 2
    assistant = next(m for m in srv.requests[1]["messages"] if m.get("role") == "assistant")
    assert len(assistant["reasoning_details"]) == 2 and assistant.get("reasoning_content")
    assert assistant["tool_calls"][0].get("extra_content", {}).get("google", {}).get("thought_signature")
    # * Reasoning details take precedence over text and signatures on response and next input.
    assert calls[0]["reasoning_items_out"] == 2 and calls[0]["reasoning_items_in"] == 0
    assert calls[1]["reasoning_items_in"] == 2
    assert calls[1]["reasoning_items_out"] == 1
    assert all(row["transport"] == "http" and row["auth_kind"] == "api_key" for row in calls)
    assert [(r["input_tokens"], r["output_tokens"]) for r in calls] == [(400, 30), (410, 31)]
    saved = json.loads((agent.h / ".state" / "meta.json").read_text(encoding="utf-8"))
    assert saved["input_tokens"] == 810 and saved["output_tokens"] == 61


def test_chat_gemini_signatures_and_text_alias_counts(tmp_path):
    sig = {"extra_content": {"google": {"thought_signature": "thought-sig-only"}}}
    srv = FakeChat([
        {"tool_calls": [("write_file", {"path": "g1.txt", "content": "1", "description": "g1"}, sig),
                        ("write_file", {"path": "g2.txt", "content": "2", "description": "g2"})]},
        {"content": "gemini finished"},
    ])
    try:
        agent = _new_agent(tmp_path, srv, provider="openai-chat", model="gemini-2.5-pro",
                           file_tools={"enabled": True})
        assert agent.submit("gemini signed call") == ("replied", "gemini finished")
    finally:
        srv.close()

    calls = _rows(agent.h, "model_call")
    # * Only tool calls carrying a thought signature contribute Gemini reasoning blocks.
    wire_assistant = next(m for m in srv.requests[1]["messages"] if m.get("role") == "assistant")
    assert not wire_assistant.get("reasoning_details") and not wire_assistant.get("reasoning_content")
    assert len(wire_assistant["tool_calls"]) == 2
    assert calls[0]["reasoning_items_out"] == 1 and calls[1]["reasoning_items_in"] == 1

    # * The literal reasoning alias counts as one block per assistant message.
    srv2 = FakeChat([{"content": "after alias"}])
    try:
        agent2 = _new_agent(tmp_path, srv2, name="alias", provider="openai-chat",
                            model="vendor/custom", send_reasoning=True)
        agent2.items.append({"role": "assistant", "content": "prior", "reasoning": "alias-only thought"})
        agent2.save_transcript()
        assert agent2.submit("continue alias") == ("replied", "after alias")
    finally:
        srv2.close()
    wire_assistants = [m for m in srv2.requests[0]["messages"] if m.get("role") == "assistant"]
    assert any(m.get("reasoning") == "alias-only thought" for m in wire_assistants)
    alias_row = _rows(agent2.h, "model_call")[-1]
    assert alias_row["reasoning_items_in"] == 1 and alias_row["reasoning_items_out"] == 0


def test_chat_request_extra_and_auto_policy_track_actual_sent_messages(tmp_path):
    details = [{"type": "reasoning.encrypted", "data": "abc", "index": 0}]
    srv = FakeChat([
        {"content": "first", "reasoning_details": details,
         "tool_calls": [("write_file", {"path": "p.txt", "content": "x", "description": "write probe"})]},
        {"content": "first turn done"},
        {"content": "override reply"},
        {"content": "policy stripped reply"},
        {"content": "policy kept reply"},
    ])
    try:
        agent = _new_agent(tmp_path, srv, provider="openai-chat", model="vendor/model",
                           file_tools={"enabled": True})
        assert agent.submit("with reasoning") == ("replied", "first turn done")
        rows = _rows(agent.h, "model_call")
        assert rows[0]["reasoning_items_in"] == 0 and rows[1]["reasoning_items_in"] == 1

        agent.cfg["request_extra"] = {"messages": [{"role": "user", "content": "override without assistant blocks"}]}
        assert agent.submit("ignored by override") == ("replied", "override reply")
        rows = _rows(agent.h, "model_call")
        wire_override = srv.requests[2]["messages"]
        assert len(wire_override) == 1 and rows[2]["reasoning_items_in"] == 0

        agent.cfg.pop("request_extra")
        agent.cfg["send_reasoning"] = False
        assert agent.submit("policy strips reasoning") == ("replied", "policy stripped reply")
        assert _rows(agent.h, "model_call")[-1]["reasoning_items_in"] == 0
        sent_assistants = [m for m in srv.requests[3]["messages"] if m.get("role") == "assistant"]
        assert sent_assistants and all("reasoning_details" not in m for m in sent_assistants)

        agent.cfg["send_reasoning"] = True
        assert agent.submit("policy keeps reasoning") == ("replied", "policy kept reply")
        assert _rows(agent.h, "model_call")[-1]["reasoning_items_in"] == 1
        kept_assistants = [m for m in srv.requests[4]["messages"]
                           if m.get("role") == "assistant" and m.get("reasoning_details")]
        assert len(kept_assistants) == 1 and len(kept_assistants[0]["reasoning_details"]) == 1
    finally:
        srv.close()


def test_reasoning_rejection_strip_recovers_with_one_intercepted_error(tmp_path):
    srv = FakeResponses([
        [call("write_file", 1, path="strip.txt", content="data", description="strip probe")],
        ("error", 400, {"error": {"code": "invalid_request_error",
                                  "message": "encrypted reasoning " + PRIVATE_SERVER_TEXT}}),
        [say("succeeded after strip")],
    ])
    try:
        agent = _new_agent(tmp_path, srv, file_tools={"enabled": True}, keep_reasoning_items=True)
        assert agent.submit("strip test") == ("replied", "succeeded after strip")
    finally:
        srv.close()

    errors = _rows(agent.h, "model_error")
    calls = _rows(agent.h, "model_call")
    assert len(srv.requests) == 3 and len(errors) == 1
    assert errors[0]["terminal"] is False and errors[0]["status"] == 400
    assert not _rows(agent.h, "model_retry_wait")
    assert len(calls) == 2 and calls[0]["reasoning_items_in"] == 0
    assert calls[1]["reasoning_items_in"] == 0
    assert PRIVATE_SERVER_TEXT not in json.dumps(errors)


def _asymmetric_history(agent: Agent) -> None:
    # * Large early turns summarize away while a small recent tail remains.
    assert agent.submit("early1 " + "payload " * 2000)[0] == "replied"
    assert agent.submit("early2 " + "payload " * 2000)[0] == "replied"
    assert agent.submit("short task")[0] == "replied"


def test_overflow_compaction_success_summary_purpose_and_nonterminal_overflow(tmp_path):
    main_steps = [
        [say("a")], [say("b")], [say("c")],
        ("error", 413, {"error": {"code": "context_length_exceeded", "message": "context window exceeds"}}),
        [say("main answer after compaction")],
    ]

    def respond(body):
        # * Only main turns with tool specs follow the 413 sequence; summary calls never consume 413 entries.
        if not body.get("tools"):
            return [say("s")]
        return main_steps.pop(0) if main_steps else [say("unexpected extra main call")]

    srv = FakeResponses([respond] * 64)
    try:
        agent = _new_agent(tmp_path, srv, context_window=32000,
                           compaction={"enabled": False, "keep_recent_tokens": 20, "reserve_tokens": 5})
        _asymmetric_history(agent)
        status, reply = agent.submit("overflowing request")
        assert status == "replied" and reply == "main answer after compaction"
    finally:
        srv.close()

    events = _rows(agent.h)
    errors = [r for r in events if r["kind"] == "model_error"]
    calls = [r for r in events if r["kind"] == "model_call"]
    compactions = [r for r in events if r["kind"] == "compaction"]
    assert len(errors) == 1 and errors[0]["terminal"] is False and errors[0]["status"] == 413
    assert len(compactions) == 1
    summary_calls = [r for r in calls if r.get("purpose") == "compaction"]
    main_calls = [r for r in calls if r.get("purpose") != "compaction"]
    assert summary_calls and len(summary_calls) < len(calls)
    assert events.index(compactions[0]) < events.index(errors[0])
    assert events.index(errors[0]) < events.index(main_calls[-1])


def test_overflow_summary_failure_marks_summary_recovered_and_overflow_terminal(tmp_path):
    srv = FakeResponses([
        [say("a")], [say("b")], [say("c")],
        ("error", 413, {"error": {"code": "context_length_exceeded", "message": "context window exceeds"}}),
        ("error", 500, {"error": {"code": "server_error", "message": PRIVATE_SERVER_TEXT}}),
    ])
    try:
        agent = _new_agent(tmp_path, srv, context_window=32000, request_max_retries=0,
                           compaction={"enabled": False, "keep_recent_tokens": 20, "reserve_tokens": 5})
        _asymmetric_history(agent)
        status, _ = agent.submit("overflow with failing summary")
        assert status == "context_full"
    finally:
        srv.close()

    events = _rows(agent.h)
    errors = [r for r in events if r["kind"] == "model_error"]
    assert len(errors) == 2
    summary_error, overflow_error = errors
    assert summary_error["terminal"] is False and summary_error["status"] == 500
    assert overflow_error["terminal"] is True and overflow_error["status"] == 413
    assert overflow_error["code"] == "context_length_exceeded"
    assert events.index(summary_error) < events.index(overflow_error)
    assert not [r for r in events if r["kind"] == "compaction"]
    assert any(r["kind"] == "compaction_failed" for r in events)
    assert PRIVATE_SERVER_TEXT not in json.dumps(errors)
    assert not any(r.get("purpose") == "compaction" for r in events if r["kind"] == "model_call")


def test_three_empty_replies_two_recovered_then_one_terminal(tmp_path):
    srv = FakeResponses([[], [], []])
    try:
        agent = _new_agent(tmp_path, srv)
        agent._sleep = lambda seconds: None
        status, _ = agent.submit("give an answer")
        assert status == "error"
    finally:
        srv.close()

    errors = _rows(agent.h, "model_error")
    waits = _rows(agent.h, "model_retry_wait")
    assert len(errors) == 3 and [r["terminal"] for r in errors] == [False, False, True]
    assert all(r["error_type"] == "EmptyReply" and r["status"] == 200 for r in errors)
    assert len(waits) == 2 and [w["layer"] for w in waits] == ["empty", "empty"]
    assert [w["attempt"] for w in waits] == [1, 2]
    assert all(round(w["wait_s"], 2) == w["wait_s"] for w in waits)
    assert len(_rows(agent.h, "model_call")) == 3
    saved = json.loads((agent.h / ".state" / "meta.json").read_text(encoding="utf-8"))
    assert saved["retry_waits"] == 2


def test_file_tool_metrics_and_all_error_kinds_via_dispatch(tmp_path, monkeypatch):
    work = tmp_path / "s" / "work"
    work.mkdir(parents=True)
    (work / "edit.txt").write_text("alpha beta", encoding="utf-8")
    (work / "amb.txt").write_text("dup dup", encoding="utf-8")
    (work / "adir").mkdir()
    (work / "bin.dat").write_bytes(b"ab\x00cd")
    (work / "badutf.dat").write_bytes(b"\xff\xfe\x80abc")
    (work / "interrupt.txt").write_text("stop", encoding="utf-8")
    (work / "io.txt").write_text("disk", encoding="utf-8")

    real_read_bytes = Path.read_bytes

    def failing_read_bytes(self):
        if self.name == "interrupt.txt":
            raise InterruptedError("interrupted at filesystem boundary")
        if self.name == "io.txt":
            raise OSError("simulated io failure")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", failing_read_bytes)

    batch = [
        _tool_item("write_file", "w_ok", {"path": "written.txt", "content": "héllo\nworld",
                                          "description": "write unicode probe"}),
        _tool_item("edit_file", "e_ok", {"path": "edit.txt", "description": "edit probe",
                                        "edits": [{"old_text": "alpha", "new_text": "A"},
                                                  {"old_text": "beta", "new_text": "BB"}]}),
        _tool_item("edit_file", "e_nomatch", {"path": "edit.txt", "description": "edit probe",
                                             "edits": [{"old_text": "absent", "new_text": "x"}]}),
        _tool_item("edit_file", "e_ambig", {"path": "amb.txt", "description": "edit probe",
                                           "edits": [{"old_text": "dup", "new_text": "y"}]}),
        _tool_item("edit_file", "e_missing", {"path": "absent.txt", "description": "edit probe",
                                             "edits": [{"old_text": "a", "new_text": "b"}]}),
        _tool_item("edit_file", "e_dir", {"path": "adir", "description": "edit probe",
                                         "edits": [{"old_text": "a", "new_text": "b"}]}),
        _tool_item("edit_file", "e_nul", {"path": "bin.dat", "description": "edit probe",
                                         "edits": [{"old_text": "a", "new_text": "b"}]}),
        _tool_item("edit_file", "e_utf8", {"path": "badutf.dat", "description": "edit probe",
                                          "edits": [{"old_text": "a", "new_text": "b"}]}),
        _tool_item("write_file", "w_badargs", {"path": "partial.txt", "description": "missing content"}),
        _tool_item("edit_file", "e_badjson", '{"edits":'),
        _tool_item("edit_file", "e_intr", {"path": "interrupt.txt", "description": "edit probe",
                                          "edits": [{"old_text": "s", "new_text": "S"}]}),
        _tool_item("edit_file", "e_io", {"path": "io.txt", "description": "edit probe",
                                        "edits": [{"old_text": "d", "new_text": "D"}]}),
    ]
    srv = FakeResponses([batch, [say("file batch done")]])
    try:
        agent = _new_agent(tmp_path, srv, workdir=str(work), file_tools={"enabled": True})
        assert agent.submit("run file batch") == ("replied", "file batch done")
    finally:
        srv.close()

    results = {r["call_id"]: r for r in _rows(agent.h) if r["kind"] in ("tool_result", "tool_error")}
    expected_errors = {
        "e_nomatch": "no_match", "e_ambig": "ambiguous_match", "e_missing": "not_found",
        "e_dir": "not_regular_file", "e_nul": "binary_nul", "e_utf8": "invalid_utf8",
        "w_badargs": "invalid_args", "e_badjson": "invalid_json", "e_intr": "interrupted", "e_io": "io_error",
    }
    assert len(results) == len(batch)
    for call_id in ("w_ok", "e_ok"):
        row = results[call_id]
        assert row["kind"] == "tool_result" and "error_kind" not in row
        assert isinstance(row.get("diff"), str) and "diff" in row
    for call_id, kind in expected_errors.items():
        row = results[call_id]
        assert row["kind"] == "tool_error" and row["error_kind"] == kind
        assert "content" not in row and "edits" not in row
    assert results["w_ok"]["content_chars"] == len("héllo\nworld")
    assert results["w_badargs"]["content_chars"] == 0
    assert results["e_ok"]["edit_count"] == 2
    assert results["e_ok"]["edits_chars"] == len("alpha") + len("A") + len("beta") + len("BB")
    assert results["e_nomatch"]["edit_count"] == 1 and results["e_nomatch"]["edits_chars"] == len("absent") + 1
    assert results["e_badjson"]["edit_count"] == 0 and results["e_badjson"]["edits_chars"] == 0
    for row in results.values():
        duration = row.get("duration_s")
        assert isinstance(duration, (int, float)) and duration >= 0 and round(duration, 3) == duration

    # * Model-facing tool outputs stay unchanged strings without telemetry fields.
    outputs = [it["output"] for it in json.loads((agent.h / "transcript.json").read_text())["items"]
               if it.get("type") == "function_call_output"]
    assert len(outputs) == len(batch)
    assert all(isinstance(text, str) and "content_chars" not in text and "duration_s" not in text
               for text in outputs)

    # * Disabled file tools classify as disabled and still report payload size.
    srv2 = FakeResponses([[_tool_item("write_file", "w_disabled",
                                     {"path": "off.txt", "content": "abcde", "description": "disabled probe"})],
                          [say("disabled handled")]])
    try:
        disabled = _new_agent(tmp_path, srv2, name="disabled-files", file_tools={"enabled": False})
        assert disabled.submit("try disabled write") == ("replied", "disabled handled")
    finally:
        srv2.close()
    off_rows = [r for r in _rows(disabled.h, "tool_error") if r["call_id"] == "w_disabled"]
    assert len(off_rows) == 1 and off_rows[0]["error_kind"] == "disabled"
    assert off_rows[0]["content_chars"] == 5 and round(off_rows[0]["duration_s"], 3) == off_rows[0]["duration_s"]


def test_non_file_dispatch_kinds_and_structured_subagent_result(tmp_path):
    work = tmp_path / "s" / "work"
    work.mkdir(parents=True)
    batch = [
        _tool_item("no_such_tool_diag", "u_unknown", {}),
        _tool_item("bash", "b_json", "{not-json"),
        _tool_item("bash", "b_args", {"description": "missing command"}),
        _tool_item("bash", "b_hook", {"command": "echo never-run"}),
        _tool_item("subagent", "s_disabled", {"description": "child", "prompt": "do something"}),
    ]
    srv = FakeResponses([batch, [say("non-file batch done")]])
    try:
        agent = _new_agent(tmp_path, srv, workdir=str(work), bash_jobs={"enabled": True})
        agent.pre_bash_hook = lambda cmd: "policy blocks this command"
        assert agent.submit("run non-file tools") == ("replied", "non-file batch done")
    finally:
        srv.close()

    by_call = {}
    for row in _rows(agent.h):
        if row.get("call_id") and row["kind"] in ("tool_result", "tool_error"):
            by_call.setdefault(row["call_id"], []).append(row)

    assert len(by_call["u_unknown"]) == 1
    assert by_call["u_unknown"][0]["kind"] == "tool_error"
    assert by_call["u_unknown"][0]["error_kind"] == "unknown_tool"
    assert by_call["b_json"][0]["error_kind"] == "invalid_json"
    assert by_call["b_args"][0]["error_kind"] == "invalid_args"
    assert by_call["b_hook"][0]["kind"] == "tool_error" and by_call["b_hook"][0]["error_kind"] == "disabled"

    subagent_events = by_call["s_disabled"]
    assert len(subagent_events) == 1 and subagent_events[0]["kind"] == "tool_result"
    assert isinstance(subagent_events[0]["result"], dict)
    assert subagent_events[0]["result"]["status"] == "error"
    assert "error_kind" not in subagent_events[0]


def test_foreground_shell_timeout_remains_killed_tool_result(tmp_path):
    from test_bash_jobs import host_shell, py_cmd, tool_for

    shell = host_shell()
    tool = tool_for(shell)
    work = tmp_path / "s" / "work"
    work.mkdir(parents=True)
    # * Block in a kernel accept with no sleep or polling; only the outer shell timeout ends the worker.
    (work / "hang_worker.py").write_text(
        "import socket\n"
        "with socket.socket() as srv:\n"
        "    srv.bind(('127.0.0.1', 0))\n"
        "    srv.listen(1)\n"
        "    srv.accept()\n", encoding="utf-8")
    srv = FakeResponses([
        [call(tool, 1, command=py_cmd(shell, "hang_worker.py"), timeout_s=1, description="timeout worker")],
        [say("after killed shell")],
    ])
    try:
        agent = _new_agent(tmp_path, srv, workdir=str(work), command_shell=shell,
                           bash_jobs={"enabled": False}, bash_timeout_s=5)
        assert agent.submit("run and time out") == ("replied", "after killed shell")
    finally:
        srv.close()

    results = [r for r in _rows(agent.h, "tool_result") if r.get("call_id") == f"call_{tool}_1"]
    errors = [r for r in _rows(agent.h, "tool_error") if r.get("call_id") == f"call_{tool}_1"]
    assert len(results) == 1 and not errors
    assert results[0]["killed"] is True and results[0]["exit_code"] != 0


def test_bash_jobs_error_events_once_and_read_side_projection(tmp_path):
    from test_bash_jobs import host_shell, py_cmd, tool_for

    shell = host_shell()
    tool = tool_for(shell)
    work = tmp_path / "s" / "work"
    work.mkdir(parents=True)
    gate_listener = socket.create_server(("127.0.0.1", 0), backlog=4)
    gate_listener.settimeout(20)
    port = gate_listener.getsockname()[1]
    # * Worker blocks on a loopback read until the test closes its accepted end after all queries complete.
    (work / "gate_worker.py").write_text(
        "import socket, sys\n"
        "with socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=30) as sock:\n"
        "    sock.recv(1)\n", encoding="utf-8")

    unknown_id = "bjob_" + "0" * 32
    srv = FakeResponses([
        [call(tool, 1, command=py_cmd(shell, "gate_worker.py", str(port)), background=True,
              description="held background job")],
        ])

    def queries(_body):
        # * Resolve the live job_id from the model-visible receipt without mocking job internals.
        job_id = _last_tool_json(srv, tool)["job_id"]
        return [
            _tool_item("bash_jobs", "bj_timeout", {"action": "wait", "job_ids": [job_id], "timeout_s": 0}),
            _tool_item("bash_jobs", "bj_unknown", {"action": "status", "job_ids": [unknown_id]}),
        ]

    srv.script.extend([queries, [say("all bash jobs done")]])
    agent = _new_agent(tmp_path, srv, workdir=str(work), command_shell=shell,
                       bash_jobs={"enabled": True, "auto_background": False})
    try:
        assert agent.submit("launch and query held job") == ("replied", "all bash jobs done")
        conn, _addr = gate_listener.accept()
        conn.close()
    finally:
        gate_listener.close()
        agent.cancel()
        srv.close()

    rows = {}
    for call_id in ("bj_timeout", "bj_unknown"):
        matches = [r for r in _rows(agent.h)
                   if r.get("call_id") == call_id and r["kind"] in ("tool_result", "tool_error")]
        assert len(matches) == 1
        row = matches[0]
        rows[call_id] = row
        assert row["tool"] == "bash_jobs" and isinstance(row["result"], dict)
        assert "error" not in row
        model_item = next(it for it in json.loads((agent.h / "transcript.json").read_text())["items"]
                          if it.get("type") == "function_call_output" and it.get("call_id") == call_id)
        assert json.loads(model_item["output"]) == row["result"]

    timeout_row, unknown_row = rows["bj_timeout"], rows["bj_unknown"]
    assert timeout_row["kind"] == "tool_result" and "error_kind" not in timeout_row
    assert timeout_row["result"]["status"] == "timed_out"
    assert unknown_row["kind"] == "tool_error" and unknown_row["error_kind"] == "runtime_error"
    assert unknown_row["result"]["status"] == "error"

    # * Readers project structured bash_jobs failures as paired tool results, not tool errors.
    for row in rows.values():
        found, _ = session_history.run(agent.h, {"msg_id": row["msg_id"]})
        assert found["messages"] and all(m["kind"] == "tool_result" for m in found["messages"])

    pairs = list(export.paired_journal(agent.h))
    timeline = list(export.timeline(agent.h))
    for call_id, row in rows.items():
        pair = next((p for p in pairs if p[0].get("call_id") == call_id and p[0].get("kind") == "tool_call"), None)
        assert pair is not None and pair[1] is not None
        assert pair[1]["kind"] == "tool_result" and pair[1]["result"] == row["result"]
        entry = next(e for e in timeline if e.get("kind") == "bash_jobs" and e.get("call_id") == call_id)
        assert entry["result"] is not None
        paired_payload = (entry["result"].get("result") if isinstance(entry["result"].get("result"), dict)
                          else entry["result"])
        assert paired_payload == row["result"]
    # * Read-side projection must not alter journal accounting.
    assert _rows(agent.h, "tool_error") == [unknown_row] and timeout_row in _rows(agent.h, "tool_result")


def _last_tool_json(srv, tool_name: str) -> dict:
    for body in reversed(srv.requests):
        for item in reversed(body.get("input") or []):
            if item.get("type") == "function_call_output":
                try:
                    data = json.loads(item["output"])
                except (ValueError, TypeError):
                    continue
                if isinstance(data, dict) and "job_id" in data:
                    return data
    raise AssertionError(f"no {tool_name} receipt on wire")


def test_bash_jobs_disabled_and_failed_inner_command_status_query(tmp_path):
    from test_bash_jobs import host_shell

    shell = host_shell()
    tool = "powershell" if shell == "powershell" else shell
    work = tmp_path / "s" / "work"
    work.mkdir(parents=True)
    srv_off = FakeResponses([
        [_tool_item("bash_jobs", "bj_off", {"action": "status"})],
        [say("disabled query done")],
    ])
    try:
        off = _new_agent(tmp_path, srv_off, name="bj-disabled", workdir=str(work),
                         command_shell=shell, bash_jobs={"enabled": False})
        assert off.submit("query disabled bash_jobs") == ("replied", "disabled query done")
    finally:
        srv_off.close()
    off_rows = [r for r in _rows(off.h) if r.get("call_id") == "bj_off" and r["kind"] != "tool_call"]
    assert len(off_rows) == 1 and off_rows[0]["kind"] == "tool_error"
    assert off_rows[0]["error_kind"] == "disabled" and off_rows[0]["result"]["status"] == "error"

    # * A failed background command still yields a successful status/wait query.
    srv = FakeResponses([
        [call(tool, 1, command="exit 7", background=True,
              description="failing inner command")],
        lambda _body: [_tool_item("bash_jobs", "bj_wait", {
            "action": "wait", "job_ids": [_last_tool_json(srv, tool)["job_id"]], "timeout_s": 5})],
        [say("query complete")],
    ])
    try:
        agent = _new_agent(tmp_path, srv, name="bj-inner-fail", workdir=str(work), command_shell=shell,
                           bash_jobs={"enabled": True, "auto_background": False})
        assert agent.submit("start and wait for failing job") == ("replied", "query complete")
    finally:
        agent.cancel()
        srv.close()
    bj_events = [r for r in _rows(agent.h)
                 if r.get("call_id") == "bj_wait" and r["kind"] in ("tool_result", "tool_error")]
    assert len(bj_events) == 1 and bj_events[0]["kind"] == "tool_result"
    assert bj_events[0]["result"]["status"] == "ok"
    assert any(e.get("exit_code") == 7 for e in bj_events[0]["result"].get("completed", []))


@pytest.mark.parametrize("kind", ["model_error", "model_retry_wait"])
@pytest.mark.parametrize("mode", ["truncated", "foreign"])
def test_partial_diagnostic_append_containment_on_real_submit(tmp_path, kind, mode):
    srv = FakeResponses([
        ("error", 503, {"error": {"code": "server_error", "message": "first overload"}}),
        [say("recovered turn")],
        [say("later clean append")],
    ])
    try:
        agent = _new_agent(tmp_path, srv, request_max_retries=1, stream_max_retries=1)
        agent._sleep = lambda seconds: None
        journal = agent.h / "log" / "journal.jsonl"
        before = journal.read_bytes() if journal.exists() else b""
        with _partial_journal_write(journal, kind, mode) as failed:
            assert agent.submit("trigger partial diagnostic write") == ("replied", "recovered turn")
        assert len(failed) == 1
        after_first = journal.read_bytes()
        assert after_first.startswith(before) and after_first.endswith(b"\n")
        assert agent.submit("append after recovery") == ("replied", "later clean append")
    finally:
        srv.close()

    raw = journal.read_bytes()
    assert raw.endswith(b"\n")
    lines = raw.splitlines()
    parsed = [json.loads(line) for line in lines]
    assert all(isinstance(row, dict) for row in parsed)
    foreign_rows = [row for row in parsed if row.get("foreign") is True]
    if mode == "foreign":
        # * Foreign/tampered bytes are preserved behind a newline rather than truncated.
        assert len(foreign_rows) == 1
        assert foreign_rows[0]["kind"] == kind
    else:
        # * Own truncated prefixes are rolled back so partial JSON cannot corrupt later rows.
        assert not foreign_rows
    # * Two subsequent model calls prove journal appends and retries survived the failed write.
    assert sum(1 for row in parsed if row.get("kind") == "model_call") == 2
    expected_waits = 0 if kind == "model_retry_wait" and mode == "truncated" else 1
    assert sum(1 for row in parsed if row.get("kind") == "model_retry_wait") == expected_waits


class _MultiModeWS:
    """Offline Responses WebSocket/HTTP fake with multi-steer chains and scripted response.failed frames."""

    def __init__(self, ws_script, *, http_script=None):
        self.ws_script = list(ws_script)
        self.http_script = list(http_script or [])
        self.creates: list[dict] = []
        self.steers: list[dict] = []
        self.http: list[dict] = []
        self.held: queue.Queue = queue.Queue()
        srv = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                srv.http.append(body)
                output = srv.http_script.pop(0) if srv.http_script else [say("http fallback ok")]
                resp = {"id": f"http{len(srv.http)}", "status": "completed", "model": "fake",
                        "output": output, "usage": {"input_tokens": 50, "output_tokens": 5}}
                payload = "".join(f"data: {json.dumps(e)}\n\n" for e in stream_events(resp)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                accept = base64.b64encode(
                    hashlib.sha1((self.headers["Sec-WebSocket-Key"] + GUID).encode()).digest()).decode()
                self.send_response(101)
                self.send_header("Upgrade", "websocket")
                self.send_header("Connection", "Upgrade")
                self.send_header("Sec-WebSocket-Accept", accept)
                self.end_headers()
                self.wfile.flush()
                inbox: queue.Queue = queue.Queue()

                def reader():
                    # * EOF/short reads or socket resets close the peer; unexpected errors still unblock inbox.
                    try:
                        while True:
                            op, data = _read_frame(self.rfile)
                            if op == 8:
                                break
                            if op == 1:
                                inbox.put(json.loads(data))
                    except (OSError, ValueError, struct.error):
                        pass
                    finally:
                        inbox.put(None)

                threading.Thread(target=reader, daemon=True).start()

                def send(ev):
                    self.wfile.write(_frame(ev))
                    self.wfile.flush()

                seq = 0

                def seg_events(items):
                    nonlocal seq
                    seq += 1
                    resp = {"id": f"ws{seq}", "status": "completed", "model": "fake", "output": items,
                            "usage": {"input_tokens": 120, "output_tokens": 5}}
                    return list(stream_events(resp))

                while True:
                    msg = inbox.get()
                    if msg is None or msg.get("type") != "response.create":
                        return
                    srv.creates.append(msg)
                    entry = srv.ws_script.pop(0) if srv.ws_script else [say("ws script exhausted")]
                    if isinstance(entry, dict) and "fail" in entry:
                        code, message = entry["fail"]
                        rid = f"fail{len(srv.creates)}"
                        send({"type": "response.created",
                              "response": {"id": rid, "status": "in_progress", "output": []}})
                        send({"type": "response.failed",
                              "response": {"id": rid, "status": "failed",
                                           "error": {"code": code, "message": message}}})
                        continue
                    if isinstance(entry, dict) and "chain" in entry:
                        segments = entry["chain"]
                        ok = True
                        for index, items in enumerate(segments):
                            evs = seg_events(items)
                            if index == len(segments) - 1:
                                for ev in evs:
                                    send(ev)
                                break
                            for ev in evs[:-1]:
                                send(ev)
                            srv.held.put((index, evs[0]["response"]["id"]))
                            steer = inbox.get(timeout=10)
                            if not isinstance(steer, dict) or steer.get("type") != "response.steer":
                                ok = False
                                break
                            srv.steers.append(steer)
                            send({"type": "response.steer.accepted",
                                  "steer": {"id": f"st{index}",
                                            "previous_response_id": steer.get("previous_response_id")}})
                            send(evs[-1])
                        if not ok:
                            return
                    else:
                        for ev in seg_events(entry):
                            send(ev)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _ws_agent(tmp_path, srv, name="ws", **config) -> Agent:
    config.setdefault("mid_turn_steering", True)
    h = make_session(tmp_path / name, srv.url, **config)
    agent = Agent(h)
    agent.log_to_stderr = False
    agent.start()
    agent.steerable = True
    return agent


def test_ws_three_segment_steer_chain_and_next_full_request_isolated(tmp_path):
    rs = lambda rid: {"type": "reasoning", "id": rid, "summary": [], "encrypted_content": "enc-" + rid}
    srv = _MultiModeWS([
        [rs("warm-r"), say("warm reply")],
        {"chain": [[rs("c1-r")], [rs("c2-r1"), rs("c2-r2")], [rs("c3-r1"), rs("c3-r2"), rs("c3-r3"),
                                                         say("chain finished")]]},
        [rs("post-r"), say("post chain reply")],
    ])
    try:
        agent = _ws_agent(tmp_path, srv)
        assert agent.submit("warmup") == ("replied", "warm reply")

        created: queue.Queue[str] = queue.Queue()

        def observe_segment(kind, data):
            if kind == "response.created":
                created.put(data["response"]["id"])

        agent.stream_listener = observe_segment

        def two_steers():
            for expected, text in enumerate(("steer one", "steer two")):
                index, response_id = srv.held.get(timeout=10)
                assert index == expected
                # * A server flush alone does not mean the client has confirmed the previous steer.
                observed_id = created.get(timeout=10)
                assert observed_id == response_id
                agent.queue_message(text)

        with ThreadPoolExecutor(max_workers=1) as pool:
            steering = pool.submit(two_steers)
            status, reply = agent.submit("chain turn")
            steering.result(timeout=15)
        assert status == "replied" and reply.endswith("chain finished")
        assert agent.submit("after chain") == ("replied", "post chain reply")
    finally:
        srv.close()

    rows = _rows(agent.h, "model_call")
    assert len(rows) == 5 and len(srv.creates) == 3 and len(srv.steers) == 2
    warm, seg1, seg2, seg3, post = rows
    assert "ws_continuation" not in warm and "ws_continuation" not in seg1
    assert seg1["reasoning_items_out"] == 1
    assert seg1["reasoning_items_in"] == _wire_reasoning_count(srv.creates[1]["input"]) > 0
    assert seg2.get("ws_continuation") is True and seg3.get("ws_continuation") is True
    assert (seg2["reasoning_items_in"], seg2["reasoning_items_out"]) == (0, 2)
    assert (seg3["reasoning_items_in"], seg3["reasoning_items_out"]) == (0, 3)
    # * A later full request never inherits continuation flags or segment-only counts.
    assert "ws_continuation" not in post
    assert post["reasoning_items_in"] == _wire_reasoning_count(srv.creates[2]["input"]) > 0
    assert post["reasoning_items_out"] == 1
    saved = json.loads((agent.h / ".state" / "meta.json").read_text(encoding="utf-8"))
    assert saved["model_calls"] == 5 and saved["ws_fallbacks"] == 0


def test_ws_retries_then_http_fallback_counts_each_attempt_once(tmp_path, monkeypatch):
    srv = _MultiModeWS(
        [{"fail": ("rate_limit_error", PRIVATE_SERVER_TEXT)} for _ in range(3)],
        http_script=[[say("http recovered after ws retries")]],
    )
    try:
        agent = _ws_agent(tmp_path, srv, stream_max_retries=2, request_max_retries=0)
        sleeps = []
        agent._sleep = sleeps.append
        monkeypatch.setattr("freehand.runtime.agent.random.uniform", lambda a, b: 1.0)
        assert agent.submit("retry ws then fallback") == ("replied", "http recovered after ws retries")
    finally:
        srv.close()

    events = _rows(agent.h)
    errors = [r for r in events if r["kind"] == "model_error"]
    waits = [r for r in events if r["kind"] == "model_retry_wait"]
    fallbacks = [r for r in events if r["kind"] == "transport_fallback"]
    calls = [r for r in events if r["kind"] == "model_call"]
    assert len(srv.creates) == 3 and len(srv.http) == 1
    assert len(errors) == 3 and all(r["terminal"] is False for r in errors)
    assert all(r["code"] == "rate_limit_error" and r["status"] == 200 for r in errors)
    assert len(waits) == 2 and [w["attempt"] for w in waits] == [1, 2]
    assert all(w["layer"] == "stream" for w in waits) and len(sleeps) == 2
    assert len(fallbacks) == 1 and fallbacks[0]["from_transport"] == "websocket"
    assert fallbacks[0]["to_transport"] == "http"
    # * Failed attempts precede the transport fallback and the successful HTTP call.
    positions = [events.index(r) for r in (*errors, *fallbacks, *calls)]
    assert positions == sorted(positions)
    assert len(calls) == 1 and calls[0]["transport"] == "http"
    # * retried_s on the final attempt accumulates earlier backoff waits.
    assert errors[2]["retried_s"] > 0
    assert errors[2]["retried_s"] == pytest.approx(sum(w["wait_s"] for w in waits), abs=0.05)
    saved = json.loads((agent.h / ".state" / "meta.json").read_text(encoding="utf-8"))
    assert saved["ws_fallbacks"] == 1 and saved["retry_waits"] == 2
    assert PRIVATE_SERVER_TEXT not in (agent.h / "log" / "journal.jsonl").read_text(encoding="utf-8")


def test_chat_auto_policy_drop_and_gemini_empty_details_signature_continuity(tmp_path):
    # * Non-interleaved Chat hosts strip reasoning_content on the next tool-step under auto policy.
    srv = FakeChat([
        {"reasoning": "policy thought", "content": "",
         "tool_calls": [("write_file", {"path": "auto.txt", "content": "x", "description": "auto probe"})]},
        {"content": "policy finished"},
    ])
    try:
        agent = _new_agent(tmp_path, srv, provider="openai-chat", model="generic-local-model",
                           file_tools={"enabled": True})
        assert agent.submit("run auto policy tool") == ("replied", "policy finished")
    finally:
        srv.close()
    calls = _rows(agent.h, "model_call")
    assert len(calls) == 2 and calls[0]["reasoning_items_out"] == 1 and calls[1]["reasoning_items_in"] == 0
    wire_assistant = next(m for m in srv.requests[1]["messages"] if m.get("role") == "assistant")
    assert not wire_assistant.get("reasoning_content") and "reasoning_details" not in wire_assistant
    # * An unmarked drop on a comparable request is a heuristic signal, not proof of provider loss.
    collected = diagnostics.collect(agent.h, None)
    assert collected["reasoning_drop_events"] == 1 and collected["model_calls"] == 2
    assert collected["reasoning_items_out_total"] == 1 and collected["compactions"] == 0

    # * Empty reasoning_details fall back to signatures; non-empty details win.
    sig = lambda s: {"extra_content": {"google": {"thought_signature": s}}}

    def tc(cid, name, extra=None):
        base = {"id": cid, "type": "function", "function": {"name": name, "arguments": "{}"}}
        return {**base, **(extra or {})}

    srv2 = FakeChat([{"content": "gemini counted"}, {"content": "gemini details counted"}])
    try:
        agent2 = _new_agent(tmp_path, srv2, name="gem-empty", provider="openai-chat",
                            model="gemini-test", send_reasoning=True)
        agent2.items.append({
            "role": "assistant", "content": "",
            "reasoning_details": [],
            "tool_calls": [tc("c1", "bash", sig("sig-a")), tc("c2", "bash", sig("sig-b"))],
        })
        agent2.save_transcript()
        assert agent2.submit("gemini empty details") == ("replied", "gemini counted")
        agent2.items.append({
            "role": "assistant", "content": "",
            "reasoning_details": [{"type": "reasoning.encrypted", "data": "d1"},
                                  {"type": "reasoning.encrypted", "data": "d2"}],
            "tool_calls": [tc("c3", "bash", sig("sig-c"))],
        })
        agent2.save_transcript()
        assert agent2.submit("gemini details priority") == ("replied", "gemini details counted")
    finally:
        srv2.close()
    calls2 = _rows(agent2.h, "model_call")
    # * First request has two signatures; second adds two details without double-counting its signature.
    assert [c["reasoning_items_in"] for c in calls2] == [2, 4]
    second_msgs = srv2.requests[1]["messages"]
    signatures = {tc0["extra_content"]["google"]["thought_signature"]
                  for m in second_msgs if m.get("role") == "assistant"
                  for tc0 in (m.get("tool_calls") or []) if "extra_content" in tc0}
    assert signatures == {"sig-a", "sig-b", "sig-c"} and calls2[1]["reasoning_items_out"] == 0


def test_effort_rejection_is_terminal_without_retry_or_strip(tmp_path):
    srv = FakeResponses([
        ("error", 400, {"error": {"code": "invalid_request_error",
                                   "message": "reasoning_effort is not supported " + PRIVATE_SERVER_TEXT}}),
        [say("must never be reached")],
    ])
    try:
        agent = _new_agent(tmp_path, srv, reasoning_effort="extreme-effort")
        status, _ = agent.submit("use bad effort")
        assert status == "error"
    finally:
        srv.close()
    errors = _rows(agent.h, "model_error")
    assert len(srv.requests) == 1 and len(errors) == 1
    assert errors[0]["terminal"] is True and errors[0]["status"] == 400
    assert not _rows(agent.h, "model_retry_wait") and not _rows(agent.h, "reasoning_strip")
    assert PRIVATE_SERVER_TEXT not in json.dumps(errors)


def test_unpaired_tool_call_repaired_after_midturn_rejection(tmp_path):
    orphan_id = "call_orphan_step"
    orphan_call = _tool_item("bash", orphan_id, {"command": "echo orphan", "description": "orphan"})
    holder = {}

    def inject_unpaired(_body):
        holder["agent"].items.append(orphan_call)
        return [call("write_file", 1, path="step.txt", content="x", description="step")]

    srv = FakeResponses([
        inject_unpaired,
        ("error", 400, {"error": {"message": "No tool output found for function call call_orphan_step."}}),
        [say("answered after pair repair")],
    ])
    try:
        agent = _new_agent(tmp_path, srv, file_tools={"enabled": True})
        holder["agent"] = agent
        assert agent.submit("trigger unpaired history") == ("replied", "answered after pair repair")
    finally:
        srv.close()

    errors = _rows(agent.h, "model_error")
    assert len(errors) == 1 and errors[0]["terminal"] is False and errors[0]["status"] == 400
    assert not _rows(agent.h, "model_retry_wait")
    repairs = [r for r in _rows(agent.h) if r["kind"] == "tool_result_repair"]
    assert len(repairs) == 1 and repairs[0]["added"] >= 1
    rejected_input = srv.requests[1]["input"]
    assert any(it.get("type") == "function_call" and it.get("call_id") == orphan_id
               for it in rejected_input)
    assert not any(it.get("type") == "function_call_output" and it.get("call_id") == orphan_id
                   for it in rejected_input)
    final_input = srv.requests[2]["input"]
    call_ids = {it.get("call_id") for it in final_input if it.get("type") == "function_call"}
    out_ids = {it.get("call_id") for it in final_input if it.get("type") == "function_call_output"}
    assert orphan_id in out_ids and call_ids <= out_ids


def test_image_rejection_strips_wire_images_with_one_intercepted_error(tmp_path):
    img_part = {"type": "input_image", "image_url": "data:image/png;base64,iVBORw0KGgo="}
    srv = FakeResponses([
        ("error", 400, {"error": {"code": "invalid_value",
                                   "message": "image data rejected " + PRIVATE_SERVER_TEXT}}),
        [say("answered after image strip")],
    ])
    try:
        agent = _new_agent(tmp_path, srv)
        agent.items.append({"type": "message", "role": "user",
                            "content": [{"type": "input_text", "text": "inspect image"}, img_part]})
        agent.save_transcript()
        assert agent.submit("describe attached image") == ("replied", "answered after image strip")
    finally:
        srv.close()

    def wire_images(body):
        return [p for it in body["input"] if isinstance(it.get("content"), list)
                for p in it["content"] if isinstance(p, dict) and p.get("type") == "input_image"]

    assert len(srv.requests) == 2 and len(wire_images(srv.requests[0])) == 1
    assert wire_images(srv.requests[1]) == []
    errors = _rows(agent.h, "model_error")
    assert len(errors) == 1 and errors[0]["terminal"] is False and errors[0]["status"] == 400
    assert not _rows(agent.h, "model_retry_wait")
    assert PRIVATE_SERVER_TEXT not in json.dumps(errors)


def test_edited_transcript_rejection_reloads_and_continues(tmp_path):
    holder = {}

    def reject_edited_draft(_body):
        h = holder["agent"].h
        saved = json.loads((h / "transcript.json").read_text(encoding="utf-8"))
        user_template = next(it for it in saved["items"] if it.get("role") == "user")
        extra = copy.deepcopy(user_template)
        extra["content"] = [{"type": "input_text", "text": "external mid-turn transcript edit"}]
        saved["items"].append(extra)
        (h / "transcript.json").write_text(json.dumps(saved), encoding="utf-8")
        return ("error", 400, {"error": {"message": "invalid request " + PRIVATE_SERVER_TEXT}})

    checkpoint_call = call("checkpoint", 1, summary="compact after first turn", keep_recent_turns=0)
    srv = FakeResponses([
        [say("first answer")],
        [checkpoint_call],
        reject_edited_draft,
        [say("recovered after edit rejection")],
    ])
    try:
        agent = _new_agent(tmp_path, srv, checkpoint_tool={"enabled": True})
        holder["agent"] = agent
        assert agent.submit("first human") == ("replied", "first answer")
        status, reply = agent.submit("second human")
        assert status == "replied" and reply == "recovered after edit rejection"
    finally:
        srv.close()

    errors = _rows(agent.h, "model_error")
    assert len(errors) == 1 and errors[0]["terminal"] is False and errors[0]["status"] == 400
    assert not _rows(agent.h, "model_retry_wait")
    assert len(srv.requests) == 4 and len(_rows(agent.h, "model_call")) == 3
    assert PRIVATE_SERVER_TEXT not in json.dumps(errors)


def test_cancel_during_overflow_summary_keeps_overflow_nonterminal(tmp_path):
    summary_busy = ("error", 429, {"error": {"code": "rate_limit_error",
                                             "message": PRIVATE_SERVER_TEXT}})
    srv = FakeResponses([
        [say("a")], [say("b")], [say("c")],
        ("error", 413, {"error": {"code": "context_length_exceeded", "message": "context window exceeds"}}),
        summary_busy, summary_busy,
    ])
    try:
        agent = _new_agent(tmp_path, srv, context_window=32000, request_max_retries=0,
                           compaction={"enabled": False, "keep_recent_tokens": 20, "reserve_tokens": 5})
        _asymmetric_history(agent)

        def cancel_on_sleep(_seconds):
            agent.cancel()

        agent._sleep = cancel_on_sleep
        with pytest.raises(Cancelled):
            agent.submit("overflow then interrupted summary")
    finally:
        srv.close()

    events = _rows(agent.h)
    errors = [r for r in events if r["kind"] == "model_error"]
    overflow_errors = [r for r in errors if r["code"] == "context_length_exceeded"]
    summary_errors = [r for r in errors if r["status"] == 429]
    assert len(errors) == 2
    assert len(overflow_errors) == 1 and overflow_errors[0]["terminal"] is False
    assert len(summary_errors) == 1 and summary_errors[0]["terminal"] is False
    assert not [r for r in errors if r["terminal"] is True]
    assert not [r for r in events if r["kind"] == "compaction"]
    assert events.index(summary_errors[0]) < events.index(overflow_errors[0])


def test_view_image_todo_history_checkpoint_error_kinds(tmp_path):
    batch1 = [
        _tool_item("view_image", "vi_missing", {"path": "missing-image.png"}),
        _tool_item("todo", "todo_off", {"action": "list"}),
        _tool_item("session_history", "hist_off", {"action": "list"}),
    ]
    # * checkpoint is a solo tool barrier in its own model response batch.
    cp_batch = [_tool_item("checkpoint", "cp_off", {"summary": "off", "keep_recent_turns": 0})]
    srv = FakeResponses([batch1, cp_batch, [say("misc tools handled")]])
    try:
        agent = _new_agent(tmp_path, srv, todo_tool={"enabled": False}, checkpoint_tool={"enabled": False},
                           session_history={"enabled": False})
        assert agent.submit("run misc disabled tools") == ("replied", "misc tools handled")
    finally:
        srv.close()

    grouped = {}
    wanted = {c["call_id"] for c in (*batch1, *cp_batch)}
    for row in _rows(agent.h):
        if row.get("call_id") in wanted and row["kind"] in ("tool_result", "tool_error"):
            grouped.setdefault(row["call_id"], []).append(row)
    assert set(grouped) == wanted and all(len(v) == 1 for v in grouped.values()), grouped
    by_call = {cid: rows[0] for cid, rows in grouped.items()}
    for cid in ("todo_off", "hist_off", "cp_off"):
        assert by_call[cid]["kind"] == "tool_error" and by_call[cid]["error_kind"] == "disabled"
    assert by_call["vi_missing"]["kind"] == "tool_error"
    assert by_call["vi_missing"]["error_kind"] == "runtime_error", by_call["vi_missing"]


def test_bash_jobs_missing_args_and_sessions_export_cli(tmp_path, monkeypatch, capsys):
    from test_bash_jobs import host_shell

    home = tmp_path / "export-home"
    srv = FakeResponses([
        [_tool_item("bash_jobs", "bj_no_args", {}), _tool_item("bash_jobs", "bj_bad_json", "{")],
        [say("export source ready")],
    ])
    target = home / "sessions" / "diagexport01"
    try:
        agent = _new_agent(tmp_path, srv, name="export-src", command_shell=host_shell(),
                           bash_jobs={"enabled": True, "auto_background": False})
        assert agent.submit("invalid bash_jobs queries") == ("replied", "export source ready")
        agent.cancel()
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(agent.h, target)
    finally:
        srv.close()

    errors = _rows(target, "tool_error")
    assert len(errors) == 2
    by_call = {r["call_id"]: r for r in errors}
    assert by_call["bj_no_args"]["error_kind"] == "invalid_args"
    assert by_call["bj_bad_json"]["error_kind"] == "invalid_json"
    assert all(r["result"]["status"] == "error" for r in errors)

    monkeypatch.setenv("FREEHAND_HOME", str(home))
    # * Force the local CLI export path on Windows hosts where native sessions export requires WSL.
    monkeypatch.setattr(sys, "platform", "linux")
    assert cli.main(["sessions", "export", "diagexport01"]) == 0
    markdown = capsys.readouterr().out

    paired = [p for p in export.paired_journal(target)
              if p[0].get("kind") == "tool_call" and p[0].get("call_id") in by_call]
    assert len(paired) == 2 and all(p[1] is not None and p[1].get("kind") == "tool_result" for p in paired)

    # * Parse each exported `### bash_jobs` fenced receipt into structured action/status fields.
    lines = markdown.splitlines()
    receipts = []
    for index, line in enumerate(lines):
        if line != "### bash_jobs":
            continue
        cursor = index + 1
        while cursor < len(lines) and not lines[cursor]:
            cursor += 1
        assert cursor < len(lines)
        language = lines[cursor].lstrip("`")
        bar = lines[cursor][:len(lines[cursor]) - len(language)]
        assert len(bar) >= 3 and language == "text"
        end = cursor + 1
        while end < len(lines) and lines[end] != bar:
            end += 1
        assert end < len(lines)
        body = lines[cursor + 1:end]
        assert body
        _action, sep, status = body[0].rpartition(" · ")
        assert sep
        receipts.append(status)

    assert len(receipts) == len(paired) == 2
    assert receipts == ["error", "error"]
    paired_statuses = sorted(p[1]["result"]["status"] for p in paired)
    assert paired_statuses == ["error", "error"]


def _assert_timer_terminals(agent: Agent, srv: FakeResponses, expected: dict[str, tuple[str | None, str]]) -> None:
    rows = _rows(agent.h)
    wire_outputs: dict[str, list] = {cid: [] for cid in expected}
    for item in srv.requests[1]["input"]:
        if item.get("type") == "function_call_output" and item.get("call_id") in wire_outputs:
            wire_outputs[item["call_id"]].append(json.loads(item["output"]))
    for cid, (error_kind, status) in expected.items():
        calls = [r for r in rows if r.get("call_id") == cid and r["kind"] == "tool_call"]
        terminals = [r for r in rows if r.get("call_id") == cid and r["kind"] in ("tool_result", "tool_error")]
        assert len(calls) == 1 and calls[0]["tool"] == "timer"
        # * Timer display arguments never carry the label into journal metadata.
        assert "label" not in json.loads(calls[0]["args"])
        assert len(terminals) == 1, (cid, terminals)
        row = terminals[0]
        assert row["result"]["status"] == status
        if error_kind is None:
            assert row["kind"] == "tool_result" and "error_kind" not in row
        else:
            assert row["kind"] == "tool_error" and row["error_kind"] == error_kind
        assert len(wire_outputs[cid]) == 1 and wire_outputs[cid][0]["status"] == status
        assert not _has_key(wire_outputs[cid][0], "error_kind")


def test_timer_batch_error_kinds_wire_json_and_diagnostics(tmp_path):
    missing_id = "timer_" + "0" * 32
    batch = [
        _tool_item("timer", "t_bad_json", "{"),
        _tool_item("timer", "t_bad_args", {"action": "set", "label": "x", "in_s": 0}),
        _tool_item("timer", "t_missing_cancel", {"action": "cancel", "id": missing_id}),
        _tool_item("timer", "t_list_ok", {"action": "list"}),
    ]
    srv = FakeResponses([batch, [say("timer batch handled")]])
    try:
        agent = _new_agent(tmp_path, srv, name="timer-diag", timer_tool={"enabled": True})
        assert agent.submit("exercise timer failures") == ("replied", "timer batch handled")
    finally:
        srv.close()

    assert len(srv.requests) == 2
    _assert_timer_terminals(agent, srv, {
        "t_bad_json": ("invalid_json", "error"),
        "t_bad_args": ("invalid_args", "error"),
        "t_missing_cancel": ("runtime_error", "error"),
        "t_list_ok": (None, "ok"),
    })
    # * The aggregator must read the real journal under the timer name, never double-count or invent compaction.
    diag = diagnostics.collect(agent.h, None)
    assert diag["tool_calls_by_name"] == {"timer": 4}
    assert diag["tool_errors_by_name"] == {
        "timer": {"total": 3, "by_kind": {"invalid_json": 1, "invalid_args": 1, "runtime_error": 1}},
    }
    assert diag["compactions"] == 0 and not _rows(agent.h, "compaction")


def test_timer_disabled_list_error_kind_and_diagnostics(tmp_path):
    srv = FakeResponses([
        [_tool_item("timer", "t_off_list", {"action": "list"})],
        [say("disabled timer handled")],
    ])
    try:
        agent = _new_agent(tmp_path, srv, name="timer-off", timer_tool={"enabled": False})
        assert agent.submit("list disabled timers") == ("replied", "disabled timer handled")
    finally:
        srv.close()

    assert len(srv.requests) == 2
    _assert_timer_terminals(agent, srv, {"t_off_list": ("disabled", "error")})
    diag = diagnostics.collect(agent.h, None)
    assert diag["tool_calls_by_name"] == {"timer": 1}
    assert diag["tool_errors_by_name"] == {"timer": {"total": 1, "by_kind": {"disabled": 1}}}
    assert diag["compactions"] == 0


@pytest.mark.parametrize("wire_format,malformed_kind", [
    ("responses", "token_count"),
    ("responses", "details"),
    ("chat", "token_count"),
    ("chat", "details"),
])
def test_malformed_main_usage_is_terminal_error_without_retry_or_counter_loss(
        tmp_path, wire_format, malformed_kind):
    counter = {"n": 0}

    def usage(*_args):
        k = counter["n"]
        counter["n"] += 1
        if wire_format == "chat":
            body = {"prompt_tokens": 500, "completion_tokens": 25,
                    "prompt_tokens_details": {"cached_tokens": 40},
                    "completion_tokens_details": {"reasoning_tokens": 5}}
        else:
            body = {"input_tokens": 500, "input_tokens_details": {"cached_tokens": 40},
                    "output_tokens": 25, "output_tokens_details": {"reasoning_tokens": 5}}
        if k >= 1:
            token_key = "prompt_tokens" if wire_format == "chat" else "input_tokens"
            key = token_key if malformed_kind == "token_count" else token_key + "_details"
            body[key] = "N/A" if malformed_kind == "token_count" else [1]
        return body

    if wire_format == "chat":
        srv = FakeChat([{"content": "warm usage answer"}, {"content": "broken usage answer"},
                        {"content": "unexpected extra call"}], usage=usage)
    else:
        srv = FakeResponses([[say("warm usage answer")], [say("broken usage answer")],
                             [say("unexpected extra call")]], usage=usage)
    try:
        cfg = {"auth": "none", "request_max_retries": 4, "stream_max_retries": 4,
               "compaction": {"enabled": False}, "checkpoint_tool": {"enabled": False}}
        if wire_format == "chat":
            cfg.update(provider="openai-chat", model="some/model")
        agent = _new_agent(tmp_path, srv, name="usage-f1", **cfg)
        sleeps = []
        agent._sleep = sleeps.append

        assert agent.submit("warmup usage question") == ("replied", "warm usage answer")
        counter_keys = ("input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens",
                        "reasoning_tokens", "cost_usd")
        before = {key: agent.meta[key] for key in counter_keys}
        assert before["input_tokens"] > 0 and before["output_tokens"] > 0

        status, summary = agent.submit("malformed usage question")
        assert status == "error" and status != "context_full"
        assert isinstance(summary, str) and summary
        # * One warmup request plus the single failed main request: no retries, summary, or cliff.
        assert len(srv.requests) == 2
        assert not sleeps and not _rows(agent.h, "model_retry_wait")
        assert not _rows(agent.h, "model_retry") and not agent.meta.get("model_retry")
        assert not _rows(agent.h, "compaction")

        saved_meta = json.loads((agent.h / ".state" / "meta.json").read_text(encoding="utf-8"))
        assert agent.meta["status"] == saved_meta["status"] == "error"
        assert saved_meta["finish_summary"] == summary
        for key in counter_keys:
            assert agent.meta[key] == before[key]
            assert saved_meta[key] == before[key]

        turn_ends = _rows(agent.h, "turn_end")
        assert turn_ends and turn_ends[-1]["status"] == "error"
        assert any(r.get("terminal") is True for r in _rows(agent.h, "model_error"))

        saved_items = json.loads((agent.h / "transcript.json").read_text(encoding="utf-8"))["items"]
        persisted = json.dumps(saved_items, ensure_ascii=False)
        assert "warmup usage question" in persisted and "malformed usage question" in persisted
    finally:
        srv.close()
