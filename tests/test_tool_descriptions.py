"""Descriptions are always required on the existing call, independently of optional progress updates."""
from __future__ import annotations

import json
import re

import pytest
from fake_providers import FakeChat
from fakes import (
    BASE_TOOL_SETTINGS,
    FakeResponses,
    call,
    default_tool_names,
    load_runtime,
    make_session,
    say,
)
from test_progress_updates import agent

from freehand.control import doing
from freehand.runtime import filetools, shellenv, todotool
from freehand.runtime.agent import tool_specs


def assert_checkpoint_schema(schema: dict) -> None:
    assert schema["type"] == "object"
    assert schema["required"] == []
    assert schema["additionalProperties"] is False
    properties = schema["properties"]
    assert set(properties) == {"action", "id", "ids", "title", "content", "summary", "keep_recent_turns",
                               "summarize", "fold_users", "drop_cards", "refresh_context", "drop_skills"}
    assert set(properties["action"]["enum"]) == {"add", "update", "merge", "drop", "compact"}
    assert properties["summary"]["type"] == "string"
    assert properties["keep_recent_turns"]["type"] == "integer"
    assert properties["keep_recent_turns"]["minimum"] == 0


def test_tool_protocol_always_requires_description_and_returns_fresh_specs():
    specs = tool_specs("someone")
    params = specs[0]["parameters"]
    assert set(params["properties"]) == {"command", "timeout_s", "description", "cwd"}
    assert params["required"] == ["command", "description"]
    description = params["properties"]["description"]
    assert description["type"] == "string"
    for guidance in ("active voice", "person's language", "Do not echo", "5–10", "pipes", "Discard all local changes"):
        assert guidance in description["description"]
    params["properties"].pop("description")
    params["required"].remove("description")
    assert tool_specs("someone")[0]["parameters"]["required"] == ["command", "description"]


@pytest.mark.parametrize("provider", ["openai-responses", "openai-chat"])
@pytest.mark.parametrize("enabled", [False, True])
def test_descriptions_survive_all_providers_and_progress_toggle_without_extra_requests(tmp_path, provider, enabled):
    args = {"command": "printf actual-output", "description": "检查回归测试"}
    script = {"openai-responses": [[call("bash", 1, **args)], [say("Done")]],
              "openai-chat": [{"tool_calls": [("bash", args)]}, {"content": "Done"}]}[provider]
    srv = {"openai-responses": FakeResponses, "openai-chat": FakeChat}[provider](script * 2)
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
            schema = tool["parameters"]
            assert schema["required"] == ["command", "description"]
            assert schema["properties"]["description"]["type"] == "string"
        assert next(d for k, d in seen if k == "tool_start")["args"] == args
        assert "actual-output" in next(d for k, d in seen if k == "tool_end")["result"]
    finally:
        srv.close()


@pytest.mark.parametrize("provider", ["openai-responses", "openai-chat"])
def test_default_bash_jobs_exposes_optional_background_and_jobs_tool_on_all_providers(tmp_path, provider):
    script = {"openai-responses": [[say("Done")]],
              "openai-chat": [{"content": "Done"}]}[provider]
    srv = {"openai-responses": FakeResponses, "openai-chat": FakeChat}[provider](script)
    try:
        a = agent(tmp_path, srv, provider)
        assert a.submit("hi")[0] == "replied"
        assert [spec.get("function", spec)["name"] for spec in srv.requests[0]["tools"]] == default_tool_names()
        tools = {}
        for spec in srv.requests[0]["tools"]:
            inner = spec.get("function", spec)
            tools[inner["name"]] = (spec, inner)
        command_spec, command = tools["bash"]
        schema = command["parameters"]
        assert schema["type"] == "object" and schema["additionalProperties"] is False
        assert schema["required"] == ["command", "description"]
        assert schema["properties"]["background"]["type"] == "boolean"
        assert "background" not in schema["required"]
        assert "timeout_s" in schema["properties"]
        jobs_spec, jobs = tools["bash_jobs"]
        jobs_schema = jobs["parameters"]
        assert jobs_schema["required"] == ["action"] and jobs_schema["additionalProperties"] is False
        assert set(jobs_schema["properties"]["action"]["enum"]) == {"status", "wait", "tail", "cancel"}
        assert jobs_schema["properties"]["job_ids"]["type"] == "array"
        assert jobs_schema["properties"]["job_ids"]["items"]["type"] == "string"
        assert set(jobs_schema["properties"]["wait_for"]["enum"]) == {"all", "any"}
        assert jobs_schema["properties"]["tail_lines"]["minimum"] == 1
        assert jobs_schema["properties"]["tail_lines"]["maximum"] == 500
        assert "background" not in jobs_schema["properties"]
        checkpoint_spec, checkpoint = tools["checkpoint"]
        assert_checkpoint_schema(checkpoint["parameters"])
        history_spec, history = tools["session_history"]
        lookup = history["parameters"]
        assert lookup["type"] == "object" and lookup["additionalProperties"] is False
        assert lookup["required"] == []
        assert set(lookup["properties"]) == {"query", "msg_id", "job_id", "batch_id", "offset", "window"}
        assert lookup["properties"]["query"]["type"] == "string"
        assert lookup["properties"]["offset"]["minimum"] == 0
        assert lookup["properties"]["window"]["minimum"] == 0
        if provider == "openai-responses":
            for spec in (command_spec, jobs_spec, checkpoint_spec, history_spec, tools["timer"][0],
                         tools["read_file"][0], tools["grep"][0], tools["glob"][0]):
                assert spec.get("strict") is False
    finally:
        srv.close()


