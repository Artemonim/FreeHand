"""Child pre-network deny_providers guard tests with intercepted external boundaries."""
from __future__ import annotations

import json
import socket
import threading
import urllib.parse
import urllib.request

import pytest

from fakes import FakeResponses, make_session, say
from freehand import headless, titles
from freehand.runtime import keepalive_request, providers, route_policy
from freehand.runtime.agent import Agent, ModelError, SessionConfigError
import test_route_policy as h

relay = h.relay


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    h.clear_policy_env(monkeypatch)
    h.set_stub(monkeypatch)


@pytest.fixture
def network_guard(monkeypatch):
    """Record and block every non-loopback boundary attempt before any packet can leave the machine."""
    attempts: list[tuple[str, str]] = []
    original_open = urllib.request.OpenerDirector.open
    original_connect = socket.create_connection

    def is_local(host: str) -> bool:
        return host in ("127.0.0.1", "localhost", "::1", "")

    def guarded_open(opener, req, *args, **kwargs):
        url = getattr(req, "full_url", None) or str(req)
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        if is_local(host):
            attempts.append(("local", url))
            return original_open(opener, req, *args, **kwargs)
        attempts.append(("opener", url))
        raise AssertionError("NETWORK CALLED")

    def guarded_connect(address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) and address else str(address)
        if is_local(str(host).lower()):
            return original_connect(address, *args, **kwargs)
        attempts.append(("socket", str(address)))
        raise AssertionError("NETWORK CALLED")

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", guarded_open)
    monkeypatch.setattr(socket, "create_connection", guarded_connect)
    return attempts


def journal(agent, kind=None):
    path = agent.h / "log" / "journal.jsonl"
    if not path.exists():
        return []
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return [row for row in rows if kind is None or row.get("kind") == kind]


def forbidden_body(exc) -> dict:
    return json.loads(exc.body)["error"]


def make_denied_agent(tmp_path, monkeypatch, *, url="https://api.openai.com/v1", **config):
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, '["openai"]')
    root = make_session(tmp_path, url, model="gpt-x", auth="api_key", api_key_env="OPENAI_API_KEY",
                        **config)
    return root


def test_start_ensure_policy_credentials_and_headless_fail_before_network(
        tmp_path, monkeypatch, network_guard):
    """OpenAI child startup, explicit guard, credentials and headless mode fail closed before I/O."""
    root = make_denied_agent(tmp_path / "start", monkeypatch)
    blocked = Agent(root)
    blocked.log_to_stderr = False
    with pytest.raises(SessionConfigError):
        blocked.start()
    inspect = Agent(root)
    inspect.log_to_stderr = False
    inspect.load_config()
    with pytest.raises(SessionConfigError):
        inspect.ensure_route_policy()
    with pytest.raises(providers.HTTPStatusError) as caught:
        inspect.credentials()
    assert caught.value.status == 403
    assert forbidden_body(caught.value)["code"] == "permission_error"
    import io
    stderr = io.StringIO()
    rc, summary = headless.run_headless(root, stderr=stderr)
    assert rc == 2 and summary == ""
    assert network_guard == []


def test_provider_send_and_post_refuse_before_io(tmp_path, monkeypatch, network_guard):
    """Responses/Chat send and direct _post reject denied OpenAI destinations before websocket or HTTP."""
    agent = h.make_agent(tmp_path / "provider", name="provider")
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, '["openai"]')
    agent.cfg.update({
        "provider": "openai-responses", "api_base": "https://api.openai.com/v1",
        "model": "gpt-x", "auth": "api_key", "api_key_env": "OPENAI_API_KEY",
    })
    for send in (
        lambda: providers.Responses().send(agent, "fixture-token", "api_key"),
        lambda: providers.Chat().send(agent, "fixture-token", "api_key"),
        lambda: providers._post(agent, "https://api.openai.com/v1/responses",
                                {"Content-Type": "application/json"},
                                {"model": "gpt-x", "input": []}, None),
    ):
        with pytest.raises(providers.HTTPStatusError) as caught:
            send()
        assert caught.value.status == 403
        assert forbidden_body(caught.value)["code"] == "permission_error"
    with pytest.raises(providers.HTTPStatusError) as caught:
        agent.credentials()
    assert caught.value.status == 403
    assert network_guard == []


