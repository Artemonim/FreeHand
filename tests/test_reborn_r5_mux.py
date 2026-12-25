"""R.5 multiplexed SSE contracts exercised through the real local HTTP service."""
from __future__ import annotations

import http.client
import json
from pathlib import Path
import threading
import urllib.parse
import urllib.request

from jsonschema import Draft202012Validator
import pytest

from fakes import FakeResponses, call, say
from freehand import server, session
from freehand.api import mux
import test_subagent as subagent_fixtures
import test_workbench as wb
from waiting import wait_until

client = wb.client
relay = subagent_fixtures.relay
relay_gate = subagent_fixtures.relay_gate


@pytest.fixture(autouse=True)
def _cleanup_controllers(client):
    yield
    for controller in list(client.hub.controllers.values()):
        controller.agent.cancel()


@pytest.fixture
def schema_validators(client):
    validators = {}
    for name in ("sse_envelope", "jobs"):
        status, document = client.request(f"/api/schemas/{name}")
        assert status == 200
        Draft202012Validator.check_schema(document)
        validators[name] = Draft202012Validator(document)
    return validators


def _request(client, method, path, body=None, *, headers=None, auth=True, content_type="application/json"):
    """Make one finite HTTP request without following a successful SSE response body."""
    target = urllib.parse.urlsplit(client.base)
    connection = http.client.HTTPConnection(target.hostname, target.port, timeout=10)
    sent = {"Authorization": f"Bearer {client.hub.token}"} if auth else {}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        sent["Content-Type"] = content_type
    sent.update(headers or {})
    try:
        connection.request(method, path, body=data, headers=sent)
        response = connection.getresponse()
        raw = response.read()
        payload = json.loads(raw) if raw.startswith((b"{", b"[")) else {"text": raw.decode("utf-8", "replace")}
        return response.status, payload, dict(response.getheaders())
    finally:
        connection.close()


def _ticket(client, sessions):
    status, body = client.request("/api/events/ticket", {"sessions": sessions})
    assert status == 200, status
    assert set(body) == {"ticket", "expires_in"} and body["ticket"]
    return body["ticket"]


def _cursor(event=None, jobs=None):
    return {"event_cursor": event, "jobs_cursor": jobs}


class _Stream:
    """A real SSE response whose reads have a finite socket deadline."""

    def __init__(self, client, path, *, headers=None, multiplex=True):
        request = urllib.request.Request(client.base + path, headers=headers or {})
        self.response = urllib.request.urlopen(request, timeout=10)
        self.multiplex = multiplex
        assert self.response.status == 200
        assert self.response.headers["Content-Type"] == "text/event-stream; charset=utf-8"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.response.close()

    def read(self):
        lines = []
        while True:
            raw = self.response.readline()
            if not raw:
                raise AssertionError("SSE stream ended before the expected frame")
            line = raw.decode("utf-8").rstrip("\r\n")
            if not line:
                if lines:
                    break
                continue
            if line.startswith(":"):
                continue
            lines.append(line)
        if self.multiplex:
            assert not any(line.startswith("id:") for line in lines), lines
        data = [line[6:] for line in lines if line.startswith("data: ")]
        assert len(data) == 1, lines
        return json.loads(data[0]), lines


def _open_mux(client, ticket, *, headers=None, extra_query=None):
    query = {"ticket": ticket, **(extra_query or {})}
    return _Stream(client, f"/api/events?{urllib.parse.urlencode(query)}", headers=headers)


def _validate(validators, frame):
    errors = list(validators["sse_envelope"].iter_errors(frame))
    details = [(list(error.path), error.validator) for error in errors]
    assert not details, details


def _job(number, *, revision=1, state="running", status="running"):
    return {
        "type": "subagent_job", "job_id": f"job_{number:032x}", "parent_call_id": "call_parent",
        "parent_turn": 1, "call_id": "call_child", "background": True, "description": "schema job",
        "index": 0, "route": "test-route", "mode": "read_only", "cwd": "C:/work",
        "revision": revision, "state": state, "status": status,
    }


def _emit(controller, channel, marker):
    if channel == "jobs":
        event = _job(marker)
    else:
        event = {"type": "text", "delta": "x", "marker": marker}
    # * A forged payload identity must never replace the identity bound to the ticket.
    controller.emit({**event, "session_id": "forged-session"})