@pytest.mark.parametrize("provider", ["openai-responses", "openai-chat"])
def test_disabled_bash_jobs_keeps_canonical_command_schema_on_all_providers(tmp_path, provider):
    script = {"openai-responses": [[say("Done")]],
              "openai-chat": [{"content": "Done"}]}[provider]
    srv = {"openai-responses": FakeResponses, "openai-chat": FakeChat}[provider](script)
    try:
        a = agent(tmp_path, srv, provider, **BASE_TOOL_SETTINGS)
        assert a.tools == tool_specs(a.user, a.command_shell)
        assert a.submit("hi")[0] == "replied"
        specs = srv.requests[0]["tools"]
        assert [tool.get("function", tool)["name"] for tool in specs] == ["bash", "view_image"]
        spec, image_spec = specs
        inner = spec.get("function", spec)
        schema = inner["parameters"]
        canonical = tool_specs(a.user, a.command_shell)[0]
        assert inner["name"] == "bash" and inner["description"] == canonical["description"]
        assert schema == canonical["parameters"]
        assert set(schema["properties"]) == {"command", "timeout_s", "description", "cwd"}
        assert schema["required"] == ["command", "description"]
        assert "background" not in schema["properties"]
        if provider == "openai-responses":
            assert spec["strict"] is False
        image_inner = image_spec.get("function", image_spec)
        image_schema = image_inner["parameters"]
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


@pytest.mark.parametrize("provider", ["openai-responses", "openai-chat"])
def test_todo_default_tool_schema_on_all_providers(tmp_path, provider):
    script = {"openai-responses": [[say("Done")]],
              "openai-chat": [{"content": "Done"}]}[provider]
    srv = {"openai-responses": FakeResponses, "openai-chat": FakeChat}[provider](script)
    try:
        a = agent(tmp_path, srv, provider)
        assert a.cfg["todo_tool"] == {"enabled": True}
        assert a.submit("hi")[0] == "replied"
        specs = srv.requests[0]["tools"]
        assert [spec.get("function", spec)["name"] for spec in specs] == default_tool_names()
        spec = next(spec for spec in specs if spec.get("function", spec)["name"] == "todo")
        inner = spec.get("function", spec)
        schema = inner["parameters"]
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


