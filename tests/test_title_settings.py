"""Title settings, first-exchange boundaries, full prompt input and fixed title routes over real HTTP."""
from __future__ import annotations

import base64
import json
import threading
from contextlib import closing

import pytest

from edit_helpers import journal_records
from fake_providers import FakeChat
from fakes import FakeResponses, say
from freehand import control, session
from freehand.runtime import auth, providers
from waiting import wait_until
import test_connections as conn
import test_workbench as wb

client = wb.client
REAL_AUTO_TITLES = session.auto_titles


def expected_of(view):
    result = {"enabled": view["enabled"], "mode": view["mode"]}
    if view["mode"] == "fixed":
        result.update(connection_id=view["connection_id"], model=view["model"],
                      models_scope=view.get("models_scope"))
    return result


def title_view(client):
    status, body = client.request("/api/settings")
    assert status == 200, body
    return body["title_model"]


def is_title_request(body):
    return (len(body.get("messages", [])) == 2
            and body["messages"][0].get("content") == session.TITLE_PROMPT)


def wait_title_threads():
    wait_until(lambda: not [t for t in threading.enumerate() if t.name == "freehand-title"],
               what="the automatic title threads")


def configure_chat(client, srv):
    session.save_setting("provider", providers.CHAT)
    session.save_setting("model", "fixture-model")
    session.save_setting("api_base", srv.url)
    session.save_setting("auth", "none")
    session.save_setting("api_key_env", None)
    session.set_trust(client.hub.cwd, True)


def test_title_settings_compare_one_snapshot(client):
    a = conn.add(client, "A", {"provider": "openai-chat", "api_base": "http://localhost:9001/v1",
                               "auth": "none", "model": "model-a"})
    b = conn.add(client, "B", {"provider": "openai-chat", "api_base": "http://localhost:9002/v1",
                               "auth": "none", "model": "model-b"})
    view = title_view(client)
    assert view["mode"] == "current" and view["enabled"] is True
    routes = {profile["id"]: profile for profile in view["connections"]}
    assert {a, b} <= set(routes)
    path = session.settings_path()

    assert client.request("/api/settings", {"key": "session_titles", "value": "off"})[0] == 200
    old = expected_of(title_view(client))
    assert old == {"enabled": False, "mode": "current"}
    status, saved = client.request("/api/settings/title_model", {
        "mode": "fixed", "connection_id": a, "model": "model-a",
        "models_scope": routes[a]["models_scope"], "expected": old})
    assert status == 200, saved
    assert saved["title_model"]["mode"] == "fixed"
    before = path.read_bytes()
    status, body = client.request("/api/settings", {
        "key": "session_titles", "value": "auto", "expected": old})
    assert status == 409, body
    assert path.read_bytes() == before
    fresh = expected_of(title_view(client))
    assert fresh["mode"] == "fixed" and fresh["connection_id"] == a and fresh["enabled"] is False
    status, saved = client.request("/api/settings", {
        "key": "session_titles", "value": "auto", "expected": fresh})
    assert status == 200 and saved["title_model"]["enabled"] is True

    assert client.request("/api/settings", {"key": "session_titles", "value": "off"})[0] == 200
    old = expected_of(title_view(client))
    assert old["mode"] == "fixed" and old["connection_id"] == a and old["enabled"] is False
    status, saved = client.request("/api/settings/title_model", {
        "mode": "fixed", "connection_id": b, "model": "model-b",
        "models_scope": routes[b]["models_scope"], "expected": old})
    assert status == 200, saved
    fresh = expected_of(saved["title_model"])
    status, saved = client.request("/api/settings", {
        "key": "session_titles", "value": "auto", "expected": fresh})
    assert status == 200 and saved["title_model"]["enabled"] is True
    before = path.read_bytes()
    status, body = client.request("/api/settings/title_model", {
        "mode": "fixed", "connection_id": a, "model": "model-a",
        "models_scope": routes[a]["models_scope"], "expected": old})
    assert status == 409, body
    assert path.read_bytes() == before