def _read_until(stream, validators, predicate, limit=30):
    frames = []
    for _ in range(limit):
        frame, _lines = stream.read()
        _validate(validators, frame)
        frames.append(frame)
        if predicate(frame):
            return frames, frame
    raise AssertionError("SSE stream did not produce the expected frame within the deterministic bound")


def _wait_for_turn(client, sid):
    def finished():
        status, payload = client.request(f"/api/sessions/{sid}")
        return (status == 200 and not payload["state"]["busy"]
                and any(event.get("type") == "assistant" for event in payload["history"]))

    wait_until(finished, 20.0, "the real HTTP turn")


def test_ticket_post_checks_browser_auth_and_rejects_whole_invalid_bindings(client):
    first, second = wb.create(client), wb.create(client)
    valid = {first: _cursor(), second: _cursor(0, 10**16 - 1)}
    path = "/api/events/ticket"
    for kwargs in (
        {"auth": False},
        {"headers": {"Authorization": "Bearer wrong"}},
        {"headers": {"Host": "evil.example"}},
        {"headers": {"Origin": "https://evil.example"}},
        {"content_type": "text/plain"},
    ):
        status, _body, _headers = _request(client, "POST", path, {"sessions": valid}, **kwargs)
        assert status == 403
    assert not client.hub.mux_tickets

    scope = urllib.parse.quote(f"/api/sessions/{first}/", safe="")
    legacy = client.request(f"/api/ticket?scope={scope}")[1]["ticket"]
    status, _body, _headers = _request(
        client, "POST", f"{path}?{urllib.parse.urlencode({'ticket': legacy})}", {"sessions": valid}, auth=False)
    assert status == 403 and not client.hub.mux_tickets

    invalid_bodies = [
        None, [], {}, {"sessions": {}}, {"sessions": []}, {"sessions": valid, "extra": True},
        {"sessions": {"": _cursor()}},
        {"sessions": {first: {"event_cursor": None}}},
        {"sessions": {first: {**_cursor(), "extra": 0}}},
    ]
    for value in (True, False, "0", 0.0, -1, 10**16):
        invalid_bodies.append({"sessions": {first: _cursor(value, None)}})
        invalid_bodies.append({"sessions": {first: _cursor(None, value)}})
    for body in invalid_bodies:
        # * JSON null is sent explicitly here; the helper's None means no body for other routes.
        data = json.dumps(body).encode()
        target = urllib.parse.urlsplit(client.base)
        connection = http.client.HTTPConnection(target.hostname, target.port, timeout=10)
        try:
            connection.request("POST", path, body=data, headers={
                "Authorization": f"Bearer {client.hub.token}", "Content-Type": "application/json"})
            response = connection.getresponse()
            payload = json.loads(response.read())
            assert response.status == 400 and payload["code"] == "error"
        finally:
            connection.close()
    assert not client.hub.mux_tickets

    missing = "0" * 32
    for bad in (missing, "../outside"):
        status, _body, _headers = _request(
            client, "POST", path, {"sessions": {first: _cursor(), bad: _cursor()}})
        assert status == 404
        assert not client.hub.mux_tickets
    closed = wb.create(client)
    assert client.request(f"/api/sessions/{closed}/delete", {})[0] == 200
    status, _body, _headers = _request(
        client, "POST", path, {"sessions": {first: _cursor(), closed: _cursor()}})
    assert status == 404 and not client.hub.mux_tickets

    status, body, _headers = _request(
        client, "POST", path, {"sessions": valid}, headers={"Origin": client.base})
    assert status == 200, (status, body.get("code"), body.get("error"), body.get("detail"))
    assert body["expires_in"] == 120.0
    with _open_mux(client, body["ticket"]) as stream:
        hellos = [stream.read()[0] for _ in range(2)]
        assert [frame["session_id"] for frame in hellos] == [first, second]


