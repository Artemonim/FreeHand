"""Automatic session titles: one narrow plain-text call that leaves the conversation and settings untouched."""
from __future__ import annotations

import json

import pytest

import test_server as api
from fake_providers import FakeChat
from fakes import FakeResponses, say
from freehand import session
from freehand.runtime import bash_jobs, checkpointtool, filetools, progress, providers
from freehand.runtime.agent import Agent
from repl_driver import wait_until
from test_provider_http import route_https_to_loopback

client = api.client
SHELL_TOOLS = {"bash", "powershell", "pwsh", "cmd"}
# * Captured before the autouse home fixture silences titles: the default-path test restores the real switch.
REAL_AUTO_TITLES = session.auto_titles


def chat_session(tmp_path, srv, **config):
    """A real interactive session with one ordinary completed exchange on the fake Chat server."""
    cfg = {"provider": providers.CHAT, "api_base": srv.url, "model": "model-a", "auth": "none",
           "api_key_env": None}
    cfg.update(config)
    d = session.create(tmp_path, interactive=True, overrides=cfg)
    agent = Agent(d)
    agent.log_to_stderr = False
    assert agent.submit("Please look at the failing build.") == ("replied", "The ordinary answer.")
    return d


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT])
def test_automatic_title_call_has_no_tools_and_leaves_the_ordinary_agent_unchanged(
        client, tmp_path, monkeypatch, provider):
    monkeypatch.setattr(session, "auto_titles", REAL_AUTO_TITLES)
    if provider == providers.RESPONSES:
        srv = FakeResponses([[say("The ordinary answer.")], [say("A useful title")], [say("The follow-up.")]])
    else:
        srv = FakeChat([{"content": "The ordinary answer."}, {"content": "A useful title"},
                        {"content": "The follow-up."}])
    try:
        session.save_setting("provider", provider)
        session.save_setting("model", "fixture-model")
        session.save_setting("api_base", srv.url)
        session.save_setting("progress_updates", True)
        session.set_trust(tmp_path, True)
        status, made = client.request("/api/sessions", {})
        assert status == 200, made
        sid = made["id"]
        directory = session.sessions_dir() / sid
        at = f"/api/sessions/{sid}"
        settings_before = session.settings_path().read_bytes()
        config_before = (directory / "config.json").read_bytes()
        seen: list[dict] = []
        client.events(sid, seen)
        assert client.request(at + "/message", {"text": "how do I find which commit made the tests slow?"}) == (
            200, {"result": "started"})
        wait_until(lambda: any(e["type"] == "title" for e in seen), what="the automatic title")
        wait_until(lambda: sum(e["type"] == "idle" for e in seen) == 1, what="the first turn")
        assert next(e for e in seen if e["type"] == "title")["title"] == "A useful title"
        assert json.loads((directory / "session.json").read_text(encoding="utf-8"))["title"] == "A useful title"
        client.request(at + "/message", {"text": "and then?"})
        wait_until(lambda: sum(e["type"] == "idle" for e in seen) == 2, what="the second turn")
        assert len(srv.requests) == 3
        first, title_request, third = srv.requests
        if provider == providers.RESPONSES:
            assert not title_request.get("tools")
            assert "parallel_tool_calls" not in title_request
            assert "tool_choice" not in title_request
            names = [tool.get("name") for tool in first["tools"]]
            assert "view_image" in names and SHELL_TOOLS & set(names)
            for note in (progress.PROMPT, filetools.PROMPT_NOTE, checkpointtool.PROMPT_NOTE,
                         bash_jobs.prompt_note(True)):
                assert note in first["instructions"]
            assert first["parallel_tool_calls"] is True
            assert third["tools"] == first["tools"]
            assert third["instructions"] == first["instructions"]
            assert third["model"] == first["model"]
            assert third["parallel_tool_calls"] is True
        else:
            assert len(title_request["messages"]) == 2
            assert title_request["messages"][0] == {"role": "system", "content": session.TITLE_PROMPT}
            assert title_request["messages"][1]["role"] == "user"
            assert [m for m in title_request["messages"] if m.get("role") == "system"] == [
                {"role": "system", "content": session.TITLE_PROMPT}]
            for key in ("tools", "tool_choice", "functions", "function_call"):
                assert key not in title_request
            serialized = json.dumps(title_request)
            assert "view_image" not in serialized and "write_file" not in serialized
            assert first["messages"][0]["role"] == "system"
            assert first["messages"][0]["content"] != session.TITLE_PROMPT
            for note in (progress.PROMPT, filetools.PROMPT_NOTE, checkpointtool.PROMPT_NOTE,
                         bash_jobs.prompt_note(True)):
                assert note in first["messages"][0]["content"]
            names = [tool["function"]["name"] for tool in first["tools"]]
            assert "view_image" in names and SHELL_TOOLS & set(names)
            assert third["tools"] == first["tools"]
            assert third["messages"][0] == first["messages"][0]
            assert third["model"] == first["model"]
        assert session.settings_path().read_bytes() == settings_before
        assert (directory / "config.json").read_bytes() == config_before
    finally:
        srv.close()


