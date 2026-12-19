"""Descriptions are always required on the existing call, independently of optional progress updates."""
from __future__ import annotations

import json

import pytest

from fake_providers import FakeAnthropic, FakeChat, text, tool_use
from fakes import (BASE_TOOL_SETTINGS, FakeResponses, call, default_tool_names, load_runtime, make_session, say)
from test_progress_updates import agent
from freehand.control import doing
from freehand.runtime import shellenv, todotool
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


def prompt_plan(prompt):
    """Parse the single plan JSON record that closes the system prompt."""
    assert prompt.count(todotool.PROMPT_NOTE) == 1
    suffix = prompt.split(todotool.PROMPT_NOTE, 1)[1]
    start = len(suffix) - len(suffix.lstrip())
    plan, end = json.JSONDecoder().raw_decode(suffix, start)
    assert not suffix[end:].strip()
    return plan


def decoded_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from decoded_strings(key)
            yield from decoded_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from decoded_strings(item)


def transcript_strings(root):
    """Decoded transcript text fields; raw JSON escaping would hide embedded newlines."""
    data = json.loads((root / "transcript.json").read_text(encoding="utf-8"))
    return list(decoded_strings(data))


@pytest.mark.parametrize("provider", ["openai-responses", "openai-chat", "anthropic"])
def test_todo_default_tool_schema_on_all_providers(tmp_path, provider):
    script = {"openai-responses": [[say("Done")]],
              "openai-chat": [{"content": "Done"}],
              "anthropic": [[text("Done")]]}[provider]
    srv = {"openai-responses": FakeResponses, "openai-chat": FakeChat, "anthropic": FakeAnthropic}[provider](script)
    try:
        a = agent(tmp_path, srv, provider)
        assert a.cfg["todo_tool"] == {"enabled": True}
        assert a.submit("hi")[0] == "replied"
        specs = srv.requests[0]["tools"]
        assert [spec.get("function", spec)["name"] for spec in specs] == default_tool_names()
        spec = next(spec for spec in specs if spec.get("function", spec)["name"] == "todo")
        inner = spec.get("function", spec)
        schema = inner.get("parameters", inner.get("input_schema"))
        assert schema["type"] == "object" and schema["additionalProperties"] is False
        assert schema["required"] == ["action"]
        assert set(schema["properties"]) == {"action", "todos"}
        assert set(schema["properties"]["action"]["enum"]) == {"read", "list", "replace", "upsert", "clear"}
        todos = schema["properties"]["todos"]
        assert todos["type"] == "array" and todos["minItems"] == 1 and todos["maxItems"] == 32
        item = todos["items"]
        assert item["type"] == "object" and item["additionalProperties"] is False
        assert set(item["required"]) == {"id", "title", "status"}
        assert set(item["properties"]) == {"id", "title", "status", "note", "blocked_reason"}
        assert set(item["properties"]["status"]["enum"]) == {"pending", "in_progress", "completed", "blocked"}
        for field in ("id", "title", "note", "blocked_reason"):
            prop = item["properties"][field]
            assert prop["type"] == "string" and isinstance(prop["maxLength"], int) and prop["maxLength"] >= 1
        assert item["properties"]["id"]["minLength"] == 1
        assert item["properties"]["title"]["minLength"] == 1
        assert "note" not in item["required"] and "blocked_reason" not in item["required"]
        if provider == "openai-responses":
            assert spec.get("strict") is False
    finally:
        srv.close()


def test_todo_prompt_note_is_single_bounded_snapshot_at_end_of_system_prompt(tmp_path, monkeypatch):
    plan = [{"id": "a", "title": "First task", "status": "in_progress"},
            {"id": "b", "title": "Second task", "status": "pending", "note": "details"}]
    second = [{"id": "c", "title": "Replacement task", "status": "blocked", "blocked_reason": "waiting"}]
    third = [{"id": "d", "title": "Toggled task", "status": "pending"}]
    srv = FakeResponses([[say(f"reply {index}")] for index in range(7)])
    try:
        h = make_session(tmp_path, srv.url, status_line=False)
        todotool.run(h, {"action": "replace", "todos": plan})
        mod = load_runtime(h)
        a = mod.Agent(h)
        a.log_to_stderr = False
        a.start()
        a.credentials = lambda force_refresh=False: ("test-key", "api_key")
        assert a.prompt.count(todotool.PROMPT_NOTE) == 1
        assert a.submit("first")[0] == "replied"
        first = srv.requests[0]["instructions"]
        assert prompt_plan(first) == plan
        a.load_prompt()
        a.load_prompt()
        assert a.prompt.count(todotool.PROMPT_NOTE) == 1
        assert a.submit("second")[0] == "replied"
        assert prompt_plan(srv.requests[1]["instructions"]) == plan
        todotool.run(h, {"action": "replace", "todos": second})
        assert a.submit("third")[0] == "replied"
        replaced = srv.requests[2]["instructions"]
        assert prompt_plan(replaced) == second and "First task" not in replaced
        todotool.run(h, {"action": "clear"})
        assert a.submit("fourth")[0] == "replied"
        cleared = srv.requests[3]["instructions"]
        assert todotool.PROMPT_NOTE not in cleared and "Replacement task" not in cleared
        todotool.run(h, {"action": "replace", "todos": third})
        config_path = h / "config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["todo_tool"] = {"enabled": False}
        config_path.write_text(json.dumps(config), encoding="utf-8")
        assert a.submit("fifth")[0] == "replied"
        disabled = srv.requests[4]
        assert "todo" not in [tool.get("function", tool)["name"] for tool in disabled["tools"]]
        assert todotool.PROMPT_NOTE not in disabled["instructions"] and "Toggled task" not in disabled["instructions"]
        config.pop("todo_tool")
        config_path.write_text(json.dumps(config), encoding="utf-8")
        monkeypatch.setenv(shellenv.ENV_VANILLA, "1")
        assert a.submit("sixth")[0] == "replied"
        vanilla = srv.requests[5]
        assert "todo" not in [tool.get("function", tool)["name"] for tool in vanilla["tools"]]
        assert todotool.PROMPT_NOTE not in vanilla["instructions"]
        monkeypatch.delenv(shellenv.ENV_VANILLA)
        monkeypatch.setenv(shellenv.ENV_DISABLE_TOOLS, "1")
        assert a.submit("seventh")[0] == "replied"
        no_tools = srv.requests[6]
        assert no_tools["tools"] == [] and todotool.PROMPT_NOTE not in no_tools["instructions"]
    finally:
        srv.close()
    stored = transcript_strings(h)
    assert all(todotool.PROMPT_NOTE not in value for value in stored)
    for title in ("First task", "Replacement task", "Toggled task"):
        assert all(title not in value for value in stored)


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