def test_stream_ticket_ttl_single_use_and_setup_rollback(client, monkeypatch):
    sid = wb.create(client)
    now = [2_000_000_000.0]
    monkeypatch.setattr(server.time, "time", lambda: now[0])
    ticket = _ticket(client, {sid: _cursor()})
    path = f"/api/events?{urllib.parse.urlencode({'ticket': ticket})}"
    for headers in ({"Host": "evil.example"}, {"Origin": "https://evil.example"}):
        assert _request(client, "GET", path, headers=headers)[0] == 403
    assert _request(client, "GET", "/api/events")[0] == 403

    now[0] += 120.0 - 0.001
    with _open_mux(client, ticket) as stream:
        assert stream.read()[0]["type"] == "hello"
    assert _request(client, "GET", path)[0] == 403

    expired = _ticket(client, {sid: _cursor()})
    now[0] += 120.0
    expired_path = f"/api/events?{urllib.parse.urlencode({'ticket': expired})}"
    assert _request(client, "GET", expired_path)[0] == 403

    rollback_sid, rollback_neighbor = wb.create(client), wb.create(client)
    stale = _ticket(client, {rollback_sid: _cursor(), rollback_neighbor: _cursor()})
    assert client.request(f"/api/sessions/{rollback_neighbor}/delete", {})[0] == 200
    stale_path = f"/api/events?{urllib.parse.urlencode({'ticket': stale})}"
    status, payload, headers = _request(client, "GET", stale_path)
    assert status == 404 and payload["code"] == "error"
    assert not headers["Content-Type"].startswith("text/event-stream")
    assert not client.hub.controller(rollback_sid).channels.has_subscribers()
    assert _request(client, "GET", stale_path)[0] == 403


def test_two_sessions_replay_independent_channels_and_ring_gaps(client, schema_validators):
    first, second = wb.create(client), wb.create(client)
    one, two = client.hub.controller(first), client.hub.controller(second)
    for controller, offset in ((one, 0), (two, 100)):
        _emit(controller, "events", 1 + offset)
        _emit(controller, "jobs", 1 + offset)
        _emit(controller, "events", 2 + offset)

    bindings = {first: _cursor(1, 0), second: _cursor(None, 1)}
    forged_map = json.dumps({first: _cursor(999, 999), second: _cursor(999, 999)})
    with _open_mux(client, _ticket(client, bindings), headers={"Last-Event-ID": forged_map},
                   extra_query={"after": 999, "jobs_after": 999}) as stream:
        frames = []
        for _ in range(4):
            frame, _lines = stream.read()
            _validate(schema_validators, frame)
            frames.append(frame)
        hello_one, hello_two, replayed_job, replayed_event = frames
        assert hello_one["type"] == hello_two["type"] == "hello"
        assert hello_one["session_id"] == first and hello_two["session_id"] == second
        assert (hello_one["event_cursor"], hello_one["jobs_cursor"]) == (2, 1)
        assert hello_one["events_resumed"] and hello_one["jobs_resumed"]
        assert not hello_one["events_resync"] and not hello_one["jobs_resync"]
        assert not hello_two["events_resumed"] and hello_two["jobs_resumed"]
        assert replayed_job["type"] == "subagent_job" and replayed_job["channel"] == "jobs"
        assert replayed_job["session_id"] == first and replayed_job["seq"] == 2
        assert replayed_event["marker"] == 2 and replayed_event["session_id"] == first
        assert replayed_event["seq"] == 3 and replayed_event["event_cursor"] == 2

        _emit(one, "events", 3)
        _emit(two, "events", 103)
        live = []
        for _ in range(2):
            frame, _lines = stream.read()
            _validate(schema_validators, frame)
            live.append(frame)
        assert {(frame["session_id"], frame["marker"]) for frame in live} == {(first, 3), (second, 103)}
        assert all(frame["session_id"] != "forged-session" for frame in live)

    for marker in range(4, 505):
        _emit(one, "events", marker)
    for marker in range(102, 603):
        _emit(two, "jobs", marker)
    status, snapshot_two = client.request(f"/api/sessions/{second}")
    assert status == 200 and snapshot_two["event_cursor"] == 3 and snapshot_two["jobs_cursor"] == 502

    gaps = {first: _cursor(3, 1), second: _cursor(3, 1)}
    with _open_mux(client, _ticket(client, gaps)) as stream:
        hello_one, _lines = stream.read()
        hello_two, _lines = stream.read()
        _validate(schema_validators, hello_one)
        _validate(schema_validators, hello_two)
        assert hello_one["events_resync"] and not hello_one["events_resumed"]
        assert hello_one["jobs_resumed"] and not hello_one["jobs_resync"]
        assert hello_two["jobs_resync"] and not hello_two["jobs_resumed"]
        assert hello_two["events_resumed"] and not hello_two["events_resync"]
        _emit(one, "events", 1001)
        _emit(two, "events", 1002)
        following = [stream.read()[0] for _ in range(2)]
        assert {(frame["session_id"], frame["marker"]) for frame in following} == {
            (first, 1001), (second, 1002)}