def test_timer_schema_and_wait_early_return_contract_static_on_all_providers(tmp_path):
    from freehand.runtime import timers as timers_mod

    sub_cfg = {"enabled": True, "default_model": "r",
               "models": {"r": {"provider": "Pi", "model": "test/model"}}}
    for provider in ("openai-responses", "openai-chat"):
        script = {"openai-responses": [[say("Done")]], "openai-chat": [{"content": "Done"}]}[provider]
        srv = {"openai-responses": FakeResponses, "openai-chat": FakeChat}[provider](script)
        try:
            a = agent(tmp_path / provider, srv, provider, subagent=sub_cfg)
            assert a.timer_enabled and a.submit("hi")[0] == "replied"
            specs = srv.requests[0]["tools"]
            tools = {}
            for spec in specs:
                inner = spec.get("function", spec)
                tools[inner["name"]] = (spec, inner)
            outer, timer = tools["timer"]
            schema = timer["parameters"]
            assert schema["type"] == "object" and schema["additionalProperties"] is False
            assert schema["required"] == ["action"]
            props = schema["properties"]
            assert set(props) == {"action", "label", "at", "in_s", "kind", "warn_before_s",
                                  "note", "id", "all", "timeout_s"}
            assert set(props["action"]["enum"]) == {"set", "list", "cancel", "wait"}
            assert props["in_s"]["minimum"] == 1 and props["in_s"]["maximum"] == 604800
            assert props["timeout_s"]["minimum"] == 0 and props["timeout_s"]["maximum"] == 86400
            assert props["label"]["minLength"] == 1 and props["label"]["maxLength"] == 120
            assert props["note"]["maxLength"] == 2000
            assert set(props["kind"]["enum"]) == {"reminder", "deadline"}
            assert props["warn_before_s"]["exclusiveMinimum"] == 0
            assert "reason=followup" in timer["description"] and "reason=timer" in timer["description"]
            assert "followup" in tools["bash_jobs"][1]["description"]
            assert "timer" in tools["bash_jobs"][1]["description"]
            assert "reason=followup" in tools["subagent_jobs"][1]["description"]
            assert "reason=timer" in tools["subagent_jobs"][1]["description"]
            if provider == "openai-responses":
                assert outer.get("strict") is False
            # * Static prompt notes omit dynamic clock values so cross-turn caching stays intact.
            req0 = srv.requests[0]
            if provider == "openai-responses":
                instructions = req0["instructions"]
            else:
                system_parts = [m.get("content") for m in req0.get("messages", [])
                                if m.get("role") in ("system", "developer")]
                instructions = "\n".join(s if isinstance(s, str) else json.dumps(s) for s in system_parts)
            assert a.prompt.count(timers_mod.PROMPT_NOTE) == 1
            assert timers_mod.PROMPT_NOTE in instructions
            assert "YYYY-MM-DD HH:MM:SS" in instructions
            assert "<context>" in instructions
            # * Field types and parameter guidance come from the timer contract, independent of tool_spec output.
            assert props["label"]["type"] == "string" and props["note"]["type"] == "string"
            assert props["at"]["type"] == "string" and props["id"]["type"] == "string"
            assert props["all"]["type"] == "boolean"
            assert props["in_s"]["type"] == "number" and props["warn_before_s"]["type"] == "number"
            assert props["timeout_s"]["type"] == "number"
            assert "description" in props["at"] and "description" in props["warn_before_s"]
        finally:
            srv.close()