def test_title_settings_off_and_broken_profile_recovery(client):
    a = conn.add(client, "A", {"provider": "openai-chat", "api_base": "http://localhost:9001/v1",
                               "auth": "api_key", "model": "model-a"}, key="fake-key-a")
    b = conn.add(client, "B", {"provider": "openai-chat", "api_base": "http://localhost:9002/v1",
                               "auth": "none", "model": "model-b"})
    view = title_view(client)
    routes = {profile["id"]: profile for profile in view["connections"]}
    status, saved = client.request("/api/settings/title_model", {
        "mode": "fixed", "connection_id": a, "model": "model-a",
        "models_scope": routes[a]["models_scope"], "expected": expected_of(view)})
    assert status == 200, saved
    env = session.read_settings()["connections"][a]["config"]["api_key_env"]
    assert auth.Store().set_api_key(env, None) is True

    broken = title_view(client)
    assert broken["available"] is False
    assert a not in {profile["id"] for profile in broken["connections"]}
    status, saved = client.request("/api/settings", {"key": "session_titles", "value": "off"})
    assert status == 200 and saved["title_model"]["enabled"] is False
    observed = expected_of(title_view(client))
    assert observed["connection_id"] == a and observed["models_scope"] is None
    path = session.settings_path()
    before = path.read_bytes()
    status, body = client.request("/api/settings", {
        "key": "session_titles", "value": "auto", "expected": observed})
    assert status == 409, body
    assert path.read_bytes() == before

    status, saved = client.request("/api/settings/title_model", {
        "mode": "fixed", "connection_id": b, "model": "model-b",
        "models_scope": routes[b]["models_scope"], "expected": observed})
    assert status == 200, saved
    assert saved["title_model"]["connection_id"] == b
    off_b = expected_of(title_view(client))
    assert off_b["enabled"] is False and off_b["connection_id"] == b
    status, saved = client.request("/api/settings/title_model", {
        "mode": "current", "expected": off_b})
    assert status == 200, saved
    assert saved["title_model"]["mode"] == "current" and saved["title_model"]["available"] is True
    assert "title_model" not in session.read_settings()
    current = expected_of(title_view(client))
    assert current == {"enabled": False, "mode": "current"}
    status, saved = client.request("/api/settings", {
        "key": "session_titles", "value": "auto", "expected": current})
    assert status == 200 and saved["title_model"]["enabled"] is True
    enabled_current = expected_of(title_view(client))
    status, saved = client.request("/api/settings/title_model", {
        "mode": "fixed", "connection_id": b, "model": "model-b",
        "models_scope": routes[b]["models_scope"], "expected": enabled_current})
    assert status == 200 and saved["title_model"]["connection_id"] == b
    assert client.request("/api/settings", {"key": "session_titles", "value": "off"})[0] == 200
    off_b = expected_of(title_view(client))
    status, saved = client.request("/api/settings", {
        "key": "session_titles", "value": "auto", "expected": off_b})
    assert status == 200 and saved["title_model"]["enabled"] is True


def test_title_model_rejects_stale_scope_after_connection_edit(client):
    a = conn.add(client, "A", {"provider": "openai-chat", "api_base": "http://localhost:9001/v1",
                               "auth": "none", "model": "model-a"})
    view = title_view(client)
    routes = {profile["id"]: profile for profile in view["connections"]}
    status, saved = conn.post(client, id=a, name="A", config={
        "provider": "openai-chat", "api_base": "http://localhost:9003/v1", "auth": "none",
        "model": "model-a"})
    assert status == 200, saved
    path = session.settings_path()
    before = path.read_bytes()
    status, body = client.request("/api/settings/title_model", {
        "mode": "fixed", "connection_id": a, "model": "model-a",
        "models_scope": routes[a]["models_scope"], "expected": expected_of(view)})
    assert status == 409, body
    assert path.read_bytes() == before
    fresh = title_view(client)
    fresh_routes = {profile["id"]: profile for profile in fresh["connections"]}
    assert fresh_routes[a]["models_scope"] != routes[a]["models_scope"]
    status, saved = client.request("/api/settings/title_model", {
        "mode": "fixed", "connection_id": a, "model": "model-a",
        "models_scope": fresh_routes[a]["models_scope"], "expected": expected_of(fresh)})
    assert status == 200, saved
    assert session.read_settings()["title_model"] == {"connection_id": a, "model": "model-a"}


