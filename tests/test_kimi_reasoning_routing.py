"""Kimi Coding wire reasoning_details sanitization across live route switches, overrides, and keep-alive."""
from __future__ import annotations

import copy
import json
import socket
import ssl

import pytest

from edit_helpers import journal_records, read_transcript
from fake_providers import FakeChat
from fakes import make_session, meta
from freehand.runtime import providers
from freehand.runtime.agent import Agent
from test_provider_http import route_https_to_loopback

CHAT = providers.CHAT
OR_BASE = "https://openrouter.ai/api/v1"
KIMI_BASE = "https://api.kimi.ai:443/coding/v1/"
KIMI_ENV = "FH_KIMI_REASONING_KEY"
OR_ENV = "FH_OR_REASONING_KEY"


def _route_both(srv, monkeypatch):
    """Route only the two configured HTTPS hosts to one loopback FakeChat server."""
    hosts = {"openrouter.ai", "api.kimi.ai"}
    connect = socket.create_connection

    def loopback(address, *args, **kwargs):
        if address[0] in hosts and address[1] == 443:
            address = srv.httpd.server_address
        else:
            assert address[0] == "127.0.0.1", f"unexpected external connection {address[0]}"
        return connect(address, *args, **kwargs)

    def unwrap(_context, sock, *, server_hostname=None, **_kwargs):
        assert server_hostname in hosts
        return sock

    monkeypatch.setattr(socket, "create_connection", loopback)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", unwrap)
    monkeypatch.setenv("no_proxy", ",".join(sorted(hosts)))
    monkeypatch.setenv("NO_PROXY", ",".join(sorted(hosts)))


def _wire_assistant_details(request: dict) -> list[list]:
    return [m["reasoning_details"] for m in request["messages"]
            if m.get("role") == "assistant" and m.get("reasoning_details")]


def test_live_chat_switch_openrouter_kimi_openrouter_sanitizes_only_kimi_wire(tmp_path, monkeypatch):
    monkeypatch.setenv(OR_ENV, "fixture-openrouter-key")
    monkeypatch.setenv(KIMI_ENV, "fixture-kimi-key")
    details_one = [
        {"type": "reasoning.text", "text": "step one", "index": 0, "signature": "sig-one"},
        {"type": "reasoning.encrypted", "data": "encrypted-two", "index": 1},
    ]
    details_two = [{"type": "reasoning.text", "text": "step two", "index": 0}]
    srv = FakeChat([
        {"content": "or reply", "reasoning": "step one", "reasoning_details": details_one},
        {"content": "kimi reply", "reasoning": "step two", "reasoning_details": details_two},
        {"content": "or again"},
    ])
    _route_both(srv, monkeypatch)
    try:
        h = make_session(tmp_path, OR_BASE, provider=CHAT, model="google/gemini-4-neon", auth="api_key",
                         api_key_env=OR_ENV, status_line=False)
        agent = Agent(h)
        agent.log_to_stderr = False
        agent.start()
        assert agent.submit("first on openrouter") == ("replied", "or reply")
        origins_after_first = meta(h)["user_origins"]["digests"]

        agent.switch_api("k3.2-flash", CHAT, api_base=KIMI_BASE, auth="api_key", api_key_env=KIMI_ENV)
        assert agent.provider.name == CHAT
        assert agent.submit("now on kimi") == ("replied", "kimi reply")

        kimi_wire_details = _wire_assistant_details(srv.requests[1])
        assert kimi_wire_details == [[{k: v for k, v in item.items() if k != "index"} for item in details_one]]
        # * Other reasoning fields survive alongside the stripped index.
        kimi_assistants = [m for m in srv.requests[1]["messages"] if m.get("role") == "assistant"]
        assert any(m.get("reasoning_content") == "step one" for m in kimi_assistants)

        agent.switch_api("google/gemini-4-neon", CHAT, api_base=OR_BASE, auth="api_key", api_key_env=OR_ENV)
        assert agent.submit("back on openrouter") == ("replied", "or again")
    finally:
        srv.close()

    assert srv.paths == ["/api/v1/chat/completions", "/coding/v1/chat/completions", "/api/v1/chat/completions"]
    back_details = _wire_assistant_details(srv.requests[2])
    assert back_details == [details_one, details_two]
    saved = meta(h)
    assert saved["user_origins"]["digests"][:1] == origins_after_first
    assert len(saved["user_origins"]["digests"]) == 3 and saved["user_origins"]["complete"] is True

    stored_details = [m["reasoning_details"] for m in read_transcript(h)
                      if m.get("role") == "assistant" and m.get("reasoning_details")]
    assert stored_details == [details_one, details_two]
    kinds = {record.get("kind") for record in journal_records(h)}
    assert "reasoning_strip" not in kinds and "transcript_revert" not in kinds