def test_auto_title_filters_conflicting_request_extra_but_keeps_routing_and_generation(tmp_path):
    injected_tools = [{"type": "function", "function": {
        "name": "TITLE_INJECTION_TOOL", "description": "Injected tool",
        "parameters": {"type": "object", "properties": {}}}}]
    request_extra = {
        "model": "model-b",
        "provider": {"only": ["deepseek"], "allow_fallbacks": False},
        "service_tier": "flex",
        "reasoning": {"effort": "low"},
        "temperature": 0.2,
        "top_p": 0.9,
        "seed": 1337,
        "max_completion_tokens": 64,
        "stream": True,
        "stream_options": {"include_usage": False},
        "tools": injected_tools,
        "tool_choice": {"type": "function", "function": {"name": "TITLE_INJECTION_CHOICE"}},
        "functions": [{"name": "TITLE_INJECTION_FUNCTIONS"}],
        "function_call": {"name": "TITLE_INJECTION_FUNCTION_CALL"},
        "messages": [{"role": "system", "content": "TITLE_INJECTION_MESSAGES"}],
        "instructions": "TITLE_INJECTION_INSTRUCTIONS",
        "system": "TITLE_INJECTION_SYSTEM",
        "input": [{"role": "user", "content": "TITLE_INJECTION_INPUT"}],
    }
    srv = FakeChat([{"content": "The ordinary answer."}, {"content": "A useful title"}])
    try:
        d = chat_session(tmp_path, srv, stream=False, request_extra=request_extra)
        config_before = (d / "config.json").read_bytes()
        settings_before = session.read_settings()
        assert session.auto_title(d) == "A useful title"
        assert len(srv.requests) == 2
        ordinary, title = srv.requests
        assert ordinary["model"] == "model-b" and ordinary["tools"] == injected_tools
        assert title["model"] == "model-b"
        assert title["provider"] == {"only": ["deepseek"], "allow_fallbacks": False}
        assert title["service_tier"] == "flex"
        assert title["reasoning"] == {"effort": "low"}
        assert title["temperature"] == 0.2 and title["top_p"] == 0.9 and title["seed"] == 1337
        assert title["max_completion_tokens"] == 64
        assert title["stream"] is True and title["stream_options"] == {"include_usage": False}
        for key in ("tools", "tool_choice", "functions", "function_call", "instructions", "system", "input"):
            assert key not in title
        assert len(title["messages"]) == 2
        assert title["messages"][0] == {"role": "system", "content": session.TITLE_PROMPT}
        assert title["messages"][1]["role"] == "user"
        assert "TITLE_INJECTION_" not in json.dumps(title)
        assert (d / "config.json").read_bytes() == config_before
        assert session.read_settings() == settings_before
        assert json.loads((d / "session.json").read_text(encoding="utf-8"))["title"] == "A useful title"
    finally:
        srv.close()


