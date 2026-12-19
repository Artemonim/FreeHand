"""Descriptions are always required on the existing call, independently of optional progress updates."""
from __future__ import annotations

import pytest

from fake_providers import FakeAnthropic, FakeChat, text, tool_use
from fakes import BASE_TOOL_SETTINGS, FakeResponses, call, default_tool_names, say
from test_progress_updates import agent
from freehand.control import doing
from freehand.runtime.agent import tool_specs


def test_tool_protocol_always_requires_description_and_returns_fresh_specs():
    specs = tool_specs("someone")
    params = specs[0]["parameters"]
    assert set(params["properties"]) == {"command", "timeout_s", "description"}
    assert params["required"] == ["command", "description"]
    description = params["properties"]["description"]
    assert description["type"] == "string"
    for guidance in ("active voice", "person's language", "Do not echo", "5–10", "pipes", "Discard all local changes"):
        assert guidance in description["description"]
    params["properties"].pop("description")
    params["required"].remove("description")
    assert tool_specs("someone")[0]["parameters"]["required"] == ["command", "description"]


@pytest.mark.parametrize("provider", ["openai-responses", "openai-chat", "anthropic"])
@pytest.mark.parametrize("enabled", [False, True])
def test_descriptions_survive_all_providers_and_progress_toggle_without_extra_requests(tmp_path, provider, enabled):
    args = {"command": "printf actual-output", "description": "检查回归测试"}
    script = {"openai-responses": [[call("bash", 1, **args)], [say("Done")]],
              "openai-chat": [{"tool_calls": [("bash", args)]}, {"content": "Done"}],
              "anthropic": [[tool_use("bash", 1, **args)], [text("Done")]]}[provider]
    srv = {"openai-responses": FakeResponses, "openai-chat": FakeChat, "anthropic": FakeAnthropic}[provider](script * 2)
    try:
        a = agent(tmp_path, srv, provider, progress_updates=enabled, **BASE_TOOL_SETTINGS)
        seen = []
        a.observer = lambda kind, data: seen.append((kind, data))
        assert a.submit("check") == ("replied", "Done")
        assert len(srv.requests) == 2
        a.cfg["progress_updates"] = not enabled
        a.load_prompt()
        assert a.tools == tool_specs(a.user)
        assert a.submit("check again") == ("replied", "Done")
        assert len(srv.requests) == 4
        for request in srv.requests:
            tool = request["tools"][0]
            tool = tool.get("function", tool)
            schema = tool.get("parameters", tool.get("input_schema"))
            assert schema["required"] == ["command", "description"]
            assert schema["properties"]["description"]["type"] == "string"
        assert next(d for k, d in seen if k == "tool_start")["args"] == args
        assert "actual-output" in next(d for k, d in seen if k == "tool_end")["result"]
    finally:
        srv.close()


@pytest.mark.parametrize("provider", ["openai-responses", "openai-chat", "anthropic"])
def test_default_bash_jobs_exposes_optional_background_and_jobs_tool_on_all_providers(tmp_path, provider):
    script = {"openai-responses": [[say("Done")]],
              "openai-chat": [{"content": "Done"}],
              "anthropic": [[text("Done")]]}[provider]
    srv = {"openai-responses": FakeResponses, "openai-chat": FakeChat, "anthropic": FakeAnthropic}[provider](script)
    try:
        a = agent(tmp_path, srv, provider)
        assert a.submit("hi")[0] == "replied"
        assert [spec.get("function", spec)["name"] for spec in srv.requests[0]["tools"]] == default_tool_names()
        tools = {}
        for spec in srv.requests[0]["tools"]:
            inner = spec.get("function", spec)
            tools[inner["name"]] = (spec, inner)
        command_spec, command = tools["bash"]
        schema = command.get("parameters", command.get("input_schema"))
        assert schema["type"] == "object" and schema["additionalProperties"] is False
        assert schema["required"] == ["command", "description"]
        assert schema["properties"]["background"]["type"] == "boolean"
        assert "background" not in schema["required"]
        assert "timeout_s" in schema["properties"]
        jobs_spec, jobs = tools["bash_jobs"]
        jobs_schema = jobs.get("parameters", jobs.get("input_schema"))
        assert jobs_schema["required"] == ["action"] and jobs_schema["additionalProperties"] is False
        assert set(jobs_schema["properties"]["action"]["enum"]) == {"status", "wait", "tail", "cancel"}
        assert jobs_schema["properties"]["job_ids"]["type"] == "array"
        assert jobs_schema["properties"]["job_ids"]["items"]["type"] == "string"
        assert set(jobs_schema["properties"]["wait_for"]["enum"]) == {"all", "any"}
        assert jobs_schema["properties"]["tail_lines"]["minimum"] == 1
        assert jobs_schema["properties"]["tail_lines"]["maximum"] == 500
        assert "background" not in jobs_schema["properties"]
        if provider == "openai-responses":
            assert command_spec.get("strict") is False and jobs_spec.get("strict") is False
    finally:
        srv.close()


@pytest.mark.parametrize("provider", ["openai-responses", "openai-chat", "anthropic"])
def test_disabled_bash_jobs_keeps_canonical_command_schema_on_all_providers(tmp_path, provider):
    script = {"openai-responses": [[say("Done")]],
              "openai-chat": [{"content": "Done"}],
              "anthropic": [[text("Done")]]}[provider]
    srv = {"openai-responses": FakeResponses, "openai-chat": FakeChat, "anthropic": FakeAnthropic}[provider](script)
    try:
        a = agent(tmp_path, srv, provider, **BASE_TOOL_SETTINGS)
        assert a.tools == tool_specs(a.user, a.command_shell)
        assert a.submit("hi")[0] == "replied"
        specs = srv.requests[0]["tools"]
        assert [tool.get("function", tool)["name"] for tool in specs] == ["bash", "view_image"]
        spec, image_spec = specs
        inner = spec.get("function", spec)
        schema = inner.get("parameters", inner.get("input_schema"))
        canonical = tool_specs(a.user, a.command_shell)[0]
        assert inner["name"] == "bash" and inner["description"] == canonical["description"]
        assert schema == canonical["parameters"]
        assert set(schema["properties"]) == {"command", "timeout_s", "description"}
        assert schema["required"] == ["command", "description"]
        assert "background" not in schema["properties"]
        if provider == "openai-responses":
            assert "strict" not in spec
        image_inner = image_spec.get("function", image_spec)
        image_schema = image_inner.get("parameters", image_inner.get("input_schema"))
        assert image_inner["name"] == "view_image"
        assert image_schema == tool_specs(a.user, a.command_shell)[1]["parameters"]
        assert image_schema["type"] == "object" and image_schema["additionalProperties"] is False
        assert set(image_schema["properties"]) == {"path"}
        assert image_schema["properties"]["path"]["type"] == "string"
        assert image_schema["required"] == ["path"]
        assert "max_width" not in image_schema["properties"]
    finally:
        srv.close()


def test_activity_prefers_a_bounded_plain_text_description_and_keeps_command_fallback():
    event = {"type": "tool_start", "name": "bash", "args": {"command": "  pytest -q\nmore"}}
    assert doing(event, None) == {"kind": "command", "text": "pytest -q"}
    for value in (None, {}, 5, "  "):
        event["args"]["description"] = value
        assert doing(event, None)["text"] == "pytest -q"
    event["args"]["description"] = "  检查\n 回归测试 "
    assert doing(event, None)["text"] == "检查 回归测试"
    event["args"]["description"] = "x" * 500
    assert len(doing(event, None)["text"]) == 120