def test_legacy_stream_keeps_last_event_id_priority_and_id_frames(client):
    sid = wb.create(client)
    controller = client.hub.controller(sid)
    controller.emit({"type": "text", "delta": "x", "marker": 1})
    controller.emit({"type": "text", "delta": "x", "marker": 2})
    path = f"/api/sessions/{sid}/events?{urllib.parse.urlencode({'after': 2, 'jobs_after': 0})}"
    headers = {"Authorization": f"Bearer {client.hub.token}", "Last-Event-ID": "1"}
    with _Stream(client, path, headers=headers, multiplex=False) as stream:
        hello, _lines = stream.read()
        replayed, lines = stream.read()
        assert hello["type"] == "hello" and hello["resumed"] is True and hello["seq"] == 1
        assert replayed["marker"] == 2 and replayed["seq"] == 2
        assert "id: 2" in lines and "channel" not in replayed and "event_cursor" not in replayed

    ticket = _ticket(client, {sid: _cursor()})
    legacy_path = f"/api/sessions/{sid}/events?{urllib.parse.urlencode({'ticket': ticket})}"
    assert _request(client, "GET", legacy_path, auth=False)[0] == 403


def test_live_rewind_without_legacy_listener_preserves_neighbor(client, schema_validators):
    provider = FakeResponses([[say("reply")]])
    session.save_setting("api_base", provider.url)
    sid, neighbor = wb.create(client), wb.create(client)
    try:
        assert client.request(f"/api/sessions/{sid}/message", {"text": "turn"})[0] == 200
        _wait_for_turn(client, sid)
        controller = client.hub.controller(sid)
        other = client.hub.controller(neighbor)
        assert not controller.listeners and not other.listeners
        bindings = {sid: _cursor(), neighbor: _cursor()}
        with _open_mux(client, _ticket(client, bindings)) as stream:
            hello, _lines = stream.read()
            neighbor_hello, _lines = stream.read()
            _validate(schema_validators, hello)
            _validate(schema_validators, neighbor_hello)
            old = _cursor(hello["event_cursor"], hello["jobs_cursor"])
            status, rewound = client.request(f"/api/sessions/{sid}/rewind", {"n": 0, "what": "conversation"})
            assert status == 200 and rewound["conversation"] is True
            frames = []
            for _ in range(3):
                frame, _lines = stream.read()
                _validate(schema_validators, frame)
                frames.append(frame)
            assert all(frame["session_id"] == sid for frame in frames)
            markers = {(frame["type"], frame.get("channel"), frame.get("reason")) for frame in frames}
            assert ("resync", "events", "rewind") in markers
            assert ("resync", "jobs", "rewind") in markers
            external = next(frame for frame in frames if frame["type"] == "external")
            assert external["channel"] == "events" and external["history"] == []
            assert not controller.listeners

            status, neighbor_snapshot = client.request(f"/api/sessions/{neighbor}")
            assert status == 200
            assert neighbor_snapshot["event_cursor"] == neighbor_hello["event_cursor"]
            assert neighbor_snapshot["jobs_cursor"] == neighbor_hello["jobs_cursor"]
            _emit(other, "events", 2001)
            _emit(controller, "events", 2002)
            following = [stream.read()[0] for _ in range(2)]
            assert {(frame["session_id"], frame["marker"]) for frame in following} == {
                (neighbor, 2001), (sid, 2002)}

        with _open_mux(client, _ticket(client, {sid: old, neighbor: _cursor(
                neighbor_snapshot["event_cursor"], neighbor_snapshot["jobs_cursor"])})) as stream:
            gap, _lines = stream.read()
            unaffected, _lines = stream.read()
            assert gap["events_resync"] and gap["jobs_resync"]
            assert not unaffected["events_resync"] and not unaffected["jobs_resync"]
    finally:
        provider.close()