def test_timer_prompt_note_and_tool_follow_exact_gating_transitions(tmp_path, monkeypatch):
    from freehand.runtime import timers as timers_mod

    label = "timer-gating-secret-label"
    srv = FakeResponses([[call("timer", 1, action="set", label=label, in_s=600)], [say("one")],
                         [say("two")], [say("three")], [say("four")], [say("five")]])
    try:
        a = agent(tmp_path, srv, "openai-responses", timer_tool={"enabled": True},
                  bash_jobs={"enabled": True, "auto_background": True})
        h = a.h
        assert a.timer_enabled and "timer" in [t["name"] for t in a.tools]
        assert a.prompt.count(timers_mod.PROMPT_NOTE) == 1

        assert a.submit("first turn") == ("replied", "one")
        prompt_enabled = a.prompt
        tid = next(iter(json.loads((h / ".state" / "timers.json").read_text())["timers"]))
        req_t1 = srv.requests[0]
        assert timers_mod.PROMPT_NOTE in req_t1["instructions"]
        assert label not in req_t1["instructions"] and tid not in req_t1["instructions"]
        assert label not in json.dumps(req_t1["tools"]) and tid not in json.dumps(req_t1["tools"])

        # * Config disable removes only the static note without altering the rest of the prompt.
        cfg_p = h / "config.json"
        cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg["timer_tool"] = {"enabled": False}
        cfg_p.write_text(json.dumps(cfg), encoding="utf-8")
        assert a.submit("second turn") == ("replied", "two")
        req_disabled = srv.requests[-1]
        assert timers_mod.PROMPT_NOTE not in req_disabled["instructions"]
        assert "timer" not in [s.get("function", s)["name"] for s in req_disabled["tools"]]
        assert prompt_enabled.replace(timers_mod.PROMPT_NOTE, "") == req_disabled["instructions"]

        # * Vanilla overrides an enabled timer_tool config.
        monkeypatch.setenv(shellenv.ENV_VANILLA, "1")
        assert a.submit("third turn") == ("replied", "three")
        req_vanilla = srv.requests[-1]
        assert "timer" not in [s.get("function", s)["name"] for s in req_vanilla["tools"]]
        assert timers_mod.PROMPT_NOTE not in req_vanilla["instructions"]
        monkeypatch.delenv(shellenv.ENV_VANILLA)

        # * Re-enabling on disk confirms gating is evaluated per turn rather than cached at startup.
        cfg["timer_tool"] = {"enabled": True}
        cfg_p.write_text(json.dumps(cfg), encoding="utf-8")
        assert a.submit("fourth turn") == ("replied", "four")
        req_reenabled = srv.requests[-1]
        assert "timer" in [s.get("function", s)["name"] for s in req_reenabled["tools"]]
        assert timers_mod.PROMPT_NOTE in req_reenabled["instructions"]
        assert label not in req_reenabled["instructions"] and tid not in req_reenabled["instructions"]

        monkeypatch.setenv(shellenv.ENV_DISABLE_TOOLS, "1")
        assert a.submit("fifth turn") == ("replied", "five")
        req_notools = srv.requests[-1]
        assert req_notools["tools"] == [] and timers_mod.PROMPT_NOTE not in req_notools["instructions"]
        monkeypatch.delenv(shellenv.ENV_DISABLE_TOOLS)
    finally:
        srv.close()


@pytest.mark.parametrize("provider", ["openai-responses", "openai-chat"])
def test_subagent_read_only_wire_schema_and_instructions_omit_file_tools(
        tmp_path, monkeypatch, provider):
    """A read_only child keeps file reads but is not offered or instructed to use file-writing tools."""
    monkeypatch.setenv(shellenv.ENV_SUBAGENT_READ_ONLY, "1")
    script = {"openai-responses": [[say("Done")]], "openai-chat": [{"content": "Done"}]}[provider]
    srv = {"openai-responses": FakeResponses, "openai-chat": FakeChat}[provider](script)
    try:
        a = agent(tmp_path / provider, srv, provider, file_tools={"enabled": True})
        assert a.subagent_read_only is True and a.read_only is False
        assert a.submit("hi")[0] == "replied"
        request = srv.requests[0]
        names = {spec.get("function", spec)["name"] for spec in request["tools"]}
        assert {"write_file", "edit_file"}.isdisjoint(names)
        assert {"read_file", "grep", "glob"} <= names
        assert a.command_tool in names and "view_image" in names
        if provider == "openai-responses":
            instructions = request["instructions"]
        else:
            parts = [message.get("content") for message in request.get("messages", [])
                     if message.get("role") in ("system", "developer")]
            instructions = "\n".join(part if isinstance(part, str) else json.dumps(part) for part in parts)
        assert filetools.PROMPT_NOTE not in instructions
        assert "write_file" not in instructions and "edit_file" not in instructions
    finally:
        srv.close()


def test_subagent_read_only_env_is_scoped_to_each_created_agent(tmp_path, monkeypatch):
    """The read_only child policy belongs to one Agent instance and does not alter legacy read_only mode."""
    monkeypatch.setenv(shellenv.ENV_SUBAGENT_READ_ONLY, "1")
    restricted_model = FakeResponses([[say("Done")]])
    try:
        restricted = agent(tmp_path / "restricted", restricted_model, file_tools={"enabled": True})
        assert restricted.subagent_read_only is True and restricted.read_only is False
        assert {"write_file", "edit_file"}.isdisjoint({tool["name"] for tool in restricted.tools})
        assert filetools.PROMPT_NOTE not in restricted.prompt
        monkeypatch.delenv(shellenv.ENV_SUBAGENT_READ_ONLY)
        ordinary_model = FakeResponses([[say("Done")]])
        try:
            ordinary = agent(tmp_path / "ordinary", ordinary_model, file_tools={"enabled": True})
            assert ordinary.subagent_read_only is False and ordinary.read_only is False
            assert {"write_file", "edit_file"} <= {tool["name"] for tool in ordinary.tools}
            assert filetools.PROMPT_NOTE in ordinary.prompt
        finally:
            ordinary_model.close()
    finally:
        restricted_model.close()



