"""The session todo tool: validation, prompt snapshot, compaction, rewind, fork and Web state."""
from __future__ import annotations

import json
import threading
import urllib.request

import pytest

from fake_providers import FakeAnthropic, text as anthropic_text, thinking, tool_use
from fakes import FakeResponses, call, load_runtime, make_session, say
from freehand import control, session
from freehand.runtime import compaction, shellenv, todotool
from freehand.runtime.agent import Agent
from repl_driver import wait_until
from test_compaction import agent as compaction_agent
from test_compaction import user as response_user
from test_rewind_preview import conversation, finish, message
from test_server import Client
from test_server import project as project_fixture
from test_tool_descriptions import decoded_strings, prompt_plan, transcript_strings

project = project_fixture
PROMPT = todotool.PROMPT_NOTE
LIMITS = {"id": 64, "title": 240, "note": 1024, "blocked_reason": 512}
MAX_ITEMS = 32
MAX_BYTES = 8192


@pytest.fixture()
def client(tmp_path):
    c = Client(tmp_path / "client")
    yield c
    c.close()


def start_agent(root):
    agent = load_runtime(root).Agent(root)
    agent.log_to_stderr = False
    agent.start()
    agent.credentials = lambda force_refresh=False: ("test-key", "api_key")
    return agent


def tool_outputs(request):
    return {item["call_id"]: item["output"] for item in request.get("input", [])
            if item.get("type") == "function_call_output"}


def journal(root):
    path = root / "log" / "journal.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def plan_item(identifier="a", title="Alpha", status="pending", **extra):
    return {"id": identifier, "title": title, "status": status, **extra}


