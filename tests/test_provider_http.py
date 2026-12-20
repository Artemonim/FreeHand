"""Provider HTTP headers on the wire, including the standalone runtime copied into containers."""
from __future__ import annotations

import os
import socket
import ssl
import subprocess
import sys
import threading
import time
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from fake_providers import FakeChat, _Server
from fakes import FakeResponses, make_session, meta, say, send_json
from freehand import __version__, cli
from freehand.runtime import agent as runtime, auth, providers


@pytest.mark.parametrize("provider", ["openai-chat", "openai-responses"])
@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
@pytest.mark.parametrize("standalone", [False, True], ids=["package", "standalone"])
def test_provider_http_user_agent_passes_gateway_check(tmp_path, monkeypatch, provider, stream, standalone):
    if provider == "openai-chat":
        entry = {"content": "ok"}
        srv = FakeChat([entry if stream else ("json", entry)])
    else:
        srv = FakeResponses([[say("ok")]])
    handler_class = srv.httpd.RequestHandlerClass
    original_post = handler_class.do_POST

    def check_user_agent(handler):
        # Simulate the reported gateway rule without contacting Cloudflare or a real model API.
        if handler.headers.get("User-Agent", "").startswith("Python-urllib/"):
            handler.rfile.read(int(handler.headers.get("Content-Length") or 0))
            handler.send_response(403)
            handler.end_headers()
            handler.wfile.write(b"error code: 1010")
        else:
            original_post(handler)

    monkeypatch.setattr(handler_class, "do_POST", check_user_agent)
    try:
        h = make_session(tmp_path, srv.url + "/v1", provider=provider, stream=stream)
        if standalone:
            result = subprocess.run([sys.executable, "-I", str(h / "src" / "agent.py")],
                                    env={**os.environ, "FREEHAND_SESSION": str(h)},
                                    capture_output=True, text=True, timeout=20)
            assert result.returncode == 0, result.stderr
        else:
            assert runtime.Agent(h).run() == 0
    finally:
        srv.close()
    assert meta(h)["finish_summary"] == "ok"
    assert len(srv.headers) == 1
    headers = {k.lower(): v for k, v in srv.headers[0].items()}
    assert headers["user-agent"] == f"freehand/{__version__}"
    assert headers["content-type"] == "application/json"
    path = "/chat/completions" if provider == "openai-chat" else "/responses"
    assert srv.paths == ["/v1" + path]


@pytest.mark.parametrize("header_name", [None, "User-Agent", "user-agent", "USER-AGENT", "uSeR-aGeNt"])
def test_post_user_agent_preserves_explicit_headers_and_uses_running_version(tmp_path, header_name):
    received = []

    def respond(handler, index, body):
        received.append(handler.headers.get_all("User-Agent"))
        send_json(handler, 200, {"ok": True})

    srv = _Server(respond)
    headers = {"Content-Type": "application/json", "X-Test-Header": "unchanged"}
    expected = f"freehand/{runtime.VERSION}"
    if header_name:
        headers[header_name] = expected = "custom-client/1.0"
    original_headers = dict(headers)
    agent = runtime.Agent(tmp_path / "session")
    # Resuming a session from an older release must not misidentify the running client.
    agent.meta["version"] = "0.0.0"
    body = {"model": "fake", "stream": False}
    try:
        assert providers._post(agent, srv.url, headers, body, None) == {"ok": True}
    finally:
        srv.close()
    assert received == [[expected]]
    assert headers == original_headers
    assert srv.headers[0]["x-test-header"] == "unchanged"
    assert srv.headers[0]["content-type"] == "application/json"
    assert srv.requests == [body]


def route_https_to_loopback(srv, monkeypatch, host="openrouter.ai"):
    """Let the configured host select the real wire format while replacing only the network and TLS."""
    connect = socket.create_connection

    def loopback(address, *args, **kwargs):
        if address == (host, 443):
            address = srv.httpd.server_address
        assert address[0] == "127.0.0.1", f"unexpected external destination {address[0]}"
        return connect(address, *args, **kwargs)

    def unwrap(_context, sock, *, server_hostname, **_kwargs):
        assert server_hostname == host
        return sock

    monkeypatch.setattr(socket, "create_connection", loopback)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", unwrap)
    monkeypatch.setenv("no_proxy", f"127.0.0.1,{host}")


def test_openrouter_app_attribution_headers_follow_the_request_host(tmp_path, monkeypatch):
    """Catches OpenRouter chat calls that omit app attribution, and other hosts that receive it."""
    srv = FakeChat([("json", {"content": "ok"}), ("json", {"content": "ok"})])
    route_https_to_loopback(srv, monkeypatch)
    try:
        routed_root = tmp_path / "routed"
        other_root = tmp_path / "other"
        routed_root.mkdir()
        other_root.mkdir()
        routed = make_session(routed_root, "https://openrouter.ai/api/v1", provider="openai-chat", stream=False)
        other = make_session(other_root, srv.url + "/v1", provider="openai-chat", stream=False)
        assert runtime.Agent(routed).run() == 0
        assert runtime.Agent(other).run() == 0
    finally:
        srv.close()
    assert len(srv.headers) == 2
    routed_headers, other_headers = srv.headers
    assert routed_headers["http-referer"] == "https://github.com/microsoft/FreeHand"
    assert routed_headers["x-openrouter-title"] == "Freehand"
    assert routed_headers["x-openrouter-categories"] == "cli-agent"
    assert routed_headers["content-type"] == "application/json"
    assert routed_headers["user-agent"] == f"freehand/{__version__}"
    assert routed_headers.get("x-session-id")
    for name in ("http-referer", "x-openrouter-title", "x-openrouter-categories", "x-session-id"):
        assert name not in other_headers
    assert other_headers["content-type"] == "application/json"
    assert other_headers["user-agent"] == f"freehand/{__version__}"