@pytest.mark.parametrize("shell", ["bash", "powershell", "cmd"])
@pytest.mark.parametrize("background_capable", [False, True])
def test_cwd_schema_is_optional_string_for_every_shell_and_jobs_mode(shell, background_capable):
    spec = tool_specs("root", shell, background_capable=background_capable)[0]
    schema = spec["parameters"]
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["command", "description"]
    assert schema["properties"]["cwd"]["type"] == "string"


@pytest.mark.parametrize("provider", ["openai-responses", "openai-chat"])
@pytest.mark.parametrize("mode", ["default", "checkpoint-off", "vanilla"])
def test_subagent_include_checkpoints_wire_gating(tmp_path, monkeypatch, provider, mode):
    for key in shellenv.GUARD_ENV:
        monkeypatch.delenv(key, raising=False)
    if mode == "vanilla":
        monkeypatch.setenv(shellenv.ENV_VANILLA, "1")
    extra = {"checkpoint_tool": {"enabled": False}} if mode == "checkpoint-off" else {}
    delegation = {
        "enabled": True,
        "default_model": "alpha",
        "relay_script": str(tmp_path / "relay.ps1"),
        "models": {"alpha": {"provider": "Pi", "model": "pi/model"}},
    }
    script = {"openai-responses": [[say("Done")]], "openai-chat": [{"content": "Done"}]}[provider]
    srv = {"openai-responses": FakeResponses, "openai-chat": FakeChat}[provider](script)
    try:
        a = agent(tmp_path, srv, provider, subagent=delegation, **extra)
        assert a.submit("inspect delegation schema")[0] == "replied"
        wire_tools = {item.get("function", item)["name"]: item.get("function", item)
                      for item in srv.requests[0]["tools"]}
        assert "subagent" in wire_tools
        subagent_params = wire_tools["subagent"]["parameters"]
        assert subagent_params["additionalProperties"] is False
        assert subagent_params["required"] == ["description", "prompt"]
        assert ("checkpoint" in wire_tools) is (mode == "default")
        if mode == "default":
            field = subagent_params["properties"]["include_checkpoints"]
            assert field["type"] == "array"
            assert field["items"]["type"] == "string"
            pattern = field["items"]["pattern"]
            assert re.fullmatch(pattern, "b0123456789")
            assert not re.fullmatch(pattern, "c0123456789")
            assert not re.fullmatch(pattern, "b0123456789ff")
            if provider == "openai-responses":
                assert wire_tools["subagent"]["strict"] is False
        else:
            assert "include_checkpoints" not in subagent_params["properties"]
    finally:
        srv.close()


def _clear_policy_env(monkeypatch):
    for key in shellenv.GUARD_ENV:
        monkeypatch.delenv(key, raising=False)


def _system_text(request):
    parts = [message.get("content") for message in request.get("messages", [])
             if message.get("role") in ("system", "developer")]
    return "\n".join(part if isinstance(part, str) else json.dumps(part) for part in parts)


def _tools_header_names(prompt):
    line = next(line for line in prompt.splitlines() if line.startswith("Tools:"))
    body = line[len("Tools:"):].strip().rstrip(".")
    return {item.strip() for item in body.split(",") if item.strip()}


def _wire_tool_names(request):
    return {spec.get("function", spec)["name"] for spec in request.get("tools") or []}