def test_title_model_deleted_profile_is_409_not_500(client):
    a = conn.add(client, "A", {"provider": "openai-chat", "api_base": "http://localhost:9001/v1",
                               "auth": "none", "model": "model-a"})
    view = title_view(client)
    routes = {profile["id"]: profile for profile in view["connections"]}
    status, saved = conn.post(client, operation="delete", id=a, confirm=True)
    assert status == 200, saved
    path = session.settings_path()
    before = path.read_bytes()
    status, body = client.request("/api/settings/title_model", {
        "mode": "fixed", "connection_id": a, "model": "model-a",
        "models_scope": routes[a]["models_scope"], "expected": expected_of(view)})
    assert status == 409, body
    assert path.read_bytes() == before


def test_first_visible_question_after_shell_and_queue_no_resend(client, monkeypatch):
    monkeypatch.setattr(session, "auto_titles", REAL_AUTO_TITLES)
    gate, started = threading.Event(), threading.Event()

    def first(_body):
        started.set()
        assert gate.wait(20)
        return {"content": "First answer."}

    def later(body):
        if is_title_request(body):
            return {"content": "Title from first question"}
        return {"content": "Queued answer."}

    srv = FakeChat([first, later, later, later])
    try:
        configure_chat(client, srv)
        sid = wb.create(client)
        at = f"/api/sessions/{sid}"
        status, shell = client.request(at + "/shell", {"command": "printf SHELL_OUTPUT", "share": True})
        assert status == 200 and shell["shared"] is True and "SHELL_OUTPUT" in shell["output"]
        seen: list[dict] = []
        client.events(sid, seen)
        assert client.request(at + "/message", {"text": "FIRST_Q"}) == (200, {"result": "started"})
        assert started.wait(20)
        assert client.request(at + "/message", {"mode": "queue", "text": "QUEUED_Q"}) == (
            200, {"result": "queued"})
        gate.set()
        wait_until(lambda: any(e["type"] == "idle" for e in seen)
                   and sum(e["type"] == "turn_end" for e in seen) >= 2, what="both turns")
        wait_title_threads()
        titles = [request for request in srv.requests if is_title_request(request)]
        assert len(titles) == 1
        user = titles[0]["messages"][1]["content"]
        assert "FIRST_Q" in user and "SHELL_OUTPUT" not in user and "QUEUED_Q" not in user
        assert len(srv.requests) == 3
        assert session.info(session.sessions_dir() / sid).get("title") == "Title from first question"
    finally:
        gate.set()
        srv.close()


