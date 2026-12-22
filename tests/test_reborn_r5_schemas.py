"""R.5 served schemas describe real authenticated payloads, including legacy journals."""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

from jsonschema import Draft202012Validator
import pytest

from fakes import FakeResponses, call, say
from freehand import session
import test_subagent as subagent_fixtures
import test_workbench as wb
from waiting import wait_until

client = wb.client
relay = subagent_fixtures.relay
relay_gate = subagent_fixtures.relay_gate
SCHEMA_NAMES = {"overview", "session_state", "timeline", "connections", "todos", "jobs", "usage",
                "sse_envelope"}


def _document(client, name: str) -> dict:
    status, document = client.request(f"/api/schemas/{name}")
    assert status == 200
    Draft202012Validator.check_schema(document)
    return document


def _validate(client, name: str, payload) -> None:
    validator = Draft202012Validator(_document(client, name))
    errors = sorted(validator.iter_errors(payload), key=lambda error: list(error.path))
    # * Instance values can contain asset tickets; report only stable schema locations and rule names.
    details = [(list(error.path), error.validator) for error in errors]
    assert not details, details


def _refs(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "$ref":
                yield item
            else:
                yield from _refs(item)
    elif isinstance(value, list):
        for item in value:
            yield from _refs(item)


def test_authenticated_schema_documents_are_valid_and_local(client):
    """Both read routes serve eight standalone Draft 2020-12 documents and reject bad auth and ids."""
    for path in ("/api/schemas", "/api/schemas/overview"):
        assert client.request(path, token=False)[0] == 403
        assert client.request(path, headers={"Authorization": "Bearer wrong"})[0] == 403
    assert client.request("/api/schemas/not-a-schema")[0] == 404
    assert client.request("/api/schemas/overview/extra")[0] == 404

    status, collection = client.request("/api/schemas")
    assert status == 200 and set(collection["schemas"]) == SCHEMA_NAMES
    identities = set()
    for name in sorted(SCHEMA_NAMES):
        document = _document(client, name)
        assert document == collection["schemas"][name]
        assert document["$schema"] == "https://json-schema.org/draft/2020-12/schema"
        assert document["$id"] == f"urn:freehand:api:schema:{name}"
        identities.add(document["$id"])
        for ref in _refs(document):
            assert isinstance(ref, str) and ref.startswith("#/$defs/")
            assert ref.removeprefix("#/$defs/") in document["$defs"]
    assert len(identities) == len(SCHEMA_NAMES)


@pytest.fixture
def realistic_session(client):
    """Run a real HTTP turn through file, shell and todo tools against the offline provider."""
    server = FakeResponses([
        [call("write_file", 1, description="Write note", path="note.txt", content="schema-ok\n"),
         call("bash", 2, command="cat note.txt"),
         call("todo", 3, action="replace", todos=[
             {"id": "schema", "title": "Validate payloads", "status": "in_progress",
              "note": "Exercise the real snapshot"},
         ])],
        [say("Schema turn complete")],
    ])
    session.save_setting("api_base", server.url)
    sid = wb.create(client)
    seen = []
    client.events(sid, seen)
    try:
        status, body = client.request(f"/api/sessions/{sid}/message", {"text": "Exercise schema tools"})
        assert status == 200, body
        wait_until(lambda: any(event["type"] == "idle" for event in seen), what="the schema turn")
        yield sid
    finally:
        server.close()


def test_overview_and_usage_payloads_match_served_schemas(client, realistic_session):
    """Nonempty real overview and usage rows validate against the documents returned by the server."""
    status, overview = client.request("/api/state")
    assert status == 200 and realistic_session in {row["id"] for row in overview["sessions"]}
    _validate(client, "overview", overview)
    status, usage = client.request("/api/workbench/usage")
    assert status == 200 and realistic_session in {row["id"] for row in usage["items"]}
    _validate(client, "usage", usage)


def test_session_history_tools_todos_and_jobs_match_served_schemas(client, realistic_session):
    """The real session snapshot and its embedded timeline, plan and job arrays share their schemas."""
    assert client.request("/api/sessions/..")[0] == 404
    assert client.request("/api/sessions/" + "0" * 32)[0] == 404
    status, payload = client.request(f"/api/sessions/{realistic_session}")
    assert status == 200
    names = {entry.get("name") for entry in payload["history"] if entry.get("type") == "tool"}
    assert {"write_file", "bash", "todo"} <= names
    _validate(client, "timeline", payload["history"])
    _validate(client, "session_state", payload)
    state = payload["state"]
    todos = {key: state[key] for key in ("todos", "todos_error", "todos_preserved")}
    assert todos["todos"] and todos["todos"][0]["id"] == "schema"
    _validate(client, "todos", todos)
    jobs = {"jobs": state["background_jobs"], "bash_jobs": state["bash_jobs"]}
    _validate(client, "jobs", jobs)


def test_both_connection_payload_forms_match_served_schema(client, realistic_session):
    """The workbench overview and session picker are two real forms of one connections schema."""
    status, overview = client.request("/api/workbench/connections")
    assert status == 200 and "active" in overview and "presets" in overview
    _validate(client, "connections", overview)
    status, picker = client.request(f"/api/sessions/{realistic_session}/connections")
    assert status == 200 and picker["items"]
    _validate(client, "connections", picker)


def _read_multiplex_hello(client, sid: str) -> dict:
    status, body = client.request("/api/events/ticket", {"sessions": {
        sid: {"event_cursor": None, "jobs_cursor": None},
    }})
    assert status == 200, status
    query = urllib.parse.urlencode({"ticket": body["ticket"]})
    request = urllib.request.Request(f"{client.base}/api/events?{query}")
    try:
        response = urllib.request.urlopen(request, timeout=20)
    except urllib.error.HTTPError as exc:
        raise AssertionError(f"Multiplex hello returned HTTP {exc.code}") from None
    except OSError as exc:
        raise AssertionError(f"Multiplex hello failed with {type(exc).__name__}") from None
    with response:
        for line in response:
            if line.startswith(b"data: "):
                return json.loads(line[6:])
    raise AssertionError("Multiplex stream ended before its hello frame")


def test_real_background_jobs_and_multiplex_hello_match_served_schemas(
        client, relay, relay_gate):
    """A held real child supplies nonempty job snapshots; only the hello shape is checked here."""
    server = FakeResponses([
        [call("subagent", 1, description="Hold job", prompt="Hold for schema", model="route",
              background=True)],
        [say("Background started")],
    ])
    session.save_setting("api_base", server.url)
    route = {"route": {"provider": "Pi", "model": "pi/model"}}
    session.save_setting("subagent", subagent_fixtures.relay_config(relay.script, route, audit="off"))
    sid = wb.create(client)
    seen = []
    client.events(sid, seen)
    child = None
    try:
        status, body = client.request(f"/api/sessions/{sid}/message", {"text": "Start background work"})
        assert status == 200, body
        wait_until(lambda: any(event["type"] == "idle" for event in seen), what="the parent turn")
        child = relay_gate.next()
        status, payload = client.request(f"/api/sessions/{sid}")
        assert status == 200
        state = payload["state"]
        jobs = {"jobs": state["background_jobs"], "bash_jobs": state["bash_jobs"]}
        assert jobs["jobs"] and jobs["jobs"][0]["job_id"]
        _validate(client, "jobs", jobs)
        hello = _read_multiplex_hello(client, sid)
        assert hello["type"] == "hello" and hello["session_id"] == sid and hello["jobs"]
        _validate(client, "sse_envelope", hello)
    finally:
        if child is not None:
            relay_gate.release(child["pid"])
        controller = client.hub.controllers.get(sid)
        if controller is not None:
            controller.agent.cancel()
        server.close()


@pytest.mark.parametrize("schema_name", ["timeline", "session_state"])
@pytest.mark.parametrize("turn_end", [
    {"ts": 2, "kind": "turn_end", "summary": "Legacy stop"},
    {"ts": 2, "kind": "turn_end", "status": "error", "summary": None},
], ids=["missing-status", "null-summary"])
def test_legacy_turn_end_payloads_match_served_schemas(client, schema_name, turn_end):
    """Missing status and explicit null summary remain representable in real legacy HTTP history."""
    sid = wb.create(client)
    controller = client.hub.controller(sid)
    directory = controller.dir
    controller.agent.cancel()
    client.hub.controllers.pop(sid, None)
    rows = [{"ts": 1, "kind": "user", "text": "Legacy turn", "images": 0}, turn_end]
    (directory / "log" / "journal.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    status, payload = client.request(f"/api/sessions/{sid}")
    assert status == 200
    events = [entry for entry in payload["history"] if entry.get("type") == "turn_end"]
    assert len(events) == 1 and {"type", "status", "summary"} <= events[0].keys()
    _validate(client, schema_name, payload["history"] if schema_name == "timeline" else payload)