def test_real_subscription_overflow_is_bounded_and_recovers_per_channel(client, schema_validators):
    first, second = wb.create(client), wb.create(client)
    one, two = client.hub.controller(first), client.hub.controller(second)
    subscription = mux.MultiplexSubscription()
    try:
        subscription.attach(one, first, None, None)
        subscription.attach(two, second, None, None)
        assert subscription.next_frame(0)["type"] == "hello"
        assert subscription.next_frame(0)["type"] == "hello"

        for marker in range(1, 257):
            _emit(one, "events", marker)
        frame = subscription.next_frame(0)
        assert frame["type"] == "text" and frame["marker"] == 1
        _emit(one, "events", 257)
        frame = subscription.next_frame(0)
        assert frame["type"] == "text" and frame["marker"] == 2
        _emit(one, "events", 258)
        _emit(one, "events", 259)
        overflow = subscription.next_frame(0)
        _validate(schema_validators, overflow)
        assert overflow == {"type": "resync", "session_id": first, "channel": "events", "reason": "overflow"}

        _emit(one, "jobs", 301)
        _emit(two, "events", 401)
        surviving = [subscription.next_frame(0) for _ in range(2)]
        for frame in surviving:
            _validate(schema_validators, frame)
        assert {(frame["session_id"], frame["channel"]) for frame in surviving} == {
            (first, "jobs"), (second, "events")}
        _emit(one, "events", 302)
        _emit(two, "events", 402)
        neighbor_frame = subscription.next_frame(0)
        assert neighbor_frame["session_id"] == second and neighbor_frame["marker"] == 402
        last_jobs = next(frame["jobs_cursor"] for frame in surviving if frame["session_id"] == first)
        last_neighbor = neighbor_frame["event_cursor"]
    finally:
        subscription.close()

    status, refreshed = client.request(f"/api/sessions/{first}")
    assert status == 200
    recovered = mux.MultiplexSubscription()
    try:
        recovered.attach(one, first, refreshed["event_cursor"], last_jobs)
        recovered.attach(two, second, last_neighbor, 0)
        hello_one = recovered.next_frame(0)
        hello_two = recovered.next_frame(0)
        _validate(schema_validators, hello_one)
        _validate(schema_validators, hello_two)
        assert not hello_one["events_resync"] and not hello_one["jobs_resync"]
        assert not hello_two["events_resync"] and not hello_two["jobs_resync"]
        _emit(one, "events", 501)
        _emit(two, "events", 502)
        frames = [recovered.next_frame(0) for _ in range(2)]
        assert {(frame["session_id"], frame["marker"]) for frame in frames} == {(first, 501), (second, 502)}
    finally:
        recovered.close()