def test_active_allowed_tools_sanitizes_request_extra_tool_fields(tmp_path, monkeypatch):
    """An active allowlist keeps only canonical allowed schemas and drops legacy tool fields."""
    _clear_policy_env(monkeypatch)
    monkeypatch.setenv(shellenv.ENV_SUBAGENT_ALLOWED_TOOLS, '["read_file", "grep"]')
    stale = {"type": "function", "function": {
        "name": "read_file", "description": "STALE_SCHEMA_DESCRIPTION",
        "parameters": {"type": "object", "properties": {}}}}
    extra_tool = {"type": "function", "function": {
        "name": "write_file", "description": "EXTRA_TOOL_DESCRIPTION",
        "parameters": {"type": "object", "properties": {}}}}
    extra = {
        "tools": [stale, extra_tool],
        "tool_choice": {"type": "function", "function": {"name": "write_file"}},
        "functions": [{"name": "bash", "parameters": {"type": "object"}}],
        "function_call": "auto",
        "temperature": 0.25,
    }
    srv = FakeChat([{"content": "Done"}])
    try:
        a = agent(tmp_path, srv, "openai-chat", request_extra=extra,
                  **{**BASE_TOOL_SETTINGS, "file_tools": {"enabled": True}})
        assert a.submit("inspect") == ("replied", "Done")
        body = srv.requests[0]
        assert body["temperature"] == 0.25
        assert "functions" not in body and "function_call" not in body
        names = _wire_tool_names(body)
        assert "read_file" in names and names <= {"read_file", "grep"}
        canonical = {spec["name"]: spec for spec in a.tools}
        for item in body["tools"]:
            function = item["function"]
            expected = canonical[function["name"]]
            assert function["parameters"] == expected["parameters"]
            assert function["description"] == expected["description"]
            assert function["description"] != "STALE_SCHEMA_DESCRIPTION"
        choice = body.get("tool_choice")
        if isinstance(choice, dict):
            assert choice.get("function", choice).get("name") in {"read_file", "grep"}
        else:
            assert choice in (None, "auto", "none", "required")
        assert "write_file" not in json.dumps(body.get("tool_choice"))
    finally:
        srv.close()


@pytest.mark.parametrize("env", [
    pytest.param({"FREEHAND_SUBAGENT_ALLOWED_TOOLS": "[]"}, id="empty-list"),
    pytest.param({"FREEHAND_SUBAGENT_READ_ONLY": "1",
                  "FREEHAND_SUBAGENT_ALLOWED_TOOLS": '["write_file"]'}, id="mode-intersection"),
    pytest.param({"FREEHAND_SUBAGENT_ALLOWED_TOOLS": "{"}, id="corrupt"),
])
def test_empty_or_corrupt_allowed_tools_send_no_tool_fields(tmp_path, monkeypatch, env):
    """An empty, mode-intersected or corrupt allowlist omits tools and legacy fields entirely."""
    _clear_policy_env(monkeypatch)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    extra = {"tools": [{"type": "function", "function": {"name": "bash"}}], "tool_choice": "auto",
             "functions": [{"name": "bash"}], "function_call": "auto", "temperature": 0.25}
    srv = FakeChat([{"content": "Done"}])
    try:
        a = agent(tmp_path, srv, "openai-chat", request_extra=extra,
                  **{**BASE_TOOL_SETTINGS, "file_tools": {"enabled": True}})
        assert a.submit("inspect") == ("replied", "Done")
        body = srv.requests[0]
        assert a.tools == []
        for key in ("tools", "tool_choice", "functions", "function_call"):
            assert key not in body
        assert body["temperature"] == 0.25
    finally:
        srv.close()


def test_request_extra_tool_fields_stay_unchanged_without_policy(tmp_path, monkeypatch):
    """Without an active allowed_tools profile, configured request_extra overrides stay unchanged."""
    _clear_policy_env(monkeypatch)
    extra = {"tools": [{"type": "function", "function": {"name": "legacy_extra"}}],
             "tool_choice": {"type": "function", "function": {"name": "legacy_extra"}},
             "functions": [{"name": "legacy_fn"}], "function_call": "auto", "temperature": 0.25}
    srv = FakeChat([{"content": "Done"}])
    try:
        a = agent(tmp_path, srv, "openai-chat", request_extra=extra,
                  **{**BASE_TOOL_SETTINGS, "file_tools": {"enabled": True}})
        assert a.submit("inspect") == ("replied", "Done")
        body = srv.requests[0]
        for key, value in extra.items():
            assert body[key] == value
    finally:
        srv.close()


