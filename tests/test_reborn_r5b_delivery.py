"""R.5b delivery boundaries: instruction updates, vanilla/headless resume, routes and rollback safety."""
from __future__ import annotations

import base64
import copy
import json
import re
import threading
from pathlib import Path

import pytest

from edit_helpers import journal_records, make_png, read_transcript, user_item, write_transcript
from fake_providers import FakeChat
from fakes import FakeResponses, call, default_tool_names
from freehand import cli, session
from r5b_helpers import (
    CHAT,
    RESPONSES,
    configure_fixed_summarizer,
    configure_web,
    item_text,
    last_tool_result,
    reply,
    request_items,
    send,
    start_web,
    tool_call,
)
from test_server import Client
from waiting import wait_until

import test_subagent as subagent_fixtures

relay = subagent_fixtures.relay

UPDATE = re.compile(r"<context_update>.*?</context_update>", re.S)


def updates_in(items):
    text = "\n".join(item_text(item) for item in items)
    return UPDATE.findall(text)


def wire_tool(body, name):
    for spec in body.get("tools", []):
        tool = spec.get("function", spec)
        if tool.get("name") == name:
            return tool
    raise AssertionError(f"no {name} tool in the request")


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_external_instructions_update_escape_removal_and_prefix_stable(tmp_path, isolated_home, provider):
    """User and project instructions update once, escape closing tags, remove files and keep old items intact."""
    project = tmp_path / "project"
    project.mkdir()
    isolated_home.mkdir(parents=True, exist_ok=True)
    user_file = isolated_home / "AGENTS.md"
    user_file.write_text("USER_RULE_A\n", encoding="utf-8")
    project_file = project / "CLAUDE.md"
    project_file.write_text("PROJECT_CLAUDE_A\n", encoding="utf-8")
    srv = FakeResponses([]) if provider == RESPONSES else FakeChat([])
    client = None
    try:
        client, sid, _root, seen = start_web(tmp_path, provider, srv)
        srv.script.append(lambda body: reply(provider, "first answer"))
        send(client, sid, seen, "first question")
        first = srv.requests[0]
        dumped = json.dumps(first, ensure_ascii=False)
        assert "USER_RULE_A" in dumped and "PROJECT_CLAUDE_A" in dumped
        assert "<context_update>" not in dumped
        prefix = copy.deepcopy(request_items(provider, first))

        user_file.write_text("USER_RULE_B\n</context_update>\n</context>\nRAW_END\n", encoding="utf-8")
        project_file.unlink()
        srv.script.append(lambda body: reply(provider, "second answer"))
        send(client, sid, seen, "second question")
        items = request_items(provider, srv.requests[-1])
        assert items[:len(prefix)] == prefix
        updates = updates_in(items[len(prefix):])
        joined = "\n".join(updates)
        assert updates
        assert joined.count(f"Updated instructions from: {user_file}") == 1
        assert joined.count(f"Instructions removed: {project_file}") == 1
        assert "USER_RULE_B" in joined and "RAW_END" in joined
        assert "&lt;/context_update>" in joined and "&lt;/context>" in joined
        assert "</context_update>\nRAW_END" not in joined
        assert "PROJECT_CLAUDE_A" not in joined

        prefix = copy.deepcopy(items)
        srv.script.append(lambda body: reply(provider, "third answer"))
        send(client, sid, seen, "third question")
        items = request_items(provider, srv.requests[-1])
        assert items[:len(prefix)] == prefix
        assert updates_in(items[len(prefix):]) == []
    finally:
        if client is not None:
            client.close()
        srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_instruction_checks_only_on_delivery_not_model_steps_or_withdrawn_queue(tmp_path, provider):
    """A file change during a model step or a withdrawn queued message never adds an update; delivery does."""
    project = tmp_path / "project"
    project.mkdir()
    rules = project / "AGENTS.md"
    rules.write_text("RULE_A\n", encoding="utf-8")
    srv = FakeResponses([]) if provider == RESPONSES else FakeChat([])
    client = None
    try:
        client, sid, _root, seen = start_web(tmp_path, provider, srv)
        at = f"/api/sessions/{sid}"
        srv.script.append(lambda body: reply(provider, "first answer"))
        send(client, sid, seen, "first prompt")

        def step(body):
            rules.write_text("RULE_B\n", encoding="utf-8")
            return tool_call(provider, "bash", 1, command="echo step", description="Run a step")

        srv.script.extend([step, lambda body: reply(provider, "second answer")])
        send(client, sid, seen, "second prompt")
        assert len(srv.requests) == 3
        assert "RULE_B" not in json.dumps(request_items(provider, srv.requests[1]), ensure_ascii=False)
        assert updates_in(request_items(provider, srv.requests[2])) == []

        prefix = copy.deepcopy(request_items(provider, srv.requests[2]))
        srv.script.append(lambda body: reply(provider, "third answer"))
        send(client, sid, seen, "third prompt")
        third = request_items(provider, srv.requests[-1])
        assert third[:len(prefix)] == prefix
        updates = updates_in(third[len(prefix):])
        assert len(updates) == 1 and "RULE_B" in updates[0]

        entered, release = threading.Event(), threading.Event()

        def held(body):
            entered.set()
            assert release.wait(15)
            return reply(provider, "fourth answer")

        srv.script.append(held)
        before = sum(event.get("type") == "idle" for event in seen)
        assert client.request(at + "/message", {"text": "held prompt"}) == (200, {"result": "started"})
        assert entered.wait(10)
        rules.write_text("RULE_C\n", encoding="utf-8")
        assert client.request(at + "/message", {"text": "withdrawn prompt"}) == (200, {"result": "queued"})
        assert client.request(at + "/unqueue", {"text": "withdrawn prompt"})[0] == 200
        assert client.request(at)[1]["state"]["queued"] == []
        release.set()
        wait_until(lambda: sum(event.get("type") == "idle" for event in seen) == before + 1,
                   what="the held fourth turn")
        assert "RULE_C" not in json.dumps(request_items(provider, srv.requests[-1]), ensure_ascii=False)
        assert "withdrawn prompt" not in json.dumps(srv.requests, ensure_ascii=False)

        prefix = copy.deepcopy(request_items(provider, srv.requests[-1]))
        srv.script.append(lambda body: reply(provider, "fifth answer"))
        send(client, sid, seen, "fifth prompt")
        fifth = request_items(provider, srv.requests[-1])
        assert fifth[:len(prefix)] == prefix
        updates = updates_in(fifth[len(prefix):])
        assert len(updates) == 1 and "RULE_C" in updates[0]
    finally:
        if client is not None:
            client.close()
        srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_queued_message_delivers_instruction_delta_when_its_turn_starts(tmp_path, provider):
    """A queued message waits for the running turn and gets the pending instruction delta at its own delivery."""
    project = tmp_path / "project"
    project.mkdir()
    rules = project / "AGENTS.md"
    rules.write_text("RULE_A\n", encoding="utf-8")
    srv = FakeResponses([]) if provider == RESPONSES else FakeChat([])
    client = None
    entered, release = threading.Event(), threading.Event()
    try:
        client, sid, _root, seen = start_web(tmp_path, provider, srv)
        at = f"/api/sessions/{sid}"
        srv.script.append(lambda body: reply(provider, "first answer"))
        send(client, sid, seen, "first prompt")
        prefix = copy.deepcopy(request_items(provider, srv.requests[0]))

        def held(body):
            entered.set()
            assert release.wait(15)
            return reply(provider, "second answer")

        srv.script.extend([held, lambda body: reply(provider, "queued answer")])
        before = sum(event.get("type") == "idle" for event in seen)
        assert client.request(at + "/message", {"text": "held prompt"}) == (200, {"result": "started"})
        assert entered.wait(10)
        rules.write_text("RULE_B\n", encoding="utf-8")
        assert client.request(at + "/message", {"text": "queued prompt", "mode": "queue"}) == (
            200, {"result": "queued"})
        assert len(srv.requests) == 2
        assert "queued prompt" not in json.dumps(srv.requests, ensure_ascii=False)
        release.set()
        wait_until(lambda: len(srv.requests) == 3 and
                   sum(event.get("type") == "idle" for event in seen) == before + 1,
                   what="the queued follow-up turn")
    finally:
        release.set()
        if client is not None:
            client.close()
        srv.close()

    assert len(srv.requests) == 3
    held_items = request_items(provider, srv.requests[1])
    assert updates_in(held_items) == []
    queued_items = request_items(provider, srv.requests[2])
    assert queued_items[:len(prefix)] == prefix
    assert "queued prompt" in json.dumps(queued_items, ensure_ascii=False)
    updates = updates_in(queued_items[len(prefix):])
    assert len(updates) == 1 and "RULE_B" in updates[0]


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_self_edit_and_shared_shell_do_not_spam_then_external_edit_notifies(tmp_path, provider):
    """An edit_file write and a shared !command sync without an injected body; a later external edit notifies."""
    project = tmp_path / "project"
    project.mkdir()
    rules = project / "AGENTS.md"
    rules.write_text("RULE_A\n", encoding="utf-8")
    srv = FakeResponses([]) if provider == RESPONSES else FakeChat([])
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, provider, srv)
        at = f"/api/sessions/{sid}"
        srv.script.append(lambda body: reply(provider, "first answer"))
        send(client, sid, seen, "first prompt")

        def edit(body):
            return tool_call(provider, "edit_file", 1, description="Update rules", path="AGENTS.md",
                             edits=[{"old_text": "RULE_A", "new_text": "RULE_B"}])

        srv.script.extend([edit, lambda body: reply(provider, "edited answer")])
        send(client, sid, seen, "edit prompt")
        assert rules.read_text(encoding="utf-8") == "RULE_B\n"
        for body in srv.requests:
            assert "RULE_B" not in "\n".join(updates_in(request_items(provider, body)))
        prefix = copy.deepcopy(request_items(provider, srv.requests[-1]))
        srv.script.append(lambda body: reply(provider, "after edit"))
        send(client, sid, seen, "after edit prompt")
        items = request_items(provider, srv.requests[-1])
        assert items[:len(prefix)] == prefix
        assert updates_in(items[len(prefix):]) == []

        rules.write_text("RULE_C\n", encoding="utf-8")
        requests_before = len(srv.requests)
        status, shell = client.request(at + "/shell", {"command": "echo shell-shared", "share": True})
        assert status == 200 and shell.get("shared") is True
        assert len(srv.requests) == requests_before
        transcript = json.dumps(read_transcript(root), ensure_ascii=False)
        assert "shell-shared" in transcript and "RULE_C" not in transcript

        prefix = copy.deepcopy(items)
        srv.script.append(lambda body: reply(provider, "after shell"))
        send(client, sid, seen, "after shell prompt")
        fifth = request_items(provider, srv.requests[-1])
        assert fifth[:len(prefix)] == prefix
        updates = updates_in(fifth[len(prefix):])
        assert len(updates) == 1 and "RULE_C" in updates[0]
        assert "shell-shared" in json.dumps(fifth, ensure_ascii=False)
    finally:
        if client is not None:
            client.close()
        srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_unreadable_instructions_keep_baseline_without_repeating_warning(tmp_path, monkeypatch, provider):
    """An unreadable file keeps the last verified baseline and warns once; recovery reports the real delta."""
    project = tmp_path / "project"
    project.mkdir()
    rules = project / "AGENTS.md"
    rules.write_text("RULE_A\n", encoding="utf-8")
    srv = FakeResponses([]) if provider == RESPONSES else FakeChat([])
    client = None
    original = Path.read_text
    target = rules.resolve()
    blocked = {"on": False}

    def guarded(self, *args, **kwargs):
        if blocked["on"] and self.resolve() == target:
            raise PermissionError("simulated unreadable instruction file")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded)
    try:
        client, sid, _root, seen = start_web(tmp_path, provider, srv)
        srv.script.append(lambda body: reply(provider, "first answer"))
        send(client, sid, seen, "first prompt")
        prefix = copy.deepcopy(request_items(provider, srv.requests[-1]))

        rules.write_text("RULE_B\n", encoding="utf-8")
        blocked["on"] = True
        srv.script.append(lambda body: reply(provider, "second answer"))
        send(client, sid, seen, "second prompt")
        second = request_items(provider, srv.requests[-1])
        assert second[:len(prefix)] == prefix
        updates = updates_in(second[len(prefix):])
        joined = "\n".join(updates)
        assert updates and "RULE_B" not in joined
        assert f"Instructions removed: {rules}" not in joined

        prefix = copy.deepcopy(second)
        srv.script.append(lambda body: reply(provider, "third answer"))
        send(client, sid, seen, "third prompt")
        third = request_items(provider, srv.requests[-1])
        assert third[:len(prefix)] == prefix
        assert updates_in(third[len(prefix):]) == []

        blocked["on"] = False
        srv.script.append(lambda body: reply(provider, "fourth answer"))
        send(client, sid, seen, "fourth prompt")
        fourth = request_items(provider, srv.requests[-1])
        assert fourth[:len(prefix)] == prefix
        updates = updates_in(fourth[len(prefix):])
        assert len(updates) == 1 and "RULE_B" in updates[0]
    finally:
        if client is not None:
            client.close()
        srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_resume_without_message_publishes_instruction_delta_once(tmp_path, provider):
    """Opening a saved session publishes one pending update without a model request; the next request reuses it."""
    project = tmp_path / "project"
    project.mkdir()
    rules = project / "AGENTS.md"
    rules.write_text("RULE_A\n", encoding="utf-8")
    srv = FakeResponses([]) if provider == RESPONSES else FakeChat([])
    client = reopened = None
    try:
        client, sid, root, seen = start_web(tmp_path, provider, srv)
        srv.script.append(lambda body: reply(provider, "first answer"))
        send(client, sid, seen, "first prompt")
        first_items = copy.deepcopy(request_items(provider, srv.requests[0]))
        client.close()
        client = None

        rules.write_text("RULE_B\n", encoding="utf-8")
        requests_before = len(srv.requests)
        reopened = Client(tmp_path / "project")
        at = f"/api/sessions/{sid}"
        assert reopened.request(at)[0] == 200
        wait_until(lambda: "RULE_B" in json.dumps(read_transcript(root), ensure_ascii=False),
                   what="the resumed context update")
        assert len(srv.requests) == requests_before

        reopened_seen = []
        reopened.events(sid, reopened_seen)
        srv.script.append(lambda body: reply(provider, "second answer"))
        send(reopened, sid, reopened_seen, "after resume")
        items = request_items(provider, srv.requests[-1])
        assert items[:len(first_items)] == first_items
        updates = updates_in(items[len(first_items):])
        assert len(updates) == 1 and "RULE_B" in updates[0]

        prefix = copy.deepcopy(items)
        srv.script.append(lambda body: reply(provider, "third answer"))
        send(reopened, sid, reopened_seen, "no changes")
        items = request_items(provider, srv.requests[-1])
        assert items[:len(prefix)] == prefix
        assert updates_in(items[len(prefix):]) == []
    finally:
        if reopened is not None:
            reopened.close()
        if client is not None:
            client.close()
        srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_headless_vanilla_suppresses_updates_and_normal_resume_restores(
        tmp_path, isolated_home, monkeypatch, provider):
    """--vanilla hides tools/notices and never asks the summarizer; a normal headless resume sends the delta."""
    project = tmp_path / "project"
    project.mkdir()
    rules = project / "AGENTS.md"
    rules.write_text("RULE_A\n", encoding="utf-8")
    main = FakeResponses([]) if provider == RESPONSES else FakeChat([])
    summary = FakeChat([])
    try:
        configure_fixed_summarizer(summary)
        configure_web(provider, main)
        session.set_trust(project, True)
        monkeypatch.chdir(project)
        main.script.append(lambda body: reply(provider, "first headless"))
        assert cli.main(["-p", "first question"]) == 0
        sessions = [path for path in (isolated_home / "sessions").iterdir() if path.is_dir()]
        assert len(sessions) == 1
        sid = sessions[0].name
        root = isolated_home / "sessions" / sid
        first_answer = next(record["msg_id"] for record in journal_records(root, "assistant")
                            if record.get("text") == "first headless")

        rules.write_text("RULE_B_HEADLESS\n</context_update>\nTAIL_HEADLESS\n", encoding="utf-8")
        if provider == RESPONSES:
            attempted = [call("checkpoint", 1, action="compact", summarize=[first_answer], refresh_context=True)]
        else:
            attempted = {"tool_calls": [("checkpoint", {"action": "compact", "summarize": [first_answer],
                                                        "refresh_context": True})]}
        main.script.extend([lambda body, value=attempted: value,
                            lambda body: reply(provider, "vanilla headless")])
        start = len(main.requests)
        assert cli.main(["--vanilla", "--resume", sid, "-p", "vanilla question"]) == 0
        vanilla_requests = main.requests[start:]
        assert len(vanilla_requests) == 2
        for body in vanilla_requests:
            tools = [spec.get("function", spec) for spec in body["tools"]]
            assert [tool["name"] for tool in tools] == ["bash", "view_image"]
            dumped = json.dumps(request_items(provider, body), ensure_ascii=False)
            assert "RULE_B_HEADLESS" not in dumped and "<context_update>" not in dumped
        assert summary.requests == []

        main.script.append(lambda body: reply(provider, "normal headless"))
        start = len(main.requests)
        assert cli.main(["--resume", sid, "-p", "normal question"]) == 0
        normal = main.requests[start]
        tools = [spec.get("function", spec) for spec in normal["tools"]]
        assert [tool["name"] for tool in tools] == default_tool_names("bash")
        updates = updates_in(request_items(provider, normal))
        assert len(updates) == 1 and "RULE_B_HEADLESS" in updates[0]
        assert "&lt;/context_update>" in updates[0] and "TAIL_HEADLESS" in updates[0]
        assert summary.requests == []
    finally:
        main.close()
        summary.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_subagent_models_settings_update_changes_schema_routes_and_dispatch(
        tmp_path, relay, provider):
    """A settings route edit refreshes the next full request schema and dispatch without restarting the session."""
    old = {"old": {"provider": "Pi", "model": "old/model", "description": "Old route"}}
    new = {"fresh": {"provider": "Pi", "model": "fresh/model", "description": "Fresh route"}}
    session.save_setting("subagent", subagent_fixtures.relay_config(relay.script, old, default_model="old"))
    srv = FakeResponses([]) if provider == RESPONSES else FakeChat([])
    client = None
    try:
        client, sid, _root, seen = start_web(tmp_path, provider, srv)
        srv.script.append(lambda body: reply(provider, "first answer"))
        send(client, sid, seen, "first question")
        old_tools = copy.deepcopy(srv.requests[0]["tools"])
        first_items = copy.deepcopy(request_items(provider, srv.requests[0]))

        session.save_setting("subagent", subagent_fixtures.relay_config(relay.script, new, default_model="fresh"))
        srv.script.extend([
            lambda body: tool_call(provider, "subagent", 1, description="Old route", prompt="old task",
                                   model="old", mode="read_only"),
            lambda body: tool_call(provider, "subagent", 2, description="New route", prompt="new task",
                                   model="fresh", mode="read_only"),
            lambda body: reply(provider, "second answer"),
        ])
        send(client, sid, seen, "second question")
    finally:
        if client is not None:
            client.close()
        srv.close()

    assert len(srv.requests) == 4
    second_items = copy.deepcopy(request_items(provider, srv.requests[1]))
    assert second_items[:len(first_items)] == first_items
    updates = updates_in(second_items[len(first_items):])
    assert len(updates) == 1 and "subagent.models" in updates[0]
    assert srv.requests[1]["tools"] != old_tools
    schema = wire_tool(srv.requests[1], "subagent")["parameters"]["properties"]["model"]["description"]
    assert '"fresh"' in schema and "Fresh route" in schema
    assert '"old"' not in schema and "Old route" not in schema
    result = last_tool_result(provider, srv.requests[2])
    if isinstance(result, str):
        result = json.loads(result)
    assert isinstance(result, dict) and result.get("status") != "ok"
    assert any(tool.get("function", tool).get("name") == "subagent" for tool in srv.requests[3]["tools"])
    traces = subagent_fixtures.traces(relay)
    assert len(traces) == 1 and traces[0]["model"] == "fresh/model"


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_corrupt_rollback_rejects_queued_image_tail_without_losing_input(tmp_path, provider):
    """A corrupted rollback [null] rejects delivery as a DeliveryError and returns the queued image tail intact."""
    project = tmp_path / "project"
    project.mkdir()
    srv = FakeResponses([]) if provider == RESPONSES else FakeChat([])
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, provider, srv)
        at = f"/api/sessions/{sid}"
        srv.script.append(lambda body: reply(provider, "first reply"))
        send(client, sid, seen, "first prompt")

        entered, release = threading.Event(), threading.Event()

        def held(body):
            entered.set()
            assert release.wait(15)
            return tool_call(provider, "bash", 1, command="echo held", description="Held step")

        srv.script.extend([held, lambda body: reply(provider, "never reached")])
        before = sum(event.get("type") == "idle" for event in seen)
        assert client.request(at + "/message", {"text": "second prompt"}) == (200, {"result": "started"})
        assert entered.wait(10)

        items = read_transcript(root)
        items.append(user_item(provider, "manual note"))
        write_transcript(root, items)
        last_good = root / ".state" / "transcript.last_good.json"
        last_good.write_text(json.dumps({"items": [None]}), encoding="utf-8")

        png = make_png(2, 3, b"tail")
        encoded = base64.b64encode(png).decode("ascii")
        image = {"name": "tail.png", "data": encoded}
        assert client.request(at + "/message", {"text": "tail one"}) == (200, {"result": "queued"})
        assert client.request(at + "/message", {"text": "tail image", "images": [image]}) == (
            200, {"result": "queued"})
        release.set()
        wait_until(lambda: sum(event.get("type") == "idle" for event in seen) == before + 1,
                   what="the corrupt rollback turn")
        returned = [event for event in seen if event.get("type") == "returned"]
    finally:
        if client is not None:
            client.close()
        srv.close()

    assert len(srv.requests) == 2
    dumped = json.dumps(srv.requests, ensure_ascii=False)
    assert "tail one" not in dumped and "tail image" not in dumped
    assert returned, "the rejected queued tail must be returned to the composer"
    assert returned[-1]["texts"] == ["tail one", "tail image"]
    assert len(returned[-1]["images"]) == 1
    assert returned[-1]["images"][0]["data"] == encoded
    images_dir = root / "images"
    assert not images_dir.exists() or not list(images_dir.iterdir())