def test_post_user_agent_does_not_hide_unrelated_forbidden_errors(tmp_path):
    def respond(handler, index, body):
        send_json(handler, 403, {"error": {"message": "permission denied"}})

    srv = _Server(respond)
    try:
        with pytest.raises(providers.HTTPStatusError) as error:
            providers._post(runtime.Agent(tmp_path / "session"), srv.url, {}, {}, None)
    finally:
        srv.close()
    assert error.value.status == 403 and "permission denied" in error.value.body
    assert len(srv.requests) == 1
    assert srv.headers[0]["user-agent"] == f"freehand/{__version__}"


@pytest.mark.parametrize("effort", ["none", "low"])
def test_mistral_hosted_deepseek_passes_strict_schema_and_tool_round_trip(tmp_path, monkeypatch, effort):
    def strict_reply(body):
        if "thinking" in body:
            return ("error", 422, {"detail": [{"type": "extra_forbidden", "loc": ["body", "thinking"]}]})
        assert body["reasoning_effort"] == effort
        return {"tool_calls": [("bash", {"command": "echo freehand-check"})]}

    srv = FakeChat([strict_reply, {"content": "ok"}])
    route_https_to_loopback(srv, monkeypatch, "api.mistral.ai")
    try:
        h = make_session(tmp_path, "https://api.mistral.ai/v1", provider="openai-chat",
                         model="deepseek-v4-1-flash-1017", reasoning_effort=effort)
        assert runtime.Agent(h).run() == 0
    finally:
        srv.close()
    assert meta(h)["finish_summary"] == "ok"
    assert srv.paths == ["/v1/chat/completions"] * 2
    assert all("thinking" not in request and request["reasoning_effort"] == effort for request in srv.requests)
    messages = srv.requests[1]["messages"]
    tool = next(m for m in messages if m["role"] == "tool")
    call = next(m for m in messages if m.get("tool_calls"))["tool_calls"][0]
    assert tool["tool_call_id"] == call["id"] and "freehand-check" in tool["content"]



@pytest.fixture
def gateway():
    """Refuses urllib's own User-Agent the way the reported gateway does (403, error 1010); answers the rest."""
    seen: list[tuple[str, str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def answer(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            agent = self.headers.get("User-Agent", "")
            seen.append((self.command, self.path, agent))
            refused = agent.startswith("Python-urllib/")
            body = b"error code: 1010" if refused else b'{"data": [{"id": "m1"}]}'
            self.send_response(403 if refused else 200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = answer

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}", seen
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_model_list_and_sign_in_requests_pass_the_gateway_check(gateway):
    url, seen = gateway
    assert auth.get_json(f"{url}/v1/models", "key") == {"data": [{"id": "m1"}]}
    assert auth.post_form(f"{url}/oauth/token", {"grant_type": "refresh_token"}) == {"data": [{"id": "m1"}]}
    assert seen == [("GET", "/v1/models", f"freehand/{__version__}"),
                    ("POST", "/oauth/token", f"freehand/{__version__}")]


def test_standalone_auth_requests_pass_the_gateway_check(gateway):
    url, seen = gateway
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import auth; "
            "auth.get_json(sys.argv[2] + '/v1/models'); auth.post_form(sys.argv[2] + '/oauth/token', {})")
    result = subprocess.run([sys.executable, "-I", "-c", code, str(Path(auth.__file__).parent), url],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    # Copied into a container the runtime has no package around it to ask for the version.
    assert [agent for _, _, agent in seen] == ["freehand", "freehand"]


def test_reasoning_check_sends_the_user_agent(tmp_path):
    srv = FakeResponses([[say("17:45")], [say("17:45")]])
    try:
        cli.reasoning_round_trip("key", "m", srv.url + "/v1")
    finally:
        srv.close()
    agents = [{k.lower(): v for k, v in h.items()}.get("user-agent") for h in srv.headers]
    assert agents == [f"freehand/{__version__}"] * 2


@pytest.mark.parametrize("retry_after", [None, "3", "0", "date"],
                         ids=["backoff", "seconds", "zero", "http-date"])
def test_real_http_429_from_fake_chat_provider_retries_end_to_end(tmp_path, monkeypatch, retry_after):
    """A real HTTP 429 from the chat provider retries once with the backoff or server-advised wait."""
    headers = None
    if retry_after == "date":
        headers = {"Retry-After": formatdate(time.time() + 120, usegmt=True)}
    elif retry_after is not None:
        headers = {"Retry-After": retry_after}

    def respond(handler, index, body):
        if index == 0:
            send_json(handler, 429, {"error": {"code": 429, "message": "Rate limit exceeded"}}, headers)
            return
        send_json(handler, 200, {"model": body["model"], "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}})

    srv = _Server(respond)
    waits = []
    try:
        h = make_session(tmp_path, srv.url + "/v1", provider="openai-chat", stream=False)
        monkeypatch.setattr(runtime.random, "uniform", lambda a, b: 1.0)
        monkeypatch.setattr(runtime.Agent, "_sleep", lambda self, seconds: waits.append(seconds))
        assert runtime.Agent(h).run() == 0
    finally:
        srv.close()
    assert len(srv.requests) == 2 and len(srv.paths) == 2
    if retry_after == "date":
        assert len(waits) == 1 and 100 < waits[0] <= 121
    elif retry_after == "3":
        assert waits == pytest.approx([3.0])
    elif retry_after == "0":
        assert waits == pytest.approx([0.0])
    else:
        assert waits == pytest.approx([0.2])
    assert meta(h)["finish_summary"] == "ok"
    assert meta(h)["throttle_waits"] == 1