def test_real_subagent_job_live_replay_and_lifecycle_schema_scope(
        client, relay, relay_gate, schema_validators):
    provider = FakeResponses([
        [call("subagent", 1, description="Hold job", prompt="Hold for mux", model="route", background=True)],
        [say("Background started")],
    ])
    session.save_setting("api_base", provider.url)
    route = {"route": {"provider": "Pi", "model": "pi/model"}}
    session.save_setting("subagent", subagent_fixtures.relay_config(relay.script, route, audit="off"))
    sid = wb.create(client)
    child = None
    released = False
    try:
        assert client.request(f"/api/sessions/{sid}/message", {"text": "Start background work"})[0] == 200

        def ready():
            status, payload = client.request(f"/api/sessions/{sid}")
            return status == 200 and not payload["state"]["busy"] and payload["state"]["background_jobs"]

        wait_until(ready, 20.0, "the real background child")
        child = relay_gate.next()
        with _open_mux(client, _ticket(client, {sid: _cursor()})) as stream:
            hello, _lines = stream.read()
            _validate(schema_validators, hello)
            assert hello["jobs"] and hello["jobs"][0]["job_id"]
            job_id = hello["jobs"][0]["job_id"]
            relay_gate.release(child["pid"])
            released = True
            _frames, live = _read_until(stream, schema_validators, lambda frame: (
                frame.get("type") == "subagent_job" and frame.get("job_id") == job_id
                and frame.get("state") == "terminal"))
            assert live["session_id"] == sid and live["channel"] == "jobs" and live["status"] == "ok"
            replay_from = _cursor(hello["event_cursor"], hello["jobs_cursor"])

        with _open_mux(client, _ticket(client, {sid: replay_from})) as stream:
            _frames, replayed = _read_until(stream, schema_validators, lambda frame: (
                frame.get("type") == "subagent_job" and frame.get("job_id") == job_id
                and frame.get("state") == "terminal"))
            assert replayed["session_id"] == sid and replayed["jobs_cursor"] == live["jobs_cursor"]

        envelope = schema_validators["sse_envelope"]
        for field, value in (("state", "bogus-lifecycle"), ("status", "bogus-lifecycle"),
                             ("status", "detached")):
            bogus = {**live, field: value}
            assert list(envelope.iter_errors(bogus)), (field, value)
            shared = {key: item for key, item in bogus.items()
                      if key not in {"session_id", "channel", "jobs_cursor", "seq"}}
            document = {"jobs": [shared], "bash_jobs": []}
            assert not list(schema_validators["jobs"].iter_errors(document)), (field, value)
    finally:
        if child is not None and not released:
            relay_gate.release(child["pid"])
        controller = client.hub.controllers.get(sid)
        if controller is not None:
            controller.agent.cancel()
        provider.close()


def test_active_get_title_reads_survive_meta_permission_and_malformed_transcript(client, monkeypatch):
    provider = FakeResponses([[say("reply")]])
    session.save_setting("api_base", provider.url)
    sid = wb.create(client)
    try:
        assert client.request(f"/api/sessions/{sid}/message", {"text": "turn"})[0] == 200
        _wait_for_turn(client, sid)
    finally:
        provider.close()
    controller = client.hub.controller(sid)
    session.set_title(controller.dir, "TITLE_HEADER_7F3A")
    meta = controller.dir / ".state" / "meta.json"
    original = Path.read_text

    def read_text(path, *args, **kwargs):
        if path == meta:
            raise PermissionError("metadata read denied at the OS boundary")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    status, payload = client.request(f"/api/sessions/{sid}")
    assert status == 200 and payload["state"]["title"] == "TITLE_HEADER_7F3A"

    header_path = controller.dir / "session.json"
    header = json.loads(header_path.read_text(encoding="utf-8"))
    header.pop("title", None)
    header_path.write_text(json.dumps(header), encoding="utf-8")
    (controller.dir / "transcript.json").write_text("{malformed", encoding="utf-8")
    recovered = {"items": [{"role": "user", "content": "TITLE_RECOVERED_9B2C"}]}
    (controller.dir / ".state" / "transcript.last_good.json").write_text(
        json.dumps(recovered), encoding="utf-8")
    status, payload = client.request(f"/api/sessions/{sid}")
    assert status == 200 and payload["state"]["title"] == "TITLE_RECOVERED_9B2C"
    assert isinstance(payload["history"], list)


def test_active_get_title_recovers_after_transient_transcript_read_denial(client, monkeypatch):
    arrived, release = threading.Event(), threading.Event()

    def held(_body):
        arrived.set()
        assert release.wait(20)
        return [say("reply")]

    provider = FakeResponses([held])
    session.save_setting("api_base", provider.url)
    sid = wb.create(client)
    try:
        assert client.request(f"/api/sessions/{sid}/message", {"text": "QUESTION_TITLE_FALLBACK"})[0] == 200
        assert arrived.wait(20), "the active model request did not arrive"
        controller = client.hub.controller(sid)
        header = json.loads((controller.dir / "session.json").read_text(encoding="utf-8"))
        assert not header.get("title")
        transcript = controller.dir / "transcript.json"
        original = Path.read_text
        denied = []

        def read_text(path, *args, **kwargs):
            if path == transcript and not denied:
                denied.append(True)
                raise PermissionError("transcript read denied at the OS boundary")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read_text)
        status, payload = client.request(f"/api/sessions/{sid}")
        assert status == 200, payload
        assert payload["state"]["busy"] is True
        assert payload["state"]["title"] == ""
        assert denied == [True]
        status, payload = client.request(f"/api/sessions/{sid}")
        assert status == 200, payload
        assert payload["state"]["title"] == "QUESTION_TITLE_FALLBACK"
    finally:
        release.set()
        try:
            active = client.hub.controllers.get(sid)
            if active is not None:
                wait_until(lambda: not active.busy, 20.0, "the held turn")
        finally:
            provider.close()