@pytest.mark.parametrize("extra", [
    pytest.param({"tool_choice": "none"}, id="choice-none"),
    pytest.param({"tools": []}, id="empty-tools"),
])
def test_active_allowed_tools_does_not_widen_explicit_request_narrowing(tmp_path, monkeypatch, extra):
    """Explicit request_extra narrowing stays narrowed under an active allowed_tools profile."""
    _clear_policy_env(monkeypatch)
    monkeypatch.setenv(shellenv.ENV_SUBAGENT_ALLOWED_TOOLS, '["read_file", "grep"]')
    srv = FakeChat([{"content": "Done"}])
    try:
        a = agent(tmp_path, srv, "openai-chat", request_extra=extra,
                  **{**BASE_TOOL_SETTINGS, "file_tools": {"enabled": True}})
        assert a.submit("inspect") == ("replied", "Done")
        body = srv.requests[0]
        if "tools" in extra:
            assert not body.get("tools")
        else:
            assert body.get("tool_choice") == "none"
        assert _wire_tool_names(body) <= {"read_file", "grep"}
    finally:
        srv.close()


@pytest.mark.parametrize("allow,config,expected", [
    (["read_file", "grep"], {"file_tools": {"enabled": True}}, {"read_file", "grep"}),
    (["timer"], {"timer_tool": {"enabled": True}}, {"timer"}),
])
def test_tools_header_lists_available_allowed_schemas(tmp_path, monkeypatch, allow, config, expected):
    """The Tools header names the actual available schemas under an active allowlist, never an empty set."""
    _clear_policy_env(monkeypatch)
    monkeypatch.setenv(shellenv.ENV_SUBAGENT_ALLOWED_TOOLS, json.dumps(allow))
    srv = FakeChat([{"content": "Done"}])
    try:
        a = agent(tmp_path, srv, "openai-chat", **{**BASE_TOOL_SETTINGS, **config})
        assert a.submit("inspect") == ("replied", "Done")
        body = srv.requests[0]
        assert _wire_tool_names(body) == expected
        assert _tools_header_names(_system_text(body)) == expected
    finally:
        srv.close()


@pytest.mark.parametrize("case,allow,models_env,config,expect_bash,expect_subagent", [
    ("config-disabled", ["timer", "bash_jobs", "subagent_jobs"], None,
     {"timer_tool": {"enabled": True}}, False, False),
    ("zero-routes", ["timer", "bash_jobs", "subagent_jobs", "subagent"], "[]",
     {"timer_tool": {"enabled": True}, "bash_jobs": {"enabled": True, "auto_background": True},
      "subagent": {"enabled": True, "default_model": "route",
                   "models": {"route": {"provider": "Pi", "model": "pi/model"}}}},
     True, False),
])
def test_timer_note_mentions_only_available_wake_tools(tmp_path, monkeypatch, case, allow, models_env,
                                                      config, expect_bash, expect_subagent):
    """Timer wake names follow actual tool availability, not only the allowlist (R-ACC-11)."""
    _clear_policy_env(monkeypatch)
    monkeypatch.setenv(shellenv.ENV_SUBAGENT_ALLOWED_TOOLS, json.dumps(allow))
    if models_env is not None:
        monkeypatch.setenv(shellenv.ENV_SUBAGENT_ALLOWED_MODELS, models_env)
    if "subagent" in config:
        config = {**config, "subagent": {**config["subagent"],
                                          "relay_script": str(tmp_path / "relay.ps1")}}
    srv = FakeChat([{"content": "Done"}])
    try:
        a = agent(tmp_path, srv, "openai-chat", **{**BASE_TOOL_SETTINGS, **config})
        assert a.submit("inspect") == ("replied", "Done")
        prompt = _system_text(srv.requests[0])
        assert "timer(wait)" in prompt
        assert ("bash_jobs(wait)" in prompt) is expect_bash
        assert ("subagent_jobs(wait)" in prompt) is expect_subagent
        if not expect_bash:
            assert "bash_jobs" not in prompt
        if not expect_subagent:
            assert "subagent_jobs" not in prompt
        if models_env is not None:
            assert "subagent" not in _wire_tool_names(srv.requests[0])
    finally:
        srv.close()