def test_retry_title_after_queued_shell_output_keeps_the_first_exchange(client, monkeypatch):
    monkeypatch.setattr(session, "auto_titles", REAL_AUTO_TITLES)
    arrived, release = threading.Event(), threading.Event()

    def first(_body):
        arrived.set()
        assert release.wait(20)
        return {"content": "", "tool_calls": [("todo", {"action": "status"})]}

    srv = FakeChat([
        first,
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}}),
        {"content": "Recovered answer."},
        {"content": "Title after retry"},
    ])
    try:
        configure_chat(client, srv)
        sid = wb.create(client)
        at = f"/api/sessions/{sid}"
        seen: list[dict] = []
        client.events(sid, seen)
        assert client.request(at + "/message", {"text": "First question?"}) == (200, {"result": "started"})
        assert arrived.wait(20), "the first model request did not arrive"
        status, shell = client.request(at + "/shell", {
            "command": "echo QUEUED_SHELL_OUTPUT", "share": True})
        assert status == 200 and shell["shared"] is True and "QUEUED_SHELL_OUTPUT" in shell["output"]
        release.set()
        wait_until(lambda: bool(client.request(at)[1]["state"].get("retry_id")), what="the failed first turn")
        rid = client.request(at)[1]["state"]["retry_id"]
        folder = session.sessions_dir() / sid
        queued = [row for row in journal_records(folder, "user")
                  if row.get("context_only") and row.get("queued")]
        assert queued and "QUEUED_SHELL_OUTPUT" in json.dumps(queued[-1]), queued
        assert client.request(at + "/retry", {"retry_id": rid}) == (200, {"result": "started"})
        wait_until(lambda: sum(e.get("type") == "idle" for e in seen) >= 2, what="the retried first turn")
        wait_title_threads()
        titles = [request for request in srv.requests if is_title_request(request)]
        assert len(titles) == 1
        assert "First question?" in titles[0]["messages"][1]["content"]
        assert "Recovered answer." in titles[0]["messages"][1]["content"]
        assert session.info(folder).get("title") == "Title after retry"
    finally:
        release.set()
        srv.close()


@pytest.mark.parametrize("mode", ["manual", "off"])
def test_retry_title_respects_manual_name_and_disabled_setting(client, monkeypatch, mode):
    monkeypatch.setattr(session, "auto_titles", REAL_AUTO_TITLES)
    if mode == "off":
        session.save_setting("session_titles", "off")
    srv = FakeChat([
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}}),
        {"content": "Recovered answer."},
        {"content": "AUTO TITLE"},
    ])
    try:
        configure_chat(client, srv)
        sid = wb.create(client)
        at = f"/api/sessions/{sid}"
        seen: list[dict] = []
        client.events(sid, seen)
        assert client.request(at + "/message", {"text": "First question?"}) == (200, {"result": "started"})
        wait_until(lambda: bool(client.request(at)[1]["state"].get("retry_id")), what="the failed first turn")
        rid = client.request(at)[1]["state"]["retry_id"]
        if mode == "manual":
            status, body = client.request(at + "/title", {"title": "Manual name"})
            assert status == 200, body
        assert client.request(at + "/retry", {"retry_id": rid}) == (200, {"result": "started"})
        wait_until(lambda: sum(e.get("type") == "idle" for e in seen) >= 2, what="the retried first turn")
        wait_title_threads()
        assert len(srv.requests) == 2
        info = session.info(session.sessions_dir() / sid)
        if mode == "manual":
            assert info.get("title") == "Manual name"
        else:
            header = json.loads((session.sessions_dir() / sid / "session.json").read_text(encoding="utf-8"))
            assert "title" not in header and info.get("title") != "AUTO TITLE"
    finally:
        srv.close()


def test_rejected_title_is_not_resent_after_reopen(client, monkeypatch):
    monkeypatch.setattr(session, "auto_titles", REAL_AUTO_TITLES)
    srv = FakeChat([
        {"content": "First answer."},
        {"content": "TITLE FROM TOOL CALL", "tool_calls": [("todo", {"action": "status"})]},
        {"content": "Second answer."},
    ])
    try:
        configure_chat(client, srv)
        sid = wb.create(client)
        at = f"/api/sessions/{sid}"
        directory = session.sessions_dir() / sid
        seen: list[dict] = []
        client.events(sid, seen)
        assert client.request(at + "/message", {"text": "first question"}) == (200, {"result": "started"})
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the first turn")
        wait_title_threads()
        assert len(srv.requests) == 2 and is_title_request(srv.requests[1])
        assert "title" not in json.loads((directory / "session.json").read_text(encoding="utf-8"))
        client.hub.controller(sid).close()
        seen2: list[dict] = []
        client.events(sid, seen2)
        assert client.request(at + "/message", {"text": "second question"}) == (200, {"result": "started"})
        wait_until(lambda: any(e["type"] == "idle" for e in seen2), what="the second turn")
        wait_title_threads()
        assert len(srv.requests) == 3
        assert not any(is_title_request(request) for request in srv.requests[2:])
        assert "title" not in json.loads((directory / "session.json").read_text(encoding="utf-8"))
    finally:
        srv.close()