def _ticket_payload_body(*, large=False):
    """Build a JSON sessions body sized in the small 150-400 B or ~32 KB range."""
    count = 415 if large else 3
    return json.dumps({
        "sessions": {
            f"{index:032x}": {"event_cursor": index, "jobs_cursor": index + 1}
            for index in range(count)
        }
    }).encode("utf-8")


def _ticket_rejection_cases(client, small_body, large_body):
    """Return (label, header overrides, body) cases with a single invalid request binding."""
    bearer = f"Bearer {client.hub.token}"
    return [
        ("missing-auth", {}, small_body),
        ("wrong-auth-small", {"Authorization": "Bearer wrong"}, small_body),
        ("wrong-auth-large", {"Authorization": "Bearer wrong"}, large_body),
        ("wrong-host-small", {"Authorization": bearer, "Host": "evil.example"}, small_body),
        ("wrong-host-large", {"Authorization": bearer, "Host": "evil.example"}, large_body),
        ("foreign-origin", {"Authorization": bearer, "Origin": "https://evil.example"}, small_body),
        ("wrong-content-type", {"Authorization": bearer, "Content-Type": "text/plain"}, small_body),
    ]


def _delayed_ticket_post(client, *, headers, content_length, body, label):
    """Send POST headers, await server response EOF/FIN, then send a late body segment.

    Returns (status, lower-case response headers dict, body bytes).
    """
    import socket

    port = urllib.parse.urlsplit(client.base).port
    request_headers = {
        "Host": f"127.0.0.1:{port}",
        "Content-Type": "application/json",
        **headers,
        "Content-Length": str(content_length),
    }
    lines = ["POST /api/events/ticket HTTP/1.1"]
    lines.extend(f"{name}: {value}" for name, value in request_headers.items())
    head = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")

    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    sock.settimeout(5)
    try:
        sock.sendall(head)
        # * Server EOF/FIN proves the rejection response finished before the late body is sent.
        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
        raw_response = b"".join(chunks)
        head_blob, separator, raw = raw_response.partition(b"\r\n\r\n")
        assert separator == b"\r\n\r\n", (label, "incomplete HTTP response headers", raw_response)
        header_lines = head_blob.decode("iso-8859-1").split("\r\n")
        status_parts = header_lines[0].split(" ", 2)
        assert len(status_parts) >= 2 and status_parts[0].startswith("HTTP/"), (label, header_lines[0])
        status = int(status_parts[1])
        response_headers = {}
        for line in header_lines[1:]:
            if ":" in line:
                name, value = line.split(":", 1)
                response_headers[name.strip().lower()] = value.strip()

        # * Late bytes sent after server close trigger kernel RST on teardown that leaves no drain.
        try:
            sock.sendall(body)
        except OSError:
            # * sendall may hit the reset first; the post-body recv below observes the aborted socket.
            pass
        tail = sock.recv(1)
        assert tail == b"", (label, "expected clean EOF after HTTP response body", tail)
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0, (label, "socket error set")
        return status, response_headers, raw
    finally:
        sock.close()


def _assert_json_error(result, expected_status, expected_code, context):
    """Assert status, Content-Length framing, JSON Content-Type and stable error keys/code."""
    status, response_headers, raw = result
    assert status == expected_status, (context, status, raw)
    content_length = response_headers.get("content-length")
    assert content_length is not None and int(content_length) == len(raw), (
        context, content_length, len(raw))
    assert response_headers.get("content-type", "").startswith("application/json"), (
        context, response_headers.get("content-type"))
    payload = json.loads(raw)
    assert isinstance(payload, dict) and payload.get("code") == expected_code, (context, payload)
    assert isinstance(payload.get("error"), str) and payload["error"], (context, payload)