def compact_bytes(plan):
    return json.dumps(plan, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def test_todo_validation_limits_and_corrupt_file_never_rewritten(tmp_path):
    schema = todotool.tool_spec()["parameters"]
    todos_schema = schema["properties"]["todos"]
    item_schema = todos_schema["items"]["properties"]
    assert todos_schema["maxItems"] == MAX_ITEMS
    assert {key: item_schema[key]["maxLength"] for key in LIMITS} == LIMITS
    root = tmp_path / "session"
    root.mkdir()
    assert todotool.read(root) == []
    assert not (root / "todos.json").exists()
    first = [plan_item("a", "Alpha", "in_progress"), plan_item("b", "Beta", "blocked", blocked_reason="waiting")]
    assert todotool.run(root, {"action": "replace", "todos": first}) == first
    assert json.loads((root / "todos.json").read_text(encoding="utf-8")) == first
    assert todotool.run(root, {"action": "read"}) == first
    assert todotool.run(root, {"action": "list"}) == first
    updated = todotool.run(root, {"action": "upsert", "todos": [
        plan_item("d", "Delta"), plan_item("b", "Beta two", "completed"), plan_item("e", "Epsilon", note="n")]})
    assert [entry["id"] for entry in updated] == ["a", "b", "d", "e"]
    assert updated[1]["title"] == "Beta two" and updated[1]["status"] == "completed"
    edge = [plan_item("i" * LIMITS["id"], "t" * LIMITS["title"], "pending",
                      note="n" * LIMITS["note"], blocked_reason="b" * LIMITS["blocked_reason"])]
    assert todotool.run(root, {"action": "replace", "todos": edge}) == edge
    max_plan = [plan_item(f"id{index}", "Task") for index in range(MAX_ITEMS)]
    assert todotool.run(root, {"action": "replace", "todos": max_plan}) == max_plan
    baseline = (root / "todos.json").read_bytes()
    invalid = [
        {"action": "delete"}, {}, {"action": "read", "todos": first},
        {"action": "read", "unknown": True}, {"action": "replace"}, {"action": "replace", "todos": []},
        {"action": "replace", "todos": "nope"}, {"action": "replace", "todos": [1]},
        {"action": "replace", "todos": [{"id": "a", "title": "T"}]},
        {"action": "replace", "todos": [plan_item("a", "T", extra=1)]},
        {"action": "replace", "todos": [plan_item("a", "T", "done")]},
        {"action": "replace", "todos": [plan_item("", "T")]},
        {"action": "replace", "todos": [plan_item("a", "   ")]},
        {"action": "replace", "todos": [plan_item(" a ", "T")]},
        {"action": "replace", "todos": [plan_item("a", 5)]},
        {"action": "replace", "todos": [plan_item("dup"), plan_item("dup", "Another")]},
        {"action": "replace", "todos": [plan_item(str(index)) for index in range(MAX_ITEMS + 1)]},
        {"action": "replace", "todos": [plan_item("a", "T", note=3)]},
        {"action": "replace", "todos": [plan_item("a", "T", note="n" * (LIMITS["note"] + 1))]},
        {"action": "replace", "todos": [plan_item("a", "T", blocked_reason="x" * (LIMITS["blocked_reason"] + 1))]},
        {"action": "replace", "todos": [plan_item("a", "x" * (LIMITS["title"] + 1))]},
        {"action": "replace", "todos": [plan_item("x" * (LIMITS["id"] + 1), "T")]},
        {"action": "replace", "todos": [plan_item("a", "T", note="\ud800")]},
        {"action": "replace", "todos": [plan_item("a", "\ud800")]},
        {"action": "replace", "todos": [plan_item("a\ud800", "T")]},
        {"action": "replace", "todos": [plan_item("a", "T", "pending", blocked_reason="\ud800")]},
        {"action": "upsert", "todos": [plan_item("id0", "T", note="\ud800")]},
        {"action": "upsert", "todos": [plan_item("id0", "T", "pending", blocked_reason="\ud800")]},
    ]
    for args in invalid:
        with pytest.raises(ValueError):
            todotool.run(root, args)
        assert (root / "todos.json").read_bytes() == baseline
    with pytest.raises(ValueError):
        todotool.run(root, {"action": "upsert", "todos": [plan_item("overflow", "Extra")]})
    assert (root / "todos.json").read_bytes() == baseline
    large_items = []
    for index in range(MAX_ITEMS):
        large_items.append(plan_item(f"i{index}", "t" * LIMITS["title"], note="n" * LIMITS["note"]))
        if len(compact_bytes(large_items)) > MAX_BYTES:
            break
    assert len(large_items) <= MAX_ITEMS
    assert len(compact_bytes(large_items)) > MAX_BYTES
    with pytest.raises(ValueError):
        todotool.run(root, {"action": "replace", "todos": large_items})
    assert (root / "todos.json").read_bytes() == baseline
    multibyte_base = [plan_item("base", "\U0001f600" * LIMITS["title"], "pending",
                               note="\U0001f600" * LIMITS["note"],
                               blocked_reason="\U0001f600" * LIMITS["blocked_reason"])]
    assert todotool.run(root, {"action": "replace", "todos": multibyte_base}) == multibyte_base
    multibyte_bytes = (root / "todos.json").read_bytes()
    extra = plan_item("extra", "\U0001f600" * LIMITS["title"], "pending", note="\U0001f600" * 300)
    compact = json.dumps([*multibyte_base, extra], ensure_ascii=False, separators=(",", ":"))
    assert len(compact) < MAX_BYTES and len(compact.encode("utf-8")) > MAX_BYTES
    with pytest.raises(ValueError):
        todotool.run(root, {"action": "upsert", "todos": [extra]})
    assert (root / "todos.json").read_bytes() == multibyte_bytes
    assert todotool.run(root, {"action": "clear"}) == []
    assert json.loads((root / "todos.json").read_text(encoding="utf-8")) == []

    oversized = json.dumps([plan_item(f"id{index}", "t" * LIMITS["title"]) for index in range(MAX_ITEMS)]).encode()
    assert len(oversized) > MAX_BYTES
    corrupt_payloads = [
        b"{not json",
        b"[" + b" " * 9000 + b"]",
        b'[{"id":"a","id":"b","title":"Duplicate","status":"pending"}]',
        oversized,
        b'[{"id":"\\ud800","title":"T","status":"pending"}]',
    ]
    for payload in corrupt_payloads:
        (root / "todos.json").write_bytes(payload)
        with pytest.raises(ValueError) as read_error:
            todotool.read(root)
        assert str(read_error.value).strip()
        for args in ({"action": "list"}, {"action": "clear"}, {"action": "replace", "todos": first},
                     {"action": "upsert", "todos": first}):
            with pytest.raises(ValueError) as run_error:
                todotool.run(root, args)
            assert str(run_error.value).strip()
            assert (root / "todos.json").read_bytes() == payload


def test_todo_tool_crud_snapshot_within_turn_reload_and_clear(tmp_path):
    first = [plan_item("a", "Alpha", "in_progress"), plan_item("b", "Beta", "pending", note="details")]
    final = [first[0], plan_item("b", "Beta", "completed"), plan_item("c", "Gamma", "blocked", blocked_reason="wait")]
    srv = FakeResponses([
        [call("todo", 1, action="replace", todos=first), call("todo", 2, action="upsert", todos=final[1:])],
        [say("planned")],
        [say("reloaded")],
        [call("todo", 3, action="clear")],
        [say("cleared")],
    ])
    try:
        h = make_session(tmp_path, srv.url, status_line=False, auth="none")
        a = start_agent(h)
        events, committed, generations, committed_generations = [], [], [], []

        def observe(kind, data):
            if kind == "tool_start" and data["name"] == "todo":
                generations.append(a.keepalive.generation)
            elif kind == "todos":
                events.append(dict(data))
                committed.append(json.loads((h / "todos.json").read_text(encoding="utf-8")))
                committed_generations.append(a.keepalive.generation)

        a.observer = observe
        assert a.submit("Plan it") == ("replied", "planned")
        assert [event["todos"] for event in events] == [first, final]
        assert committed == [first, final]
        assert len(generations) == len(committed_generations) == 2
        assert all(changed > started for started, changed in zip(generations, committed_generations))
        assert events[-1]["todos_error"] is False and events[-1]["todos_preserved"] is False
        assert json.loads((h / "todos.json").read_text(encoding="utf-8")) == final
        assert PROMPT not in srv.requests[0]["instructions"]
        assert prompt_plan(srv.requests[1]["instructions"]) == final
        outputs = tool_outputs(srv.requests[1])
        first_receipt, second_receipt = json.loads(outputs["call_todo_1"]), json.loads(outputs["call_todo_2"])
        assert first_receipt["status"] == "ok" and first_receipt["count"] == 2
        assert second_receipt["status"] == "ok" and second_receipt["count"] == 3
        assert all(PROMPT not in text for text in transcript_strings(h))

        reopened = start_agent(h)
        cleared_events, cleared_committed = [], []

        def observe_reopened(kind, data):
            if kind == "todos":
                cleared_events.append(dict(data))
                cleared_committed.append(json.loads((h / "todos.json").read_text(encoding="utf-8")))

        reopened.observer = observe_reopened
        assert reopened.submit("Again") == ("replied", "reloaded")
        assert prompt_plan(srv.requests[2]["instructions"]) == final
        assert reopened.submit("Clear it") == ("replied", "cleared")
        assert prompt_plan(srv.requests[3]["instructions"]) == final
        assert PROMPT not in srv.requests[4]["instructions"] and "Beta" not in srv.requests[4]["instructions"]
        assert [event["todos"] for event in cleared_events] == [[]]
        assert cleared_committed == [[]]
        assert json.loads((h / "todos.json").read_text(encoding="utf-8")) == []
        assert all(PROMPT not in text for text in transcript_strings(h))
    finally:
        srv.close()


def test_todo_plan_survives_compaction_and_is_absent_from_summary_request(tmp_path):
    plan = [plan_item("p1", "Preserved through compaction", "in_progress")]
    srv = FakeResponses([[say("summary one")], [say("main after compaction")],
                         [say("summary two")], [say("summary two")], [say("final after second")]])
    try:
        a, _ = compaction_agent(tmp_path, srv.url, status_line=False)
        a.log_to_stderr = False
        todotool.run(a.h, {"action": "replace", "todos": plan})
        events = []
        a.observer = lambda kind, data: events.append((kind, data))
        assert a.run_turn(interactive=True) == ("replied", "main after compaction")
        assert len(srv.requests) == 2
        summary, main = srv.requests
        assert summary["instructions"] == compaction.SYSTEM
        assert PROMPT not in summary["instructions"]
        assert all("Preserved through compaction" not in text for text in decoded_strings(summary))
        assert prompt_plan(main["instructions"]) == plan and main["instructions"].count(PROMPT) == 1
        stored = transcript_strings(a.h)
        assert all(PROMPT not in text and "Preserved through compaction" not in text for text in stored)
        assert json.loads((a.h / "todos.json").read_text(encoding="utf-8")) == plan
        assert any(kind == "compaction" for kind, _ in events)
        a.items.extend([response_user("later request " + "w" * 12000),
                        say("later answer\n" + "q" * 6000)])
        a.save_transcript()
        assert a.compact_context(force=True)
        assert len(srv.requests) >= 3
        for second_summary in srv.requests[2:]:
            assert second_summary["instructions"] == compaction.SYSTEM
            assert PROMPT not in second_summary["instructions"]
            assert all("Preserved through compaction" not in text for text in decoded_strings(second_summary))
        assert a.prompt.count(PROMPT) == 1 and prompt_plan(a.prompt) == plan
        a.cfg["compaction"]["threshold_tokens"] = 10**9
        before_main = len(srv.requests)
        assert a.run_turn(interactive=True)[0] == "replied"
        assert len(srv.requests) == before_main + 1
        assert prompt_plan(srv.requests[-1]["instructions"]) == plan
        assert all(PROMPT not in text for text in transcript_strings(a.h))
    finally:
        srv.close()


def test_todo_plan_survives_model_checkpoint_with_single_snapshot(tmp_path):
    plan = [plan_item("c1", "Checkpoint plan", "in_progress")]
    srv = FakeResponses([
        [say("first reply")],
        [say("second reply")],
        [call("checkpoint", 1, summary="keep the plan", keep_recent_turns=0)],
        [say("after checkpoint")],
        [say("later reply")],
    ])
    try:
        h = make_session(tmp_path, srv.url, status_line=False, auth="none")
        todotool.run(h, {"action": "replace", "todos": plan})
        a = start_agent(h)
        assert a.submit("first") == ("replied", "first reply")
        assert a.submit("second") == ("replied", "second reply")
        assert prompt_plan(srv.requests[1]["instructions"]) == plan
        assert a.submit("third") == ("replied", "after checkpoint")
        assert len(srv.requests) == 4
        assert prompt_plan(srv.requests[2]["instructions"]) == plan
        after = srv.requests[3]["instructions"]
        assert after.count(PROMPT) == 1 and prompt_plan(after) == plan
        rows = [json.loads(line) for line in
                (h / "log" / "journal.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        checkpoints = [row for row in rows if row.get("kind") == "tool_result" and row.get("tool") == "checkpoint"]
        assert len(checkpoints) == 1 and checkpoints[0]["status"] == "ok" and checkpoints[0]["compacted_items"] > 0
        assert json.loads((h / "todos.json").read_text(encoding="utf-8")) == plan
        stored = transcript_strings(h)
        assert all(PROMPT not in text and "Checkpoint plan" not in text for text in stored)
        assert a.submit("fourth") == ("replied", "later reply")
        assert len(srv.requests) == 5
        assert prompt_plan(srv.requests[4]["instructions"]) == plan
        assert all(PROMPT not in text for text in transcript_strings(h))
    finally:
        srv.close()


def test_todo_rewind_conversation_keeps_plan_and_tells_model(tmp_path):
    plan = [plan_item("a", "Rewind plan", "in_progress")]
    srv = FakeResponses([[say("one")], [say("two")],
                         [call("todo", 1, action="upsert", todos=[plan_item("b", "After rewind")])],
                         [say("updated")]])
    try:
        h = make_session(tmp_path, srv.url, status_line=False, auth="none")
        a = start_agent(h)
        assert a.submit("first") == ("replied", "one")
        cut = len(a.items)
        assert a.submit("second") == ("replied", "two")
        base_prompt = srv.requests[0]["instructions"]
        todotool.run(h, {"action": "replace", "todos": plan})
        plan_bytes = (h / "todos.json").read_bytes()
        session.rewind_conversation(a, cut, users=1)
        assert (h / "todos.json").read_bytes() == plan_bytes
        state = a.todo_state()
        assert state["todos"] == plan and state["todos_preserved"] is True and state["todos_error"] is False
        assert json.loads((h / ".state" / "meta.json").read_text(encoding="utf-8"))["todos_preserved"] is True
        assert all(PROMPT not in text for text in transcript_strings(h))
        assert a.submit("continue") == ("replied", "updated")
        preserved = srv.requests[2]["instructions"]
        assert prompt_plan(preserved) == plan
        before = preserved[:preserved.index(PROMPT)]
        assert before.startswith(base_prompt)
        extra = before[len(base_prompt):].strip()
        assert extra
        updated_plan = [plan[0], plan_item("b", "After rewind")]
        updated = srv.requests[3]["instructions"]
        assert prompt_plan(updated) == updated_plan
        assert updated[:updated.index(PROMPT)] == base_prompt
        assert a.todo_state()["todos_preserved"] is False
        assert json.loads((h / "todos.json").read_text(encoding="utf-8")) == updated_plan
        assert all(PROMPT not in text for text in transcript_strings(h))
    finally:
        srv.close()


def test_todo_web_files_only_and_conversation_rewinds_publish_preserved_state(project):
    plan = [plan_item("a", "Branch plan", "in_progress"), plan_item("b", "Next")]

    c = conversation(project)
    todotool.run(c.dir, {"action": "replace", "todos": plan})
    plan_bytes = (c.dir / "todos.json").read_bytes()
    commit = message(c, "Change one file")
    (c.cwd / "changed.txt").write_text("model edit\n", encoding="utf-8")
    finish(c, commit)
    events = []
    project.events(c.dir.name, events)
    hello = events[0]
    assert hello["type"] == "hello"
    assert hello["state"]["todos"] == plan and hello["state"]["todos_error"] is False
    assert hello["state"]["todos_preserved"] is False
    before_lines = (c.dir / "log" / "journal.jsonl").read_text(encoding="utf-8").splitlines()
    status, data = project.request(f"/api/sessions/{c.dir.name}/rewind", {"n": 0, "what": "code"})
    assert status == 200 and data["files"] == 1, data
    assert (c.dir / "todos.json").read_bytes() == plan_bytes
    after_rows = [json.loads(line) for line in
                  (c.dir / "log" / "journal.jsonl").read_text(encoding="utf-8").splitlines()[len(before_lines):]]
    assert any(row.get("kind") == "todos_preserved" for row in after_rows)
    assert not any(row.get("kind") == "rewind" for row in after_rows)
    saved = json.loads((c.dir / ".state" / "meta.json").read_text(encoding="utf-8"))
    assert saved["todos_preserved"] is True
    state = c.state()
    assert state["todos"] == plan and state["todos_preserved"] is True and state["todos_error"] is False
    wait_until(lambda: any(event.get("type") == "todos" and event.get("todos_preserved") is True
                           for event in events), what="the preserved plan event")
    preserved = next(event for event in events if event.get("type") == "todos"
                     and event.get("todos_preserved") is True)
    assert preserved["todos"] == plan and preserved["todos_error"] is False

    other = conversation(project)
    todotool.run(other.dir, {"action": "replace", "todos": plan})
    other_bytes = (other.dir / "todos.json").read_bytes()
    message(other, "First message")
    other_events = []
    project.events(other.dir.name, other_events)
    status, _ = project.request(f"/api/sessions/{other.dir.name}/rewind", {"n": 0, "what": "conversation"})
    assert status == 200
    assert (other.dir / "todos.json").read_bytes() == other_bytes
    assert all(PROMPT not in text for text in transcript_strings(other.dir))
    wait_until(lambda: any(event.get("type") == "external" and event["state"].get("todos_preserved") is True
                           for event in other_events), what="the external preserved state")
    assert other.state()["todos"] == plan and other.state()["todos_preserved"] is True
    hello_events = []
    project.events(other.dir.name, hello_events)
    assert hello_events[0]["state"]["todos"] == plan
    assert hello_events[0]["state"]["todos_preserved"] is True
    assert hello_events[0]["state"]["todos_error"] is False


def test_todo_fork_and_controller_branch_copy_plan_independently(tmp_path, project):
    plan = [plan_item("a", "Fork plan", "in_progress")]
    work = tmp_path / "fork-work"
    work.mkdir()
    d = session.create(work, interactive=True, overrides={"progress_updates": False})
    todotool.run(d, {"action": "replace", "todos": plan})
    source_bytes = (d / "todos.json").read_bytes()
    branch = session.fork(d)
    assert (branch / "todos.json").read_bytes() == source_bytes
    branch_plan = [*plan, plan_item("b", "Branch only")]
    todotool.run(branch, {"action": "upsert", "todos": [plan_item("b", "Branch only")]})
    assert (d / "todos.json").read_bytes() == source_bytes
    branch_bytes = (branch / "todos.json").read_bytes()
    todotool.run(d, {"action": "upsert", "todos": [plan_item("c", "Source only")]})
    assert (branch / "todos.json").read_bytes() == branch_bytes
    branch_agent = Agent(branch)
    branch_agent.log_to_stderr = False
    branch_agent.start()
    assert prompt_plan(branch_agent.prompt) == branch_plan

    c = conversation(project)
    todotool.run(c.dir, {"action": "replace", "todos": plan})
    web_bytes = (c.dir / "todos.json").read_bytes()
    message(c, "Branch here")
    web_branch = c.branch(0)
    assert (web_branch / "todos.json").read_bytes() == web_bytes
    web_plan = [plan_item("w", "Web branch", "in_progress")]
    todotool.run(web_branch, {"action": "replace", "todos": web_plan})
    assert (c.dir / "todos.json").read_bytes() == web_bytes
    web_agent = Agent(web_branch)
    web_agent.log_to_stderr = False
    web_agent.start()
    assert prompt_plan(web_agent.prompt) == web_plan


@pytest.mark.parametrize("mode", ["config", "vanilla", "no_tools"])
def test_todo_disabled_vanilla_no_tools_reject_calls_and_hide_note(tmp_path, monkeypatch, mode):
    if mode == "vanilla":
        monkeypatch.setenv(shellenv.ENV_VANILLA, "1")
    elif mode == "no_tools":
        monkeypatch.setenv(shellenv.ENV_DISABLE_TOOLS, "1")
    settings = {"todo_tool": {"enabled": False}} if mode == "config" else {}
    plan = [plan_item("keep", "Existing plan", "in_progress")]
    replacement = [plan_item("new", "Must not be written")]
    srv = FakeResponses([
        [call("todo", 1, action="clear")], [say("first")],
        [call("todo", 2, action="replace", todos=replacement)], [say("second")],
    ])
    try:
        h = make_session(tmp_path, srv.url, status_line=False, auth="none", **settings)
        todotool.run(h, {"action": "replace", "todos": plan})
        baseline = (h / "todos.json").read_bytes()
        a = start_agent(h)
        observed = []
        a.observer = lambda kind, data: observed.append((kind, data))
        assert "todo" not in {tool["name"] for tool in a.tools}
        assert PROMPT not in a.prompt and "Existing plan" not in a.prompt
        assert a.submit("try") == ("replied", "first")
        assert (h / "todos.json").read_bytes() == baseline
        names = [tool.get("function", tool)["name"] for tool in srv.requests[0]["tools"]]
        assert "todo" not in names
        assert PROMPT not in srv.requests[0]["instructions"]
        receipt = json.loads(tool_outputs(srv.requests[1])["call_todo_1"])
        assert receipt["status"] == "error" and receipt["error"]
        errors = [row for row in journal(h) if row.get("kind") == "tool_error" and row.get("tool") == "todo"]
        assert len(errors) == 1 and errors[0]["call_id"] == "call_todo_1"
        assert not [row for row in journal(h) if row.get("kind") == "tool_result" and row.get("tool") == "todo"]
        assert not [event for event in observed if event[0] == "todos"]

        (h / "todos.json").unlink()
        assert a.submit("try again") == ("replied", "second")
        assert not (h / "todos.json").exists()
        assert PROMPT not in srv.requests[2]["instructions"]
        receipt = json.loads(tool_outputs(srv.requests[3])["call_todo_2"])
        assert receipt["status"] == "error" and receipt["error"]
        errors = [row for row in journal(h) if row.get("kind") == "tool_error" and row.get("tool") == "todo"]
        assert len(errors) == 2
        assert not [event for event in observed if event[0] == "todos"]
    finally:
        srv.close()


@pytest.mark.parametrize("payload", [
    b"{not json",
    b"[" + b" " * 9000 + b"]",
    b'[{"id":"a","id":"b","title":"Duplicate","status":"pending"}]',
], ids=["broken", "oversized", "duplicate"])
def test_todo_corrupt_file_state_does_not_break_turn_or_ui(project, payload):
    srv = FakeResponses([[call("todo", 1, action="clear")], [say("still working")]])
    try:
        session.save_setting("api_base", srv.url)
        session.save_setting("model", "fake")
        session.save_setting("auth", "none")
        session.set_trust(project.hub.cwd, True)
        status, made = project.request("/api/sessions", {})
        assert status == 200
        sid = made["id"]
        controller = project.hub.controller(sid)
        todos_path = controller.dir / "todos.json"
        todos_path.write_bytes(payload)
        seen = []
        project.events(sid, seen)
        hello = seen[0]
        assert hello["type"] == "hello"
        assert hello["state"]["todos"] == [] and hello["state"]["todos_error"] is True
        assert hello["state"]["todos_preserved"] is False
        assert project.request(f"/api/sessions/{sid}/message", {"text": "try the plan"})[0] == 200
        wait_until(lambda: any(event["type"] == "idle" for event in seen), what="the corrupt-plan turn")
        assert any(event["type"] == "turn_end" and event["status"] == "replied" for event in seen)
        assert todos_path.read_bytes() == payload
        assert PROMPT not in srv.requests[0]["instructions"]
        receipt = json.loads(tool_outputs(srv.requests[1])["call_todo_1"])
        assert receipt["status"] == "error" and receipt["error"]
        assert any(row.get("kind") == "tool_error" and row.get("tool") == "todo" for row in journal(controller.dir))
        state = project.request(f"/api/sessions/{sid}")[1]["state"]
        assert state["todos"] == [] and state["todos_error"] is True
        plan = [plan_item("fixed", "Recovered")]
        todos_path.write_text(json.dumps(plan), encoding="utf-8")
        state = project.request(f"/api/sessions/{sid}")[1]["state"]
        assert state["todos"] == plan and state["todos_error"] is False
    finally:
        srv.close()


def test_todo_settings_api_defaults_validation_and_unknown_keys_preserved(client):
    status, data = client.request("/api/settings")
    assert status == 200 and data["todo_tool"] == {"enabled": True}
    settings = session.read_settings()
    settings["future_setting"] = {"keep": "value"}
    settings["todo_tool"] = {"retained": 7}
    session.write_settings(settings)
    before = session.settings_path().read_bytes()
    for payload in ({"enabled": "false"}, {}, {"enabled": True, "extra": 1}):
        status, error = client.request("/api/settings/todo_tool", payload)
        assert status == 400, (payload, status, error)
        assert session.settings_path().read_bytes() == before
    assert client.request("/api/settings/todo_tool", {"enabled": False}) == (
        200, {"todo_tool": {"enabled": False}})
    saved = session.read_settings()
    assert saved["todo_tool"] == {"retained": 7, "enabled": False}
    assert saved["future_setting"] == {"keep": "value"}
    assert client.request("/api/settings")[1]["todo_tool"] == {"enabled": False}
    assert client.request("/api/settings/todo_tool", {"enabled": True}) == (
        200, {"todo_tool": {"enabled": True}})
    assert session.read_settings()["todo_tool"] == {"retained": 7, "enabled": True}


def replay_events(client, sid, cursor, *, idle_count=1, use_after=False):
    url = f"{client.base}/api/sessions/{sid}/events"
    if use_after:
        url += f"?after={cursor}"
        headers = {"Authorization": f"Bearer {client.hub.token}"}
    else:
        headers = {"Authorization": f"Bearer {client.hub.token}", "Last-Event-ID": str(cursor)}
    events, idles = [], 0
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=10) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            event = json.loads(line[5:].strip())
            events.append(event)
            if event.get("type") == "idle":
                idles += 1
                if idles >= idle_count:
                    break
    return events


def test_todo_web_hello_sse_update_clear_and_replay(client):
    plan = [plan_item("a", "Plan A", "in_progress"), plan_item("b", "Plan B")]
    srv = FakeResponses([[call("todo", 1, action="replace", todos=plan)], [say("planned")],
                         [call("todo", 2, action="clear")], [say("cleared")]])
    try:
        session.save_setting("api_base", srv.url)
        session.save_setting("model", "fake")
        session.save_setting("auth", "none")
        session.set_trust(client.hub.cwd, True)
        sid = client.request("/api/sessions", {})[1]["id"]
        seen = []
        client.events(sid, seen)
        hello = seen[0]
        assert hello["type"] == "hello"
        assert hello["state"]["todos"] == [] and hello["state"]["todos_error"] is False
        assert hello["state"]["todos_preserved"] is False
        cursor = hello["seq"]
        mark = len(seen)
        assert client.request(f"/api/sessions/{sid}/message", {"text": "plan"}) == (200, {"result": "started"})
        wait_until(lambda: any(event["type"] == "idle" for event in seen[mark:]), what="the plan turn")
        first = [event for event in seen[mark:] if event["type"] == "todos"]
        assert len(first) == 1 and first[0]["todos"] == plan
        assert first[0]["todos_error"] is False and first[0]["todos_preserved"] is False
        replayed = replay_events(client, sid, cursor)
        assert replayed[0]["type"] == "hello" and replayed[0]["resumed"] is True
        assert replayed[0]["state"]["todos"] == plan and replayed[0]["state"]["todos_error"] is False
        assert not any(event["type"] == "todos" for event in replayed[1:])
        assert any(event["type"] == "user" for event in replayed[1:])
        mark = len(seen)
        assert client.request(f"/api/sessions/{sid}/message", {"text": "clear"}) == (200, {"result": "started"})
        wait_until(lambda: any(event["type"] == "idle" for event in seen[mark:]), what="the clear turn")
        cleared = [event for event in seen[mark:] if event["type"] == "todos"]
        assert len(cleared) == 1 and cleared[0]["todos"] == []
        state = client.request(f"/api/sessions/{sid}")[1]["state"]
        assert state["todos"] == [] and state["todos_error"] is False and state["todos_preserved"] is False
        replayed = replay_events(client, sid, cursor, idle_count=2, use_after=True)
        assert replayed[0]["type"] == "hello" and replayed[0]["resumed"] is True
        assert replayed[0]["state"]["todos"] == []
        assert not any(event["type"] == "todos" for event in replayed[1:])
    finally:
        srv.close()


def test_todo_settings_active_external_turn_refresh_and_lease(tmp_path, monkeypatch):
    monkeypatch.setattr(control, "WATCH_EVERY_S", 3600)
    gates = [threading.Event() for _ in range(5)]
    plan = [plan_item("a", "External plan", "in_progress")]

    def blocked(gate, output):
        def respond(_body):
            assert gate.wait(20)
            return output
        return respond

    srv = FakeResponses([
        blocked(gates[0], [call("write_file", 1, description="External step", path="external-1.txt", content="ok\n")]),
        blocked(gates[1], [say("external one")]),
        blocked(gates[2], [call("write_file", 2, description="External step", path="external-2.txt", content="ok\n")]),
        blocked(gates[3], [say("external two")]),
        blocked(gates[4], [say("external three")]),
    ])
    client = Client(tmp_path / "web")
    try:
        session.save_setting("api_base", srv.url)
        session.save_setting("model", "fake")
        session.save_setting("auth", "none")
        session.set_trust(client.hub.cwd, True)
        sid = client.request("/api/sessions", {})[1]["id"]
        todotool.run(session.sessions_dir() / sid, {"action": "replace", "todos": plan})
        controller = client.hub.controller(sid)
        controller.agent.load_prompt()
        events = []
        controller.listeners.append(events.append)
        assert controller.agent.cfg["todo_tool"] == {"enabled": True}
        assert prompt_plan(controller.agent.prompt) == plan
        session.save_todo_tool_settings({"enabled": False})
        assert controller.agent.cfg["todo_tool"] == {"enabled": True}
        other = Agent(controller.dir)
        other.log_to_stderr = False
        other.start()
        assert other.cfg["todo_tool"] == {"enabled": False}

        def start_external(text):
            result = []
            thread = threading.Thread(target=lambda: result.append(other.submit(text)), daemon=True)
            thread.start()
            wait_until(lambda: any(row.get("kind") == "user" and row.get("text") == text
                                   for row in journal(controller.dir)), what="the external user row")
            wait_until(lambda: controller.agent.session_in_use_elsewhere(), what="the external lease")
            return thread, result

        thread, result = start_external("external one")
        before = len(events)
        with controller.lock:
            controller._consume_journal()
        assert controller.agent.cfg["todo_tool"] == {"enabled": False}
        assert "todo" not in {tool["name"] for tool in controller.agent.tools}
        assert PROMPT not in controller.agent.prompt
        assert controller.locked_elsewhere(between_turns=True)
        assert controller.agent.session_in_use_elsewhere() and not controller.busy
        new_events = events[before:]
        assert any(event["type"] == "external" for event in new_events)
        assert not any(event["type"] == "todos" for event in new_events)
        external = next(event for event in new_events if event["type"] == "external")
        assert external["state"]["todos"] == [] and external["state"]["todos_error"] is False
        status, refused = client.request(f"/api/sessions/{sid}/message", {"text": "me too"})
        assert status == 409 and refused.get("error")
        gates[0].set()
        wait_until(lambda: any(row.get("kind") == "tool_result" and row.get("tool") == "write_file"
                               and row.get("call_id") == "call_write_file_1" for row in journal(controller.dir)),
                   what="the external tool result")
        gates[1].set()
        thread.join(20)
        assert not thread.is_alive() and result == [("replied", "external one")]
        wait_until(lambda: not controller.agent.session_in_use_elsewhere(), what="the first lease release")
        with controller.lock:
            controller._consume_journal()
        assert controller.agent.cfg["todo_tool"] == {"enabled": False}
        assert all(PROMPT not in request["instructions"] for request in srv.requests[:2])

        thread, result = start_external("external two")
        with controller.lock:
            controller._consume_journal()
        assert controller.agent.cfg["todo_tool"] == {"enabled": False}
        session.save_todo_tool_settings({"enabled": True})
        assert controller.agent.cfg["todo_tool"] == {"enabled": False}
        before = len(events)
        gates[2].set()
        wait_until(lambda: any(row.get("kind") == "tool_result" and row.get("tool") == "write_file"
                               and row.get("call_id") == "call_write_file_2" for row in journal(controller.dir)),
                   what="the second external tool result")
        with controller.lock:
            controller._consume_journal()
        assert controller.agent.cfg["todo_tool"] == {"enabled": False}
        assert "todo" not in {tool["name"] for tool in controller.agent.tools}
        assert PROMPT not in controller.agent.prompt
        assert not any(event["type"] == "todos" for event in events[before:])
        gates[3].set()
        thread.join(20)
        assert not thread.is_alive() and result == [("replied", "external two")]
        wait_until(lambda: not controller.agent.session_in_use_elsewhere(), what="the second lease release")
        assert controller.agent.cfg["todo_tool"] == {"enabled": False}
        assert all(PROMPT not in request["instructions"] for request in srv.requests[2:4])

        thread, result = start_external("external three")
        before = len(events)
        with controller.lock:
            controller._consume_journal()
        assert controller.agent.cfg["todo_tool"] == {"enabled": True}
        assert "todo" in {tool["name"] for tool in controller.agent.tools}
        assert prompt_plan(controller.agent.prompt) == plan
        new_events = events[before:]
        assert any(event["type"] == "external" for event in new_events)
        assert not any(event["type"] == "todos" for event in new_events)
        external = next(event for event in new_events if event["type"] == "external")
        assert external["state"]["todos"] == plan and external["state"]["todos_error"] is False
        gates[4].set()
        thread.join(20)
        assert not thread.is_alive() and result == [("replied", "external three")]
        wait_until(lambda: not controller.agent.session_in_use_elsewhere(), what="the third lease release")
        assert prompt_plan(srv.requests[4]["instructions"]) == plan

        config_path = controller.dir / "config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["todo_tool"] = {"enabled": False}
        config_path.write_text(json.dumps(config), encoding="utf-8")
        controller.agent.refresh_todo_tool()
        assert controller.agent.cfg["todo_tool"] == {"enabled": False}
        assert "todo" not in {tool["name"] for tool in controller.agent.tools}
        assert PROMPT not in controller.agent.prompt
        config.pop("todo_tool")
        config_path.write_text(json.dumps(config), encoding="utf-8")
        controller.agent.refresh_todo_tool()
        assert controller.agent.cfg["todo_tool"] == {"enabled": True}
        assert prompt_plan(controller.agent.prompt) == plan
        assert not any(event["type"] == "todos" for event in events)
    finally:
        for gate in gates:
            gate.set()
        client.close()
        srv.close()


def test_todo_sync_refreshes_after_external_turn_and_local_turn_guard(tmp_path):
    plan = [plan_item("a", "Synced plan", "in_progress")]
    srv = FakeResponses([[say("external done")]])
    try:
        h = make_session(tmp_path, srv.url, status_line=False, auth="none")
        todotool.run(h, {"action": "replace", "todos": plan})
        web = start_agent(h)
        other = start_agent(h)
        assert web.cfg["todo_tool"] == {"enabled": True}
        config_path = h / "config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["todo_tool"] = {"enabled": False}
        config_path.write_text(json.dumps(config), encoding="utf-8")
        assert other.submit("external") == ("replied", "external done")
        assert web.cfg["todo_tool"] == {"enabled": True}
        assert web.sync() is True
        assert web.cfg["todo_tool"] == {"enabled": False}
        assert "todo" not in {tool["name"] for tool in web.tools}
        assert PROMPT not in web.prompt
        config["todo_tool"] = {"enabled": True}
        config_path.write_text(json.dumps(config), encoding="utf-8")
        with web._session_lock():
            web.refresh_todo_tool()
            assert web.cfg["todo_tool"] == {"enabled": False}
        web.refresh_todo_tool()
        assert web.cfg["todo_tool"] == {"enabled": True}
        assert prompt_plan(web.prompt) == plan
    finally:
        srv.close()


def test_todo_anthropic_raw_duplicate_fields_thinking_blocks_and_history(tmp_path, monkeypatch):
    key = "FH_TODO_ANTHROPIC_KEY"
    monkeypatch.setenv(key, "sk-ant-test")
    plan = [plan_item("start", "Keep this", "in_progress")]
    dup_top = ('{"action":"replace","todos":[{"id":"x","title":"Overwrite","status":"completed"}],'
               '"action":"replace"}')
    dup_nested = ('{"action":"replace","todos":'
                  '[{"id":"x","title":"Overwrite","title":"Again","status":"pending"}]}')
    first = [plan_item("a", "Alpha", "in_progress")]
    second = plan_item("b", "Beta")
    srv = FakeAnthropic([
        [thinking("First thought.", "sig-1"), thinking("Second thought.", "sig-2"),
         {"type": "tool_use_raw", "id": "toolu_todo_dup_top", "name": "todo",
          "pieces": [dup_top[:20], dup_top[20:50], dup_top[50:]]},
         {"type": "tool_use_raw", "id": "toolu_todo_dup_nested", "name": "todo",
          "pieces": [dup_nested[:15], dup_nested[15:]]}],
        [anthropic_text("rejected")],
        [tool_use("todo", 1, action="replace", todos=first),
         tool_use("todo", 2, action="upsert", todos=[second])],
        [anthropic_text("saved")],
    ])
    h = make_session(tmp_path, srv.url, provider="anthropic", model="claude-opus-5-5",
                     api_key_env=key, pricing_per_token=None, status_line=False)
    try:
        todotool.run(h, {"action": "replace", "todos": plan})
        before = (h / "todos.json").read_bytes()
        a = start_agent(h)
        assert a.submit("bad calls") == ("replied", "rejected")
        assert (h / "todos.json").read_bytes() == before
        errors = [row for row in journal(h) if row.get("kind") == "tool_error" and row.get("tool") == "todo"]
        assert {row["call_id"] for row in errors} == {"toolu_todo_dup_top", "toolu_todo_dup_nested"}
        assert not [row for row in journal(h) if row.get("kind") == "tool_result" and row.get("tool") == "todo"]
        follow_up = srv.requests[1]
        assistant = next(message for message in follow_up["messages"] if message["role"] == "assistant")
        content = assistant["content"]
        assert thinking("First thought.", "sig-1") in content
        assert thinking("Second thought.", "sig-2") in content
        tool_uses = [block for block in content if block.get("type") == "tool_use"]
        assert {block["id"] for block in tool_uses} == {"toolu_todo_dup_top", "toolu_todo_dup_nested"}
        assert all(set(block) <= {"type", "id", "name", "input"} for block in tool_uses)
        results = [block for message in follow_up["messages"] if message["role"] == "user"
                   and isinstance(message.get("content"), list) for block in message["content"]
                   if isinstance(block, dict) and block.get("type") == "tool_result"]
        assert {block["tool_use_id"] for block in results} == {"toolu_todo_dup_top", "toolu_todo_dup_nested"}
        for block in results:
            receipt = json.loads(block["content"])
            assert receipt["status"] == "error" and receipt["error"]
        assert any(isinstance(message.get("content"), list)
                   and any(isinstance(block, dict) and "cache_control" in block
                           for block in message["content"])
                   for message in follow_up["messages"])
        assert a.submit("good calls") == ("replied", "saved")
        assert json.loads((h / "todos.json").read_text(encoding="utf-8")) == [first[0], second]
        last = srv.requests[3]
        assert not any(isinstance(message.get("content"), list)
                       and any(isinstance(block, dict) and "cache_control" in block
                               for block in message["content"])
                       for message in last["messages"])
        history = [message for message in last["messages"] if message["role"] == "assistant"]
        assert any(isinstance(message.get("content"), list)
                   and thinking("First thought.", "sig-1") in message["content"] for message in history)
        for body in srv.requests:
            assert "_todo_arguments" not in json.dumps(body)
        for path in (h / "transcript.json", h / "log" / "journal.jsonl"):
            assert "_todo_arguments" not in path.read_text(encoding="utf-8")
    finally:
        srv.close()


@pytest.mark.parametrize("stop", ["max_tokens", "model_context_window_exceeded"])
def test_todo_anthropic_cut_off_and_max_tokens_not_run(tmp_path, monkeypatch, stop):
    key = "FH_TODO_ANTHROPIC_KEY"
    monkeypatch.setenv(key, "sk-ant-test")
    plan = [plan_item("keep", "Keep", "pending")]
    replacement = [plan_item("cut", "Cut off", "completed")]
    srv = FakeAnthropic([([tool_use("todo", 1, action="replace", todos=replacement)], stop),
                         [anthropic_text("after cut")]])
    h = make_session(tmp_path, srv.url, provider="anthropic", model="claude-opus-5-5",
                     api_key_env=key, pricing_per_token=None, status_line=False)
    try:
        todotool.run(h, {"action": "replace", "todos": plan})
        before = (h / "todos.json").read_bytes()
        a = start_agent(h)
        assert a.submit("cut") == ("replied", "after cut")
        assert (h / "todos.json").read_bytes() == before
        errors = [row for row in journal(h) if row.get("kind") == "tool_error" and row.get("tool") == "todo"]
        assert len(errors) == 1 and errors[0]["call_id"] == "toolu_todo_1"
        assert not [row for row in journal(h) if row.get("kind") == "tool_result" and row.get("tool") == "todo"]
        results = [block for message in srv.requests[1]["messages"] if message["role"] == "user"
                   and isinstance(message.get("content"), list) for block in message["content"]
                   if isinstance(block, dict) and block.get("type") == "tool_result"]
        assert len(results) == 1 and results[0]["tool_use_id"] == "toolu_todo_1"
        receipt = json.loads(results[0]["content"])
        assert receipt["status"] == "error" and isinstance(receipt.get("error"), str) and receipt["error"].strip()
    finally:
        srv.close()