@pytest.mark.parametrize("send_reasoning", ["off", "auto"])
def test_kimi_reasoning_request_extra_messages_override_not_mutated(tmp_path, monkeypatch, send_reasoning):
    """Overridden request_extra messages bypass history(), but Kimi wire still drops index without mutation."""
    monkeypatch.setenv(KIMI_ENV, "fixture-kimi-key")
    override_messages = [
        {"role": "user", "content": "override question"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_override_1", "type": "function",
             "function": {"name": "bash", "arguments": "{\"command\":\"echo 1\"}"}},
        ], "reasoning_details": [
            {"type": "reasoning.text", "text": "override thought", "index": 0, "extra": "kept"},
            {"type": "reasoning.text", "text": "plain"},
        ]},
        {"role": "tool", "tool_call_id": "call_override_1", "content": "done"},
    ]
    snapshot = copy.deepcopy(override_messages)
    srv = FakeChat([{"content": "override reply"}])
    route_https_to_loopback(srv, monkeypatch, host="api.kimi.ai")
    try:
        h = make_session(tmp_path, "https://api.kimi.ai/coding/v1/", provider=CHAT, model="k3.2-flash",
                         auth="api_key", api_key_env=KIMI_ENV, status_line=False, send_reasoning=send_reasoning,
                         request_extra={"messages": override_messages})
        agent = Agent(h)
        agent.log_to_stderr = False
        agent.start()
        assert agent.submit("trigger") == ("replied", "override reply")
    finally:
        srv.close()

    wire_messages = srv.requests[0]["messages"]
    assistant = next(m for m in wire_messages if m.get("role") == "assistant")
    assert agent.cfg["request_extra"]["messages"] == snapshot
    if send_reasoning == "off":
        assert "reasoning_details" not in assistant and "reasoning_content" not in assistant
    else:
        assert assistant["reasoning_details"] == [
            {"type": "reasoning.text", "text": "override thought", "extra": "kept"},
            {"type": "reasoning.text", "text": "plain"},
        ]
        assert "reasoning_content" in assistant  # * Kimi fill_empty adds the field on tool calls
    assert all("index" not in item for item in (assistant.get("reasoning_details") or []) if isinstance(item, dict))


def test_kimi_send_reasoning_off_drops_details_on_wire_but_keeps_transcript(tmp_path, monkeypatch):
    monkeypatch.setenv(KIMI_ENV, "fixture-kimi-key")
    details = [{"type": "reasoning.text", "text": "old thought", "index": 4}]
    seed = [
        {"role": "user", "content": "old human"},
        {"role": "assistant", "content": "old answer", "reasoning_content": "old thought",
         "reasoning_details": details},
    ]
    h = make_session(tmp_path, KIMI_BASE, provider=CHAT, model="k3.2-flash", auth="api_key",
                     api_key_env=KIMI_ENV, status_line=False, send_reasoning="off")
    (h / "transcript.json").write_text(json.dumps({"items": seed}), encoding="utf-8")
    state = h / ".state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "meta.json").write_text(json.dumps({
        "user_origins": {"version": 1, "complete": True, "digests": []},
    }), encoding="utf-8")
    srv = FakeChat([{"content": "next answer"}])
    route_https_to_loopback(srv, monkeypatch, host="api.kimi.ai")
    try:
        agent = Agent(h)
        agent.log_to_stderr = False
        agent.start()
        assert agent.run_turn(interactive=True) == ("replied", "next answer")
    finally:
        srv.close()

    wire_assistant = next(m for m in srv.requests[0]["messages"] if m.get("role") == "assistant")
    assert wire_assistant["content"] == "old answer"
    assert "reasoning_details" not in wire_assistant and "reasoning_content" not in wire_assistant
    stored_assistant = next(m for m in read_transcript(h) if m.get("role") == "assistant")
    assert stored_assistant["reasoning_details"] == details and stored_assistant["reasoning_content"] == "old thought"