def test_ticket_post_rejection_delivers_403_json_with_delayed_body(client):
    """Auth/Host/Origin/Content-Type 403s survive delayed small and >8 KiB request body segments."""
    small_body, large_body = _ticket_payload_body(), _ticket_payload_body(large=True)
    assert 150 <= len(small_body) <= 400 and len(large_body) > 32_000
    cases = _ticket_rejection_cases(client, small_body, large_body)
    tickets_before = len(client.hub.mux_tickets)

    for label, header_overrides, body in cases:
        for connection_header in (None, "close"):
            headers = dict(header_overrides)
            if connection_header is not None:
                headers["Connection"] = connection_header
            mode = "connection-close" if connection_header == "close" else "default-keep-alive"
            for iteration in range(10):
                context = (label, mode, iteration)
                result = _delayed_ticket_post(
                    client, headers=headers, content_length=len(body), body=body, label=context)
                _assert_json_error(result, 403, "forbidden", context)

    assert len(client.hub.mux_tickets) == tickets_before


def test_ticket_post_rejection_delivers_413_json_with_delayed_partial_body(client):
    """Pre-body Content-Length > 64,000,000 returns complete 413 JSON without 64 MB upload or TCP RST."""
    port = urllib.parse.urlsplit(client.base).port
    tickets_before = len(client.hub.mux_tickets)
    partial_body = b"x" * 4096

    for connection_header in (None, "close"):
        headers = {
            "Host": f"127.0.0.1:{port}",
            "Authorization": f"Bearer {client.hub.token}",
            "Content-Type": "application/json",
        }
        if connection_header is not None:
            headers["Connection"] = connection_header
        mode = "connection-close" if connection_header == "close" else "default-keep-alive"
        for iteration in range(10):
            context = ("oversized-content-length", mode, iteration)
            # * Client sends only 4 KiB and never half-closes: server must answer 413 without awaiting EOF.
            result = _delayed_ticket_post(
                client, headers=headers, content_length=64_000_001, body=partial_body, label=context)
            _assert_json_error(result, 413, "error", context)

    assert len(client.hub.mux_tickets) == tickets_before


def test_ticket_post_rejection_delivers_400_for_invalid_content_length(client):
    """Non-numeric or negative Content-Length returns pre-body 400 JSON and clean EOF."""
    tickets_before = len(client.hub.mux_tickets)
    late_body = _ticket_payload_body()

    for content_length in ("abc", "-1"):
        for connection_header in (None, "close"):
            headers = {"Authorization": f"Bearer {client.hub.token}"}
            if connection_header is not None:
                headers["Connection"] = connection_header
            context = ("invalid-content-length", content_length, connection_header)
            result = _delayed_ticket_post(
                client,
                headers=headers,
                content_length=content_length,
                body=late_body,
                label=context,
            )
            _assert_json_error(result, 400, "error", context)

    assert tickets_before == 0 and not client.hub.mux_tickets


def test_ticket_post_rejection_issues_no_tickets_and_preserves_valid_post(client):
    """Rejected POSTs mint no mux tickets and leave subsequent valid ticket POSTs working."""
    first, second = wb.create(client), wb.create(client)
    baseline_ticket = _ticket(client, {first: _cursor()})
    baseline_count = len(client.hub.mux_tickets)

    small_body, large_body = _ticket_payload_body(), _ticket_payload_body(large=True)
    cases = _ticket_rejection_cases(client, small_body, large_body)
    for label, header_overrides, body in cases:
        for connection_header in (None, "close"):
            headers = dict(header_overrides)
            if connection_header is not None:
                headers["Connection"] = connection_header
            mode = "connection-close" if connection_header == "close" else "default-keep-alive"
            context = (label, mode)
            result = _delayed_ticket_post(
                client, headers=headers, content_length=len(body), body=body, label=context)
            _assert_json_error(result, 403, "forbidden", context)

    assert len(client.hub.mux_tickets) == baseline_count

    ticket = _ticket(client, {first: _cursor(), second: _cursor(0, 10**16 - 1)})
    assert ticket != baseline_ticket
    assert len(client.hub.mux_tickets) == baseline_count + 1
    with _open_mux(client, ticket) as stream:
        hellos = [stream.read()[0] for _ in range(2)]
        assert [frame["type"] for frame in hellos] == ["hello", "hello"]
        assert {frame["session_id"] for frame in hellos} == {first, second}