def test_title_prompt_full_display_without_hidden_or_images(client, monkeypatch):
    monkeypatch.setattr(session, "auto_titles", REAL_AUTO_TITLES)
    cwd = client.hub.cwd
    sentinel = "AGENTS_SENTINEL_7f3a9c"
    skill_sentinel = "SKILL_SENTINEL_1d8e2b"
    (cwd / "AGENTS.md").write_text(f"# Project\n{sentinel}\n", encoding="utf-8")
    skill = cwd / ".agents" / "skills" / "title-skill" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: title-skill\ndescription: fixture skill\n---\n"
                     f"{skill_sentinel}\n", encoding="utf-8")
    answer = "P" * 990 + "BOUNDARY_1000_TAIL_MARKER" + "Q" * 500
    srv = FakeChat([{"content": answer}, {"content": "Useful title"}])
    try:
        configure_chat(client, srv)
        sid = wb.create(client)
        at = f"/api/sessions/{sid}"
        seen: list[dict] = []
        client.events(sid, seen)
        original = "/title-skill Please review the attached block."
        file_block = "notes.txt:\n```txt\nFILE_MARK_5e1d\n```"
        local_path = "C:\\fixture\\local\\path.txt"
        display = (original + "\n\n" + file_block + "\n\n" + local_path + "\n"
                   + ("long line " * 600) + "DISPLAY_TAIL_9c")
        assert len(display) > 2500
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")
        encoded = base64.b64encode(png).decode("ascii")
        status, body = client.request(at + "/message", {
            "text": display, "prompt": original, "images": [{"name": "pixel.png", "data": encoded}]})
        assert status == 200 and body == {"result": "started"}
        wait_until(lambda: any(e["type"] == "title" for e in seen), what="the title")
        wait_title_threads()
        assert len(srv.requests) == 2
        ordinary, title = srv.requests
        assert sentinel in json.dumps(ordinary)
        assert skill_sentinel in json.dumps(ordinary)
        assert title["messages"][0] == {"role": "system", "content": session.TITLE_PROMPT}
        assert len(title["messages"]) == 2
        user = title["messages"][1]["content"]
        assert isinstance(user, str)
        assert display in user
        assert "FILE_MARK_5e1d" in user and local_path in user and "DISPLAY_TAIL_9c" in user
        assert answer[:1000] in user
        assert "BOUNDARY_1000_TAIL_MARKER" not in user and "Q" * 50 not in user
        assert sentinel not in user and skill_sentinel not in user
        serialized = json.dumps(title)
        assert "data:image" not in serialized and "input_image" not in serialized
        assert encoded not in serialized
    finally:
        srv.close()