def test_kimi_auto_title_keeps_mandatory_thinking_and_isolates_routing(tmp_path, monkeypatch):
    srv = FakeChat([{"content": "The ordinary answer."}, {"content": "A useful title"}])
    route_https_to_loopback(srv, monkeypatch, host="api.kimi.ai")
    monkeypatch.setenv("KIMI_CODE_API_KEY", "sk-kimi-auto-title-fixture")
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-moonshot-never-sent")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    request_extra = {
        "enable_thinking": False,
        "thinking": {"type": "disabled"},
        "reasoning_effort": "none",
        "temperature": 0.1,
        "tools": [{"type": "function", "function": {
            "name": "TITLE_INJECTION_TOOL", "description": "Injected tool",
            "parameters": {"type": "object", "properties": {}}}}],
        "tool_choice": "TITLE_INJECTION_CHOICE",
        "functions": [{"name": "TITLE_INJECTION_FUNCTIONS"}],
        "function_call": {"name": "TITLE_INJECTION_FUNCTION_CALL"},
        "messages": [{"role": "system", "content": "TITLE_INJECTION_MESSAGES"}],
        "instructions": "TITLE_INJECTION_INSTRUCTIONS",
        "system": "TITLE_INJECTION_SYSTEM",
        "input": [{"role": "user", "content": "TITLE_INJECTION_INPUT"}],
    }
    try:
        d = chat_session(tmp_path, srv, api_base=providers.KIMI_BASE, model="k3.1-pro", auth="api_key",
                         api_key_env="KIMI_CODE_API_KEY", request_extra=request_extra)
        config_before = (d / "config.json").read_bytes()
        assert session.auto_title(d) == "A useful title"
        assert len(srv.requests) == 2
        assert srv.paths == ["/coding/v1/chat/completions"] * 2
        assert all(header["authorization"] == "Bearer sk-kimi-auto-title-fixture" for header in srv.headers)
        assert "sk-moonshot-never-sent" not in json.dumps(srv.headers)
        _, title = srv.requests
        assert title["model"] == "k3.1-pro"
        assert title["thinking"] == {"type": "enabled"}
        assert "enable_thinking" not in title
        assert title["reasoning_effort"] in ("low", "high", "max")
        assert title["temperature"] == 0.1
        for key in ("tools", "tool_choice", "functions", "function_call", "instructions", "system", "input"):
            assert key not in title
        assert len(title["messages"]) == 2
        assert title["messages"][0] == {"role": "system", "content": session.TITLE_PROMPT}
        assert title["messages"][1]["role"] == "user"
        assert "TITLE_INJECTION_" not in json.dumps(title)
        assert (d / "config.json").read_bytes() == config_before
        assert json.loads((d / "session.json").read_text(encoding="utf-8"))["title"] == "A useful title"
    finally:
        srv.close()


@pytest.mark.parametrize("problem", ["wrong_model_override", "foreign_key_env", "missing_key"])
def test_kimi_auto_title_refuses_invalid_override_or_key_before_sending(tmp_path, monkeypatch, problem):
    srv = FakeChat([{"content": "The ordinary answer."}])
    route_https_to_loopback(srv, monkeypatch, host="api.kimi.ai")
    monkeypatch.setenv("KIMI_CODE_API_KEY", "sk-kimi-auto-title-fixture")
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-moonshot-never-sent")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    try:
        d = chat_session(tmp_path, srv, api_base=providers.KIMI_BASE, model="k3.1-pro", auth="api_key",
                         api_key_env="KIMI_CODE_API_KEY")
        assert len(srv.requests) == 1
        cfg_path = d / "config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        if problem == "wrong_model_override":
            cfg["request_extra"] = {"model": "kimi-k3.1-pro"}
        elif problem == "foreign_key_env":
            cfg["api_key_env"] = "MOONSHOT_API_KEY"
            monkeypatch.delenv("KIMI_CODE_API_KEY", raising=False)
        else:
            monkeypatch.delenv("KIMI_CODE_API_KEY", raising=False)
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        config_before = cfg_path.read_bytes()
        session_before = (d / "session.json").read_bytes()
        assert session.auto_title(d) is None
        assert len(srv.requests) == 1
        assert cfg_path.read_bytes() == config_before
        assert (d / "session.json").read_bytes() == session_before
        assert "title" not in json.loads(session_before.decode("utf-8"))
    finally:
        srv.close()


@pytest.mark.parametrize("bad_extra", [[], "model=model-b", 7], ids=["list", "string", "number"])
def test_non_object_request_extra_makes_no_title_request(tmp_path, bad_extra):
    srv = FakeChat([{"content": "The ordinary answer."}])
    try:
        d = chat_session(tmp_path, srv)
        cfg_path = d / "config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["request_extra"] = bad_extra
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        config_before = cfg_path.read_bytes()
        session_before = (d / "session.json").read_bytes()
        assert session.auto_title(d) is None
        assert len(srv.requests) == 1
        assert cfg_path.read_bytes() == config_before
        assert (d / "session.json").read_bytes() == session_before
    finally:
        srv.close()


def test_auto_title_does_not_name_a_session_from_a_tool_call_response(tmp_path):
    srv = FakeChat([{"content": "The ordinary answer."},
                    {"content": "TITLE FROM TOOL CALL", "tool_calls": [("todo", {"action": "status"})]}])
    try:
        d = chat_session(tmp_path, srv)
        session_before = (d / "session.json").read_bytes()
        assert session.auto_title(d) is None
        assert len(srv.requests) == 2
        assert (d / "session.json").read_bytes() == session_before
        assert "title" not in json.loads(session_before.decode("utf-8"))
    finally:
        srv.close()