def test_keepalive_transport_and_title_service_guarded(tmp_path, monkeypatch, network_guard):
    """Keepalive Transport and titles.TextRequest use the child guard for their own fixed destinations."""
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, '["openai"]')
    request = keepalive_request.Request(
        provider=providers.RESPONSES,
        url="https://api.openai.com/v1/responses",
        headers={"Content-Type": "application/json"},
        body={"model": "gpt-x", "input": []},
        token=None,
        auth="api_key",
        api_key_env="OPENAI_API_KEY",
        user_agent="freehand/test",
        cap=16,
        tail_tokens=0,
    )
    transport = keepalive_request.Transport(request, threading.Event(), lambda sending: None, timeout=1.0)
    with pytest.raises(providers.HTTPStatusError) as caught:
        transport.send(request)
    assert caught.value.status == 403
    assert forbidden_body(caught.value)["code"] == "permission_error"
    cfg = {
        "provider": "openai-responses", "api_base": "https://api.openai.com/v1",
        "model": "gpt-x", "auth": "api_key", "api_key_env": "OPENAI_API_KEY",
    }
    title_root = tmp_path / "title"
    title_root.mkdir()
    title = titles.TextRequest(title_root, cfg, "Name the session.", lambda: None, fixed=True)
    assert title.request("hello") is None
    assert network_guard == []


def test_chatgpt_auth_blocked_before_oauth_refresh(tmp_path, monkeypatch, network_guard):
    """Explicit chatgpt auth is denied before any sign-in refresh or provider request."""
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, '["chatgpt"]')
    root = make_session(tmp_path / "chatgpt", "https://api.openai.com/v1", model="gpt-x",
                        auth="chatgpt")
    agent = Agent(root)
    agent.log_to_stderr = False
    agent.load_config()
    with pytest.raises(providers.HTTPStatusError) as caught:
        agent.credentials()
    assert caught.value.status == 403
    assert forbidden_body(caught.value)["code"] == "permission_error"
    assert network_guard == []


def test_call_model_denies_without_retry_and_mid_session_change_stops_network(
        tmp_path, monkeypatch, network_guard):
    """Changing cfg to a denied destination mid-session blocks the next call with no retry or I/O."""
    srv = FakeResponses([[say("local ok")], [say("never")]])
    root = make_session(tmp_path / "local", srv.url, model="fake", auth="none")
    agent = Agent(root)
    agent.log_to_stderr = False
    agent.start()
    try:
        assert agent.submit("first") == ("replied", "local ok")
        local_attempts = len([item for item in network_guard if item[0] == "local"])
        assert local_attempts >= 1
        monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, '["openai"]')
        agent.cfg.update({
            "api_base": "https://api.openai.com/v1", "model": "gpt-x",
            "auth": "api_key", "api_key_env": "OPENAI_API_KEY",
        })
        with pytest.raises(ModelError) as caught:
            agent.call_model()
        assert caught.value.status == 403
        assert forbidden_body(caught.value)["code"] == "permission_error"
        assert len(srv.requests) == 1
        external = [item for item in network_guard if item[0] != "local"]
        assert external == []
        assert journal(agent, "model_retry_wait") == []
        assert len(journal(agent, "model_error")) <= 1
    finally:
        agent.cancel()
        srv.close()


@pytest.mark.parametrize("deny_env", [None, "[]", '["chatgpt"]'])
def test_api_key_official_responses_reaches_only_intercepted_boundary(
        tmp_path, monkeypatch, network_guard, deny_env):
    """API-key OpenAI is not chatgpt-denied; absent/empty deny is a no-op and reaches the guarded boundary once."""
    monkeypatch.setenv("TEST_ROUTE_KEY", "fixture-key")
    agent = h.make_agent(tmp_path / "guard", name="guard", auth="api_key",
                         api_key_env="TEST_ROUTE_KEY", model="gpt-x")
    agent.cfg.update({"provider": "openai-responses", "api_base": "https://api.openai.com/v1"})
    if deny_env is None:
        monkeypatch.delenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, raising=False)
    else:
        monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, deny_env)
    before = len(network_guard)
    with pytest.raises(AssertionError, match="NETWORK CALLED"):
        providers._post(agent, "https://api.openai.com/v1/responses",
                        {"Content-Type": "application/json"},
                        {"model": "gpt-x", "input": []}, None)
    assert len(network_guard) == before + 1
    assert network_guard[-1][0] in ("opener", "socket")
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, '["openai"]')
    with pytest.raises(providers.HTTPStatusError) as caught:
        providers._post(agent, "https://api.openai.com/v1/responses",
                        {"Content-Type": "application/json"},
                        {"model": "gpt-x", "input": []}, None)
    assert caught.value.status == 403
    assert len(network_guard) == before + 1