def test_fixed_route_isolation_and_unavailable_skip(client, monkeypatch):
    monkeypatch.setattr(session, "auto_titles", REAL_AUTO_TITLES)
    srv_a = FakeChat([{"content": "Answer A."}, {"content": "Answer A two."}])
    srv_b = FakeChat([{"content": "FIXED TITLE"}])
    try:
        a = conn.add(client, "A", {"provider": "openai-chat", "api_base": srv_a.url, "model": "a-model",
                                   "auth": "api_key", "request_extra": {"model": "A-OVERRIDE"}},
                     key="fake-key-a", default=True)
        b = conn.add(client, "B", {"provider": "openai-chat", "api_base": srv_b.url, "model": "b-model",
                                   "auth": "api_key",
                                   "request_extra": {"model": "B-EXTRA-OVERRIDE"}},
                     key="fake-key-b")
        view = title_view(client)
        routes = {profile["id"]: profile for profile in view["connections"]}
        status, saved = client.request("/api/settings/title_model", {
            "mode": "fixed", "connection_id": b, "model": "TITLE-MODEL",
            "models_scope": routes[b]["models_scope"], "expected": expected_of(view)})
        assert status == 200 and saved["title_model"]["available"] is True
        sid = wb.create(client)
        directory = session.sessions_dir() / sid
        cfg = json.loads((directory / "config.json").read_text(encoding="utf-8"))
        assert cfg["connection_id"] == a and cfg["request_extra"]["model"] == "A-OVERRIDE"
        config_before = (directory / "config.json").read_bytes()
        settings_before = session.settings_path().read_bytes()
        keys_before = auth.Store().api_keys()
        seen: list[dict] = []
        client.events(sid, seen)
        assert client.request(f"/api/sessions/{sid}/message", {"text": "first question"}) == (
            200, {"result": "started"})
        wait_until(lambda: any(e["type"] == "title" for e in seen), what="the title")
        wait_title_threads()
        assert len(srv_a.requests) == 1 and len(srv_b.requests) == 1
        ordinary, title = srv_a.requests[0], srv_b.requests[0]
        assert ordinary["model"] == "A-OVERRIDE"
        assert srv_a.headers[0]["authorization"] == "Bearer fake-key-a"
        assert title["model"] == "TITLE-MODEL"
        assert srv_b.headers[0]["authorization"] == "Bearer fake-key-b"
        assert title["messages"][0] == {"role": "system", "content": session.TITLE_PROMPT}
        assert "fake-key-b" not in json.dumps(srv_a.headers)
        assert "fake-key-a" not in json.dumps(srv_b.headers)
        assert (directory / "config.json").read_bytes() == config_before
        assert session.settings_path().read_bytes() == settings_before
        assert auth.Store().api_keys() == keys_before

        env_b = session.read_settings()["connections"][b]["config"]["api_key_env"]
        assert auth.Store().set_api_key(env_b, None) is True
        sid2 = wb.create(client)
        seen2: list[dict] = []
        client.events(sid2, seen2)
        assert client.request(f"/api/sessions/{sid2}/message", {"text": "another first question"}) == (
            200, {"result": "started"})
        wait_until(lambda: any(e["type"] == "idle" for e in seen2), what="the second session")
        wait_title_threads()
        assert len(srv_a.requests) == 2 and len(srv_b.requests) == 1
        assert not any(is_title_request(request) for request in srv_a.requests)
        session2 = json.loads((session.sessions_dir() / sid2 / "session.json").read_text(encoding="utf-8"))
        assert "title" not in session2
    finally:
        srv_a.close()
        srv_b.close()


def test_responses_title_uses_first_exchange_after_shared_shell_output(tmp_path, monkeypatch):
    monkeypatch.setattr(session, "auto_titles", REAL_AUTO_TITLES)
    srv = FakeResponses([[say("First answer.")], [say("Session title")]])
    try:
        session.save_setting("api_base", srv.url)
        work = tmp_path / "work"
        work.mkdir()
        directory = session.create(work, interactive=True)
        with closing(control.Controller(directory, work)) as controller:
            assert "SHELL_OUTPUT" in controller.shell("printf SHELL_OUTPUT")["output"]
            controller.send("first question")
            wait_until(lambda: not controller.busy, what="the first exchange")
            wait_title_threads()
            assert session.info(directory).get("title") == "Session title"
    finally:
        srv.close()
    assert len(srv.requests) == 2
    title = srv.requests[1]
    assert title["instructions"] == session.TITLE_PROMPT
    content = json.dumps(title["input"])
    assert "first question" in content and "SHELL_OUTPUT" not in content
