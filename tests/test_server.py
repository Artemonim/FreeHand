"""`freehand web`: the local server's API over real sessions, and who it answers."""
from __future__ import annotations

import base64
import http.client
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from edit_helpers import expected_webp, make_png
from fake_providers import FakeChat
from fakes import SERVER_POLL_INTERVAL, FakeAuth, FakeResponses, call, say
from waiting import wait_until
from freehand import export, model_catalog, server, session
from freehand.runtime import auth, subagent


class Client:
    def __init__(self, tmp_path):
        tmp_path.mkdir(exist_ok=True)
        self.httpd, self.hub = server.make_server(tmp_path)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL},
                         daemon=True).start()

    def request(self, path, body=None, headers=None, token=True):
        send = {"Authorization": f"Bearer {self.hub.token}"} if token else {}
        if body is not None:
            send["Content-Type"] = "application/json"
        send.update(headers or {})
        req = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(),
                                     headers=send, method="GET" if body is None else "POST")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            return exc.code, json.loads(raw) if raw.startswith(b"{") else {"text": raw.decode()}

    def raw(self, path):
        req = urllib.request.Request(self.base + path, headers={"Authorization": f"Bearer {self.hub.token}"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.headers, resp.read()

    def events(self, sid, seen):
        """Read the session's event stream into *seen* until the server closes."""
        req = urllib.request.Request(f"{self.base}/api/sessions/{sid}/events",
                                     headers={"Authorization": f"Bearer {self.hub.token}"})

        def read():
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    for line in resp:
                        if line.startswith(b"data: "):
                            seen.append(json.loads(line[6:]))
            except OSError:
                pass
        threading.Thread(target=read, daemon=True).start()
        wait_until(lambda: seen and seen[0]["type"] == "hello", what="the event stream")

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture()
def client(tmp_path):
    c = Client(tmp_path)
    yield c
    c.close()


@pytest.fixture()
def project(tmp_path):
    """A folder of its own to work in, so what a turn changes is only what the test made it change."""
    c = Client(tmp_path / "project")
    yield c
    c.close()


def test_ping_reports_idle_turns_and_keep_alive(client):
    status, body = client.request("/api/ping")
    assert status == 200
    assert body["busy"] is False and body["warming"] is False
    assert isinstance(body["pid"], int) and body["pid"] > 0
    assert body.get("version")


def test_a_session_started_in_the_web_interface_is_told_how_to_show_images(tmp_path, client):
    srv = FakeResponses([])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        status, made = client.request("/api/sessions", {})
        assert status == 200
        prompt = (session.sessions_dir() / made["id"] / "prompt.md").read_text()
        assert prompt == session.PROMPT.read_text() + session.DISPLAY_NOTE + session.INTERACTIVE_NOTE
    finally:
        srv.close()


def test_a_session_is_created_run_and_read_back_through_the_api(tmp_path, client):
    srv = FakeResponses([[call("bash", 1, command="echo hi > made.txt && cat made.txt")], [say("Made **made.txt**.")],
                         [say("Second answer.")]])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        status, state = client.request("/api/state")
        assert status == 200 and state["cwd"] == str(tmp_path.resolve()) and state["sessions"] == []
        # before there is a session, the input shows the model and the effort one would get
        assert state["model"] == session.DEFAULT_MODEL and state["reasoning_effort"] in state["efforts"]

        status, made = client.request("/api/sessions", {})
        assert status == 200
        sid, seen = made["id"], []
        client.events(sid, seen)
        assert client.request(f"/api/sessions/{sid}/message", {"text": "make a file"}) == (200, {"result": "started"})
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the turn to end")
    finally:
        srv.close()

    kinds = [e["type"] for e in seen]
    assert kinds[:2] == ["hello", "user"] and "tool_start" in kinds and kinds[-2:] == ["turn_end", "idle"]
    tool = next(e for e in seen if e["type"] == "tool_end")
    assert tool["output"] == "hi" and tool["ok"] is True
    assert "".join(e["delta"] for e in seen if e["type"] == "text") == "Made **made.txt**."
    assert seen[-2]["status"] == "replied" and seen[-1]["state"]["busy"] is False
    assert [e["seq"] for e in seen[1:]] == sorted(e["seq"] for e in seen[1:])
    assert (tmp_path / "made.txt").read_text() == "hi\n"
    first = srv.requests[0]["input"][0]["content"][0]["text"]
    assert first.startswith("<context>\n<environment>") and first.endswith("make a file")

    status, data = client.request(f"/api/sessions/{sid}")
    assert [e["type"] for e in data["history"]] == ["user", "tool", "assistant", "changes"]
    assert "made.txt" in [f["path"] for f in data["history"][3]["files"]]      # what the turn did to the files
    assert data["history"][1]["output"] == "hi" and data["history"][2]["text"] == "Made **made.txt**."
    times = [e["at"] for e in data["history"][:3]]                  # how long the turn took is read from these
    assert times == sorted(times) and times[0] > 1e9
    assert data["state"]["model"] == state["model"]
    assert data["state"]["title"] == "make a file" and data["state"]["model_calls"] == 2
    status, state = client.request("/api/state")
    assert [s["id"] for s in state["sessions"]] == [sid]
    records = json.loads((session.sessions_dir() / sid / "messages.json").read_text())
    assert records[0]["text"] == "make a file" and records[0]["items"] == 0      # what Esc Esc goes back to


def test_a_long_first_message_names_its_session_up_to_a_word_with_an_ellipsis():
    # the name a session has until it gets one of its own: cut mid-word ("...find out why and fi"), it reads as a fault
    long = "The currency conversion gives wrong numbers for EUR. Can you find out why and fix it for every currency?"
    title = session.clip_title(long)
    assert len(title) <= 80 and title.endswith("why and…") and long.startswith(title[:-1])
    assert session.clip_title("short and whole") == "short and whole"
    assert session.clip_title("汉" * 100) == "汉" * 79 + "…"            # no spaces to end at: cut where it is
    assert session.clip_title("x" * 80) == "x" * 80


@pytest.mark.parametrize("recovers", [True, False])
def test_empty_chat_replies_keep_working_or_report_a_persistent_error(project, monkeypatch, recovers):
    monkeypatch.setattr("freehand.runtime.agent.RETRY_DELAY_S", 0.01)
    observed = []
    seen = []

    def after_empty(body):
        observed.append((project.request(at)[1]["state"]["busy"],
                         [e for e in seen if e["type"] in ("turn_end", "idle")]))
        return {"content": "Finished."} if recovers else {}

    srv = FakeChat([{}, after_empty, {}])
    try:
        session.save_setting("provider", "openai-chat")
        session.save_setting("model", "gw-gemini-4-carbon")
        session.save_setting("api_base", srv.url)
        session.set_trust(project.hub.cwd, True)
        sid = project.request("/api/sessions", {})[1]["id"]
        at = f"/api/sessions/{sid}"
        project.events(sid, seen)
        assert project.request(at + "/message", {"text": "check this"}) == (200, {"result": "started"})
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the turn to end")
    finally:
        srv.close()
    assert observed == [(True, [])]
    end = next(e for e in seen if e["type"] == "turn_end")
    assert end["status"] == ("replied" if recovers else "error")
    assert any(e["type"] == "retry" and e["attempt"] == 1 for e in seen)
    data = project.request(at)[1]
    assert data["state"]["busy"] is False
    if recovers:
        assert len(srv.requests) == 2
        assert "".join(e["delta"] for e in seen if e["type"] == "text") == "Finished."
    else:
        assert len(srv.requests) == 3 and "no final answer" in end["summary"]
        saved = next(e for e in data["history"] if e["type"] == "turn_end")
        assert saved["status"] == "error" and saved["summary"] == end["summary"]


def test_a_new_folder_is_asked_about_and_no_credentials_is_said_before_a_turn(tmp_path, client):
    status, err = client.request("/api/sessions", {})
    assert status == 409 and err["code"] == "needs_trust" and err["project"] == str(tmp_path.resolve())
    assert client.request("/api/trust", {"trusted": False}) == (200, {"ok": True})
    assert session.trust(tmp_path) is False
    status, made = client.request("/api/sessions", {})
    assert status == 200
    status, err = client.request(f"/api/sessions/{made['id']}/message", {"text": "hello"})
    assert status == 409 and "freehand login" in err["error"]
    status, data = client.request(f"/api/sessions/{made['id']}")
    assert data["history"] == [] and data["state"]["busy"] is False
    assert client.request("/api/sessions/nope")[0] == 404 and client.request("/api/sessions/..")[0] == 404


def test_only_the_page_that_holds_the_token_is_answered(client):
    assert client.request("/api/state", token=False)[0] == 403
    assert client.request("/api/state", headers={"Authorization": "Bearer wrong"})[0] == 403
    assert client.request("/api/state", headers={"Host": "evil.example:80"})[0] == 403          # DNS rebinding
    assert client.request("/api/trust", {"trusted": True}, headers={"Origin": "https://evil.example"})[0] == 403
    assert client.request("/api/trust", {"trusted": True}, headers={"Content-Type": "text/plain"})[0] == 403
    assert session.trust(client.hub.cwd) is None

    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
    with opener.open(f"{client.base}/?token={client.hub.token}", timeout=20) as page:   # what `freehand web` opens
        html = page.read().decode()
        assert "<title>Freehand</title>" in html
        assert "default-src 'self'" in page.headers["Content-Security-Policy"]
        assert "Set-Cookie" not in page.headers
    with pytest.raises(urllib.error.HTTPError) as refused:
        opener.open(client.base + "/api/state", timeout=20)                             # a cookie is not auth
    assert refused.value.code == 403
    request = urllib.request.Request(client.base + "/api/state",
                                     headers={"Authorization": f"Bearer {client.hub.token}"})
    with urllib.request.urlopen(request, timeout=20) as resp:
        assert json.loads(resp.read())["version"]
    for name in ("/app.js", "/app.css"):
        with opener.open(client.base + name, timeout=20) as resp:
            assert resp.read()
    with pytest.raises(urllib.error.HTTPError) as bad:
        urllib.request.urlopen(f"{client.base}/?token=wrong", timeout=20)
    assert bad.value.code == 403


def test_model_icons_are_public_but_static_files_still_check_the_host(client):
    with urllib.request.urlopen(f"{client.base}/api/model-icons/anthropic.svg", timeout=20) as icon:
        assert icon.status == 200 and icon.read()
    with urllib.request.urlopen(client.base + "/app.js", timeout=20) as app:
        assert app.status == 200
    for path in ("/api/model-icons/anthropic.svg", "/app.js"):
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(urllib.request.Request(client.base + path,
                                                          headers={"Host": "evil.example:80"}), timeout=20)
        assert refused.value.code == 403


def test_a_short_lived_ticket_authorizes_only_asset_routes(client):
    session.set_trust(client.hub.cwd, True)
    (client.hub.cwd / "dot.png").write_bytes(
        base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAC"
                         "hwGA60e6kgAAAABJRU5ErkJggg=="))
    status, made = client.request("/api/sessions", {})
    assert status == 200
    sid = made["id"]
    status, data = client.request(f"/api/sessions/{sid}")
    assert status == 200
    ticket = data["asset_ticket"]
    assert data["asset_ticket_expires_in"] > 0
    with urllib.request.urlopen(f"{client.base}/api/sessions/{sid}/file?path=dot.png&ticket={ticket}",
                                timeout=20) as resp:
        assert resp.status == 200 and resp.read().startswith(b"\x89PNG")
    for path in (f"/api/sessions/{sid}/context", f"/api/sessions/{sid}/export", "/api/state"):
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(f"{client.base}{path}?ticket={ticket}", timeout=20)
        assert refused.value.code == 403
    body = json.dumps({"trusted": True}).encode()
    request = urllib.request.Request(f"{client.base}/api/trust?ticket={ticket}", data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
    with pytest.raises(urllib.error.HTTPError) as refused:
        urllib.request.urlopen(request, timeout=20)
    assert refused.value.code == 403


def test_a_ticket_expires_and_a_new_one_works(client, monkeypatch):
    session.set_trust(client.hub.cwd, True)
    (client.hub.cwd / "dot.png").write_bytes(
        base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAC"
                         "hwGA60e6kgAAAABJRU5ErkJggg=="))
    status, made = client.request("/api/sessions", {})
    assert status == 200
    sid = made["id"]
    status, data = client.request(f"/api/sessions/{sid}")
    ticket = data["asset_ticket"]
    now = [time.time()]
    monkeypatch.setattr(server.time, "time", lambda: now[0])
    now[0] += server.TICKET_TTL_S + 1
    with pytest.raises(urllib.error.HTTPError) as refused:
        urllib.request.urlopen(f"{client.base}/api/sessions/{sid}/file?path=dot.png&ticket={ticket}", timeout=20)
    assert refused.value.code == 403
    status, fresh = client.request(f"/api/ticket?scope={urllib.parse.quote(f'/api/sessions/{sid}/', safe='')}")
    assert status == 200 and fresh["ticket"] and fresh["expires_in"] > 0
    with urllib.request.urlopen(f"{client.base}/api/sessions/{sid}/file?path=dot.png&ticket={fresh['ticket']}",
                                timeout=20) as resp:
        assert resp.status == 200


def test_a_held_ticket_is_given_more_time_only_while_it_is_good(client, monkeypatch):
    session.set_trust(client.hub.cwd, True)
    (client.hub.cwd / "dot.png").write_bytes(
        base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA"
                         "60e6kgAAAABJRU5ErkJggg=="))
    sid, other = (client.request("/api/sessions", {})[1]["id"] for _ in range(2))
    ticket = client.request(f"/api/sessions/{sid}")[1]["asset_ticket"]

    def renew(session_id):
        scope = urllib.parse.quote(f"/api/sessions/{session_id}/", safe="")
        return client.request(f"/api/ticket?scope={scope}&held={ticket}")[1]["ticket"]

    def status(session_id):
        try:
            with urllib.request.urlopen(f"{client.base}/api/sessions/{session_id}/file?path=dot.png&ticket={ticket}",
                                        timeout=20) as resp:
                return resp.status
        except urllib.error.HTTPError as err:
            return err.code

    now = [time.time()]
    monkeypatch.setattr(server.time, "time", lambda: now[0])
    # The page asks again at half the lifetime. What it built with the ticket (an image not loaded yet, the event
    # stream when it reconnects) carries that ticket, so it has to outlive the first lifetime.
    for _ in range(3):
        now[0] += server.TICKET_TTL_S * 0.6
        assert renew(sid) == ticket
        assert status(sid) == 200
    # Only the page can ask: a ticket (from a copied image URL, say) cannot keep itself alive.
    scope = urllib.parse.quote(f"/api/sessions/{sid}/", safe="")
    with pytest.raises(urllib.error.HTTPError) as refused:
        urllib.request.urlopen(f"{client.base}/api/ticket?scope={scope}&held={ticket}&ticket={ticket}", timeout=20)
    assert refused.value.code == 403
    assert renew(other) != ticket and status(other) == 403        # nor is it carried over to another session
    assert status(sid) == 200
    now[0] += server.TICKET_TTL_S + 1                             # the page is gone, or the computer slept
    assert status(sid) == 403
    assert renew(sid) != ticket and status(sid) == 403


def test_two_servers_keep_their_tokens_separate(tmp_path):
    first, second = Client(tmp_path / "one"), Client(tmp_path / "two")
    try:
        for c in (first, second):
            with urllib.request.urlopen(f"{c.base}/?token={c.hub.token}", timeout=20) as page:
                assert page.status == 200
                assert "Set-Cookie" not in page.headers
        for c in (first, second):
            request = urllib.request.Request(c.base + "/api/state",
                                             headers={"Authorization": f"Bearer {c.hub.token}"})
            with urllib.request.urlopen(request, timeout=20) as resp:
                assert json.loads(resp.read())["version"]
        request = urllib.request.Request(second.base + "/api/state",
                                         headers={"Authorization": f"Bearer {first.hub.token}"})
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(request, timeout=20)
        assert refused.value.code == 403
    finally:
        first.close()
        second.close()


@pytest.mark.posix_only
def test_the_web_command_prints_its_address_as_json_and_stops_on_an_interrupt(tmp_path):
    import os
    import signal
    import subprocess
    import sys
    proc = subprocess.Popen([sys.executable, "-m", "freehand", "web", "--json"], cwd=tmp_path, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, env={**os.environ})
    try:
        started = json.loads(proc.stdout.readline())
        assert started["url"].startswith("http://127.0.0.1:") and "?token=" in started["url"]
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
        with opener.open(started["url"], timeout=20) as page:
            html = page.read().decode()
        assert "<title>Freehand</title>" in html
        for name in ("app.js", "app.css", "favicon.svg", "logo-on-light.svg", "logo-on-dark.svg"):
            assert name in html
            with opener.open(started["url"].split("/?")[0] + "/" + name, timeout=20) as asset:   # each one is served
                assert asset.status == 200 and asset.read()
        token = urllib.parse.parse_qs(urllib.parse.urlsplit(started["url"]).query)["token"][0]
        request = urllib.request.Request(started["url"].split("/?")[0] + "/api/state",
                                         headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(request, timeout=20) as resp:
            assert json.loads(resp.read())["cwd"] == str(tmp_path.resolve())
        proc.send_signal(signal.SIGINT)
        assert proc.wait(20) == 0
    finally:
        if proc.poll() is None:
            proc.kill()


def test_picking_a_model_preserves_the_endpoint_and_history_before_or_after_the_first_turn(project):
    # * The two sessions share a workdir. Their checkpoints must not recursively snapshot FREEHAND_HOME.
    client = project
    chat = FakeChat([{"content": "GPT here."}, {"content": "Claude here."}, {"content": "Fresh session."}])
    try:
        session.save_setting("provider", "openai-chat")
        session.save_setting("api_base", chat.url)
        session.save_setting("model", "gpt-6-astra")
        session.set_trust(client.hub.cwd, True)
        sid, seen = client.request("/api/sessions", {})[1]["id"], []
        client.events(sid, seen)
        client.request(f"/api/sessions/{sid}/message", {"text": "hello"})
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the first turn")
        model = "anthropic/claude-opus-5.5"
        status, changed = client.request(f"/api/sessions/{sid}/config", {"key": "model", "value": model})
        assert status == 200 and changed["state"]["model"] == model
        assert changed["state"]["provider"] == "openai-chat"
        client.request(f"/api/sessions/{sid}/message", {"text": "your turn"})
        wait_until(lambda: sum(e["type"] == "idle" for e in seen) == 2, what="the second turn")
        assert chat.requests[1]["model"] == model and "GPT here." in json.dumps(chat.requests[1]["messages"])
        saved = json.loads((session.sessions_dir() / sid / "config.json").read_text())
        assert saved["provider"] == "openai-chat" and saved["api_base"] == chat.url

        session.save_setting("model", "local-default")
        fresh_id, fresh_seen = client.request("/api/sessions", {})[1]["id"], []
        fresh_dir = session.sessions_dir() / fresh_id
        assert json.loads((fresh_dir / "config.json").read_text())["provider"] == "openai-chat"
        status, changed = client.request(f"/api/sessions/{fresh_id}/config", {"key": "model", "value": model})
        assert status == 200 and changed["state"]["provider"] == "openai-chat"
        assert not (fresh_dir / "transcript.json").exists()
        assert fresh_id not in [x["id"] for x in client.request("/api/state")[1]["sessions"]]
        client.events(fresh_id, fresh_seen)
        client.request(f"/api/sessions/{fresh_id}/message", {"text": "first question"})
        wait_until(lambda: any(e["type"] == "idle" for e in fresh_seen), what="the fresh session turn")
    finally:
        chat.close()
    first_req = chat.requests[2]
    assert first_req["model"] == model
    system, user = first_req["messages"]
    assert system["role"] == "system" and "view_image" in system["content"] and "image_url" in system["content"]
    assert user["role"] == "user" and user["content"].endswith("first question")


def test_what_a_turn_changed_is_shown_undone_and_rewound(project):
    cwd = project.hub.cwd
    srv = FakeResponses([[call("bash", 1, command="echo one > a.txt; echo started; sleep 1.2; echo finished")],
                         [say("First.")], [call("bash", 2, command="echo two > b.txt")], [say("Second.")]])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(project.hub.cwd, True)
        sid, seen = project.request("/api/sessions", {})[1]["id"], []
        at = f"/api/sessions/{sid}"
        project.events(sid, seen)
        project.request(at + "/message", {"text": "first"})
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the first turn")
        live = "".join(e["delta"] for e in seen if e["type"] == "tool_output")
        assert live.startswith("started") and "$ echo one" not in live          # the output as it came
        made = next(e for e in seen if e["type"] == "changes")
        assert [(f["status"], f["path"], f["added"]) for f in made["files"]] == [("A", "a.txt", 1)]
        status, diff = project.request(f"{at}/changes?commit={made['commit']}&to={made['to']}")
        assert status == 200 and "+one" in diff["patch"] and diff["files"] == made["files"]
        assert project.request(at + "/changes?commit=HEAD;rm")[0] == 400

        status, ran = project.request(at + "/shell", {"command": "echo mine"})    # `!echo mine`
        assert status == 200 and (ran["rc"], ran["output"], ran["shared"]) == (0, "mine", True)
        project.request(at + "/message", {"text": "second"})
        wait_until(lambda: sum(e["type"] == "idle" for e in seen) == 2, what="the second turn")
        told = json.dumps(srv.requests[2]["input"]).replace("\\n", "\n")
        assert "I ran this command myself:\n$ echo mine\nmine" in told
        users = [e for e in seen if e["type"] == "user"]
        assert [(e["text"], e["n"]) for e in users] == [("first", 0), ("second", 1)]

        status, since = project.request(at + "/changes")                          # since the last message
        assert since["label"] == "second" and [f["path"] for f in since["files"]] == ["b.txt"]
        status, undone = project.request(at + "/undo", {})
        assert status == 200 and undone["files"] == [{"status": "A", "path": "b.txt"}]
        assert not (cwd / "b.txt").exists() and (cwd / "a.txt").read_text() == "one\n"

        assert project.request(at + "/rewind", {"n": 5, "what": "both"})[0] == 409
        status, back = project.request(at + "/rewind", {"n": 1, "what": "conversation"})
        assert status == 200 and back["text"] == "second" and back["conversation"] is True
        assert [e["text"] for e in back["history"] if e["type"] == "user"] == ["first"]
        status, back = project.request(at + "/rewind", {"n": 0, "what": "code"})
        assert status == 200 and back["files"] == 1 and back["text"] == "" and not (cwd / "a.txt").exists()

        status, ctx = project.request(at + "/context")
        assert ctx["path"].endswith("transcript.json") and ctx["items"][0]["kind"] == "user"
        assert {i["kind"] for i in ctx["items"]} >= {"user", "call", "result", "assistant"}
        assert all(i["tokens"] > 0 for i in ctx["items"])
    finally:
        srv.close()


def test_a_message_carries_images_and_thinking_comes_back_with_the_history(project, monkeypatch):
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5E"
                           "rkJggg==")
    srv = FakeResponses([[say("A dot.")]])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(project.hub.cwd, True)
        sid, seen = project.request("/api/sessions", {})[1]["id"], []
        at = f"/api/sessions/{sid}"
        project.events(sid, seen)
        bad = {"text": "look", "images": [{"name": "x.png", "data": "not base64!"}]}
        assert project.request(at + "/message", bad)[0] == 400
        sent = {"text": "what is this?", "images": [{"name": "dot.png", "data": base64.b64encode(png).decode()}]}
        assert project.request(at + "/message", sent) == (200, {"result": "started"})
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the turn")
        assert next(e for e in seen if e["type"] == "user")["images"] == 1
        assert '"input_image"' in json.dumps(srv.requests[0]["input"])

        c = project.hub.controller(sid)

        def summarize(agent, token, kind):
            agent._on_stream("response.reasoning_summary_text.delta", {"delta": "**Looking**\n\nIt is one pixel."})
            agent._on_stream("response.reasoning_summary_part.done", {})
            return {"output": []}

        # Reasoning becomes history only after its request succeeds; a failed attempt must stay out of it.
        start = len(seen)
        with monkeypatch.context() as patch:
            patch.setattr(c.agent.provider, "send", summarize)
            c.agent.call_model()
        # macOS under the three-way shard load can take longer than the default wait to deliver this event.
        wait_until(lambda: any(e["type"] == "block_end" for e in seen[start:]), timeout=60, what="the summary's end")
        fresh = seen[start:]
        ended = next(i for i, e in enumerate(fresh) if e["type"] == "block_end")
        assert fresh[ended - 1] == {"type": "reasoning", "delta": "**Looking**\n\nIt is one pixel.",
                                     "seq": fresh[ended - 1]["seq"]}
        history = project.request(at)[1]["history"]
        assert history[0]["images"] == 1 and history[0]["n"] == 0
        assert history[0]["pictures"] == ["0001.webp"]
        headers, body = project.raw(f"{at}/images/0001.webp")
        assert body == expected_webp(png) and headers["Content-Type"] == "image/webp"
        assert project.request(f"{at}/images/..%2Fconfig.json")[0] == 404
        assert history[-1]["type"] == "thought" and history[-1]["text"] == "**Looking**\n\nIt is one pixel."
    finally:
        srv.close()


def test_settings_are_changed_from_the_page_and_a_saved_key_is_never_sent_back(client):
    status, shown = client.request("/api/settings")
    assert status == 200
    assert {c["id"] for c in shown["credentials"] if c.get("primary")} == {"chatgpt", *session.SERVICES}
    assert not any(c["present"] for c in shown["credentials"]) and client.request("/api/state")[1]["ready"] is False

    status, shown = client.request("/api/settings", {"key": "web_theme", "value": "dark"})
    assert status == 200 and shown["values"]["web_theme"] == "dark"
    assert client.request("/api/state")[1]["theme"] == "dark" and session.read_settings()["web_theme"] == "dark"
    assert client.request("/api/settings", {"key": "web_theme", "value": None})[1]["values"]["web_theme"] is None
    assert "web_theme" not in session.read_settings()
    assert client.request("/api/state")[1]["show_thinking"] == "full"       # not set: the page shows the text
    assert client.request("/api/settings", {"key": "show_thinking", "value": "off"})[0] == 200
    assert client.request("/api/state")[1]["show_thinking"] == "off"
    for key, value in (("sandbox", "danger-full-access"), ("model", "x"), ("api_base", "http://elsewhere.example")):
        assert client.request("/api/settings", {"key": key, "value": value})[0] == 400     # not the page's to set

    status, shown = client.request("/api/login", {"service": "openai", "key": "  a-key-typed-into-the-page "})
    saved = next(c for c in shown["credentials"] if c["id"] == "openai")
    assert status == 200 and saved["present"] and saved["source"] == "saved"
    assert "a-key-typed-into-the-page" not in json.dumps(shown)
    assert "a-key-typed-into-the-page" not in json.dumps(client.request("/api/settings")[1])
    assert client.request("/api/state")[1]["ready"] is True
    assert client.request("/api/login", {"service": "openai", "key": ""})[0] == 400
    status, shown = client.request("/api/logout", {"service": "openai"})
    assert not next(c for c in shown["credentials"] if c["id"] == "openai")["present"]
    assert client.request("/api/logout", {"service": "elsewhere"})[0] == 400


@pytest.fixture()
def fake_auth(monkeypatch):
    srv = FakeAuth()
    monkeypatch.setenv("FREEHAND_AUTH_BASE", srv.url)
    yield srv
    srv.close()


def start_chatgpt_signin(client):
    status, data = client.request("/api/login", {"service": "chatgpt"})
    assert status == 200
    return data["signin"]


def chatgpt_signin_settings(client, service=None):
    path = "/api/settings" if service is None else f"/api/settings?signin_service={service}"
    status, data = client.request(path)
    assert status == 200
    return data["signin"]


def deliver_chatgpt_callback(fake_auth, authorize_url, *, error=None):
    """Complete a local browser redirect, allowing HTTP 400 only for a simulated denial."""
    query = {k: v[0] for k, v in urllib.parse.parse_qs(
        urllib.parse.urlsplit(authorize_url).query).items()}
    fake_auth.nonce = query["nonce"]
    params = {"state": query["state"]}
    if error:
        params["error"] = error
    else:
        params.update(code="code-1", client_id="oaiapp_test")
    try:
        with urllib.request.urlopen(f"{query['redirect_uri']}?{urllib.parse.urlencode(params)}", timeout=10) as resp:
            resp.read()
    except urllib.error.HTTPError as exc:
        if not error or exc.code != 400:
            raise
        exc.close()


def test_chatgpt_signin_reuses_pending_attempt_and_clears_the_link_during_exchange(
        client, fake_auth, monkeypatch):
    exchange_started, exchange_release = threading.Event(), threading.Event()
    fake_auth.before_token_response = lambda form: (exchange_started.set(), exchange_release.wait(10))
    bind_started, bind_release = threading.Event(), threading.Event()
    real_bind = socket.socket.bind

    def hold_standard_port_bind(sock, address):
        if address == ("127.0.0.1", auth.DEFAULT_PORT) and not bind_started.is_set():
            bind_started.set()
            assert bind_release.wait(10)
        return real_bind(sock, address)

    monkeypatch.setattr(socket.socket, "bind", hold_standard_port_bind)
    with ThreadPoolExecutor(max_workers=1) as pool:
        initial = pool.submit(start_chatgpt_signin, client)
        with closing(http.client.HTTPConnection("127.0.0.1", client.httpd.server_address[1], timeout=20)) as conn:
            try:
                assert bind_started.wait(10)
                conn.request("POST", "/api/login", json.dumps({"service": "chatgpt"}), {
                    "Authorization": f"Bearer {client.hub.token}", "Content-Type": "application/json"})
            finally:
                # * The second POST is sent before URL publication. The OS still schedules the two handlers.
                bind_release.set()
            response = conn.getresponse()
            assert response.status == 200
            second = json.loads(response.read())["signin"]
        first = initial.result(timeout=20)
    assert first == second
    assert set(first) == {"url", "error", "done", "code", "service"}
    assert first["url"] and first["done"] is False and first["error"] is None and first["service"] is None
    assert start_chatgpt_signin(client)["url"] == first["url"]
    assert chatgpt_signin_settings(client, "chatgpt") == first
    assert chatgpt_signin_settings(client) == first
    assert chatgpt_signin_settings(client, "openrouter") == dict.fromkeys(first)

    try:
        deliver_chatgpt_callback(fake_auth, first["url"])
        assert exchange_started.wait(10)
        during = chatgpt_signin_settings(client, "chatgpt")
        assert during["url"] is None and during["done"] is False and during["error"] is None
        duplicate = start_chatgpt_signin(client)
        assert duplicate["url"] is None and duplicate["done"] is False and duplicate["error"] is None
        assert len(fake_auth.forms) == 1
    finally:
        exchange_release.set()
    wait_until(lambda: chatgpt_signin_settings(client, "chatgpt")["done"], what="the ChatGPT sign-in")
    assert chatgpt_signin_settings(client, "chatgpt") == {
        "url": None, "error": None, "done": True, "code": None, "service": None}
    assert auth.Store().has_login()


def test_chatgpt_signin_starts_a_fresh_attempt_after_failure_and_success(client, fake_auth):
    failed = start_chatgpt_signin(client)
    deliver_chatgpt_callback(fake_auth, failed["url"], error="access_denied")
    wait_until(lambda: chatgpt_signin_settings(client, "chatgpt")["error"], what="the failed ChatGPT sign-in")
    error_state = chatgpt_signin_settings(client, "chatgpt")
    assert error_state["error"] and error_state["url"] is None and error_state["done"] is False

    second = start_chatgpt_signin(client)
    assert second["url"] and second["url"] != failed["url"]
    assert second["error"] is None and second["done"] is False
    deliver_chatgpt_callback(fake_auth, second["url"])
    wait_until(lambda: chatgpt_signin_settings(client, "chatgpt")["done"], what="the successful ChatGPT sign-in")
    assert auth.Store().has_login()

    third = start_chatgpt_signin(client)
    assert third["url"] and third["url"] != second["url"] and third["done"] is False
    deliver_chatgpt_callback(fake_auth, third["url"], error="access_denied")
    wait_until(lambda: chatgpt_signin_settings(client, "chatgpt")["error"], what="the last ChatGPT sign-in")


def test_subagent_settings_get_normalizes_routes_and_uses_supported_options(client):
    """Settings must show editable normalized routes and the runtime's current provider, effort, and mode support."""
    raw = {
        "enabled": True,
        "default_model": "zeta",
        "max_depth": 4,
        "models": {
            "zeta": {"provider": "Pi", "model": "pi/model", "description": "Inspect", "timeout_s": 45,
                     "provider_args": ["--flag", "two words"], "mode_args": {"read_only": ["--read"]},
                     "future_route_option": {"keep": True}},
            "alpha": {"provider": "Cursor", "model": "cursor/model"},
        },
        "future_section_option": {"keep": True},
    }
    session.write_settings({"subagent": raw, "web_theme": "dark"})
    status, shown = client.request("/api/settings")
    assert status == 200
    assert list(shown["subagent"]["models"]) == ["alpha", "zeta"]
    assert shown["subagent"] == {
        "enabled": True,
        "default_model": "zeta",
        "relay_script": subagent.DEFAULT_SUBAGENT["relay_script"],
        "shell": subagent.DEFAULT_SUBAGENT["shell"],
        "max_depth": 4,
        "default_timeout_s": subagent.DEFAULT_SUBAGENT["default_timeout_s"],
        "auto_background": True,
        "max_output_chars": subagent.DEFAULT_SUBAGENT["max_output_chars"],
        "max_parallel": subagent.DEFAULT_SUBAGENT["max_parallel"],
        "audit": subagent.DEFAULT_SUBAGENT["audit"],
        "audit_timeout_s": subagent.DEFAULT_SUBAGENT["audit_timeout_s"],
        "backend": subagent.DEFAULT_SUBAGENT["backend"],
        "models": {
            "alpha": {"provider": "Cursor", "model": "cursor/model"},
            "zeta": {"provider": "Pi", "model": "pi/model", "description": "Inspect", "timeout_s": 45,
                     "provider_args": ["--flag", "two words"], "mode_args": {"read_only": ["--read"]}},
        },
    }
    options = shown["subagent_options"]
    assert options == {"providers": list(subagent.PROVIDERS), "efforts": list(model_catalog.EFFORTS),
                       "modes": list(subagent.MODES)}


def test_subagent_settings_crud_preserves_siblings_unknown_fields_and_default_linkage(client):
    """Route edits must retain unknown stored data and rename or clear the default together with its alias."""
    raw = {
        "enabled": False,
        "default_model": "old",
        "models": {
            "old": {"provider": "Pi", "model": "old/model", "future_old_option": "keep"},
            "keeper": {"provider": "Cursor", "model": "keeper/model", "future_route_option": {"keep": True}},
        },
        "future_section_option": {"keep": True},
    }
    session.write_settings({"subagent": raw, "web_theme": "dark", "future_root": {"keep": True}})
    endpoint = "/api/settings/subagent"

    status, response = client.request(endpoint, {"action": "update",
                                                 "values": {"enabled": True, "default_timeout_s": 90}})
    assert status == 200 and response["subagent"]["enabled"] is True
    assert response["subagent"]["default_timeout_s"] == 90

    status, response = client.request(endpoint, {
        "action": "add", "alias": "aux",
        "route": {"provider": "Kimi", "model": "aux/model", "description": "Auxiliary"},
    })
    assert status == 200 and list(response["subagent"]["models"]) == ["aux", "keeper", "old"]

    status, response = client.request(endpoint, {
        "action": "edit", "alias": "renamed", "previous_alias": "old",
        "route": {"model": "new/model", "description": None, "provider_args": ["--flag", ""]},
    })
    assert status == 200 and response["subagent"]["default_model"] == "renamed"
    assert response["subagent"]["models"]["renamed"]["description"] is None
    saved = session.read_settings()
    assert saved["subagent"]["models"]["renamed"]["future_old_option"] == "keep"
    assert saved["subagent"]["models"]["keeper"]["future_route_option"] == {"keep": True}

    status, response = client.request(endpoint, {"action": "delete", "alias": "renamed"})
    assert status == 200 and response["subagent"]["default_model"] is None
    assert list(response["subagent"]["models"]) == ["aux", "keeper"]
    saved = session.read_settings()
    assert saved["web_theme"] == "dark" and saved["future_root"] == {"keep": True}
    assert saved["subagent"]["future_section_option"] == {"keep": True}
    assert saved["subagent"]["models"]["keeper"]["future_route_option"] == {"keep": True}
    assert saved["subagent"]["default_timeout_s"] == 90


@pytest.mark.parametrize("payload", [
    [],
    {"action": "add", "alias": "new", "route": []},
    {"action": "add", "alias": "new",
     "route": {"provider": "Pi", "model": "new/model", "description": "two\nlines"}},
    {"action": "update", "values": {"default_model": "missing"}},
    {"action": "add", "alias": "route", "route": {"provider": "Pi", "model": "new/model"}},
    {"action": "update", "values": {"max_depth": 0}},
    {"action": "add", "alias": "new",
     "route": {"provider": "Pi", "model": "new/model", "timeout_s": 86401}},
    {"action": "edit", "alias": "route", "previous_alias": "route", "route": {"idle_timeout_s": 0}},
    {"action": "add", "alias": "new",
     "route": {"provider": "Kimi", "model": "new/model", "idle_timeout_s": True}},
    {"action": "update", "values": {"relay_script": "bad\x00path"}},
], ids=["body", "route", "description", "default", "duplicate", "depth", "timeout", "idle-range", "idle", "runner"])
def test_invalid_subagent_settings_return_400_without_touching_config_bytes(client, payload):
    """Malformed requests and invalid values must not partially save a route, default, or legacy baseline."""
    session.write_settings({"subagent": {"enabled": True, "default_model": "route",
                                         "models": {"route": {"provider": "Pi", "model": "old/model"}}},
                            "future_root": "keep"})
    path = session.settings_path()
    before = path.read_bytes()
    status, response = client.request("/api/settings/subagent", payload)
    assert status == 400 and response.get("error")
    assert path.read_bytes() == before


def test_malformed_stored_settings_are_not_overwritten_by_a_subagent_save(client):
    """A save against broken stored JSON must fail rather than replace the user's file with a partial new section."""
    path = session.settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'{"subagent":')
    before = path.read_bytes()
    status, response = client.request("/api/settings/subagent", {"action": "update", "values": {"enabled": True}})
    assert status == 400 and response.get("error")
    assert path.read_bytes() == before


def test_the_page_is_told_which_service_new_sessions_use_and_making_one_default_moves_it(client, monkeypatch):
    from freehand.runtime import auth
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert client.request("/api/settings")[1]["current"] == "openai"            # nothing set: OpenAI's own API
    store = auth.Store()
    signed_in = {"refresh_token": "r", "plan_usage": {"primary": {}}, "email": "a@b.c"}
    store.save({"active": "u", "accounts": {"u": signed_in}})
    store.set_api_key("OPENAI_API_KEY", "sk-openai")
    store.set_api_key("KIMI_CODE_API_KEY", "sk-kimi-test")
    shown = client.request("/api/settings")[1]
    assert shown["current"] == "chatgpt"                          # the sign-in signs when both are there
    assert {c["id"]: c["name"] for c in shown["credentials"]}["openrouter"] == "OpenRouter"
    # the key and the sign-in share one provider: making the key the default must take it from the sign-in
    assert client.request("/api/provider", {"service": "openai"})[1]["current"] == "openai"
    assert client.request("/api/provider", {"service": "kimi-coding"})[1]["current"] == "kimi-coding"
    assert session.active_profile()["model"] == "k3.1-pro"
    assert client.request("/api/provider", {"service": "chatgpt"})[1]["current"] == "chatgpt"
    assert "api_base" not in session.active_profile() and "model" not in session.active_profile()
    session.save_setting("api_base", "http://localhost:9999/v1")
    assert client.request("/api/settings")[1]["current"] is None   # an endpoint of the person's own is no row
    assert client.request("/api/provider", {"service": "nowhere"})[0] == 400


def test_a_session_is_exported_and_deleted_and_files_are_found_for_a_mention(project):
    cwd = project.hub.cwd
    (cwd / "src").mkdir()
    (cwd / "src" / "cart.py").write_text("x = 1\n")
    (cwd / "cartoon.txt").write_text("\n")
    (cwd / "other.md").write_text("\n")
    status, found = project.request("/api/files?q=cart")
    assert status == 200 and found["files"] == ["cartoon.txt", "src/cart.py"]         # by its name first
    srv = FakeResponses([[say("Hello.")]])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(project.hub.cwd, True)
        sid, seen = project.request("/api/sessions", {})[1]["id"], []
        project.events(sid, seen)
        project.request(f"/api/sessions/{sid}/message", {"text": "hi there"})
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the turn")
    finally:
        srv.close()
    project.request(f"/api/sessions/{sid}/title", {"title": "Cart: fix / tidy"})
    headers, page = project.raw(f"/api/sessions/{sid}/export")        # named after its title, cleaned
    assert 'filename="freehand-Cart-fix-tidy.html"' in headers["Content-Disposition"] and b"hi there" in page
    project.request(f"/api/sessions/{sid}/title", {"title": "购物车 修复"})
    headers, _ = project.raw(f"/api/sessions/{sid}/export")            # beyond ASCII: the UTF-8 name, and the id
    assert f'filename="freehand-{sid}.html"' in headers["Content-Disposition"]
    wide = "filename*=UTF-8''freehand-%E8%B4%AD%E7%89%A9%E8%BD%A6-%E4%BF%AE%E5%A4%8D.html"
    assert wide in headers["Content-Disposition"]
    assert headers["Content-Security-Policy"] == "sandbox"
    headers, text = project.raw(f"/api/sessions/{sid}/export?format=md")
    assert headers["Content-Type"].startswith("text/markdown") and b"Hello." in text

    assert project.request(f"/api/sessions/{sid}/delete", {}) == (200, {"ok": True})
    assert project.request("/api/state")[1]["sessions"] == [] and project.request(f"/api/sessions/{sid}")[0] == 404
    assert (session.sessions_dir().parent / "trash" / sid / "transcript.json").is_file()   # moved, not erased


def test_the_page_comes_in_the_chosen_theme_before_any_script_runs(client):
    # the opening animation and the first paint come before the settings are asked for
    assert b'<html lang="en" data-theme="dark">' in client.raw("/")[1]
    assert client.request("/api/state")[1]["theme"] == "dark"
    session.save_setting("web_theme", "light")
    assert b'<html lang="en" data-theme="light">' in client.raw("/")[1]
    session.save_setting("web_theme", "dark")
    assert b'<html lang="en" data-theme="dark">' in client.raw("/")[1]
    session.save_setting("web_theme", "system")
    assert b"data-theme" not in client.raw("/")[1]


def test_every_file_of_the_page_is_served_and_the_page_names_them(client):
    page = client.raw("/")[1].decode()
    for name in ("app.css", "app.js", "md.js", "timeline.js", "favicon.svg", "logo-on-light.svg", "logo-on-dark.svg"):
        assert name in page
    for name, kind in (("md.js", "text/javascript; charset=utf-8"), ("timeline.js", "text/javascript; charset=utf-8"),
                       ("app.css", "text/css; charset=utf-8"),
                       ("logo-on-dark.svg", "image/svg+xml")):
        headers, body = client.raw("/" + name)
        assert headers["Content-Type"] == kind and len(body) > 1000
    # Styles may use embedded images or same-document SVG gradients, never external resources.
    assert re.findall(r"url\((?!\"data:|#)", client.raw("/app.css")[1].decode()) == []
    with pytest.raises(urllib.error.HTTPError) as missing:
        client.raw("/server.py")
    assert missing.value.code == 404


def test_the_page_serves_both_notification_recordings_as_wav(client):
    for name in ("notify-done.wav", "notify-question.wav"):
        request = urllib.request.Request(client.base + "/" + name,
                                         headers={"Authorization": f"Bearer {client.hub.token}"})
        with urllib.request.urlopen(request, timeout=20) as response:
            assert response.status == 200
            assert response.headers["Content-Type"] == "audio/wav"
            body = response.read()
        expected = (server.WEB / name).read_bytes()
        assert body == expected
        assert body[:4] == b"RIFF" and body[8:12] == b"WAVE" and len(body) > 44


def test_a_turn_is_stopped_and_a_message_sent_meanwhile_is_given_back(project):
    srv = FakeResponses([[call("bash", 1, command="echo begun; sleep 30")], [say("never said")]])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(project.hub.cwd, True)
        sid, seen = project.request("/api/sessions", {})[1]["id"], []
        at = f"/api/sessions/{sid}"
        project.events(sid, seen)
        project.request(at + "/message", {"text": "wait a while"})
        wait_until(lambda: any(e["type"] == "tool_output" for e in seen), what="the command to start")
        assert project.request(at + "/message", {"text": "and then this"}) == (200, {"result": "queued"})
        assert project.request(at)[1]["state"]["queued"] == ["and then this"]
        assert project.request(at + "/undo", {})[0] == 409                      # not while the model works
        assert project.request(at + "/interrupt", {}) == (200, {"ok": True})
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the turn to stop")
    finally:
        srv.close()
    end = next(e for e in seen if e["type"] == "turn_end")
    assert end["status"] == "interrupted" and end["not_sent"] == ["and then this"]
    assert seen[-1]["state"]["busy"] is False and seen[-1]["state"]["queued"] == []
    assert len(srv.requests) == 1


def test_the_sidebar_lists_projects_with_their_sessions_and_one_is_added_and_taken_off(tmp_path, client):
    other, empty = tmp_path / "other", tmp_path / "empty"
    other.mkdir(), empty.mkdir()
    here, there, bare = str(tmp_path.resolve()), str(other.resolve()), str(empty.resolve())
    srv = FakeResponses([[say("first")], [say("second")]])
    try:
        session.save_setting("api_base", srv.url)
        for folder in (tmp_path, other):
            session.set_trust(folder, True)
        ids = []
        for folder in (here, there):
            ids.append(client.request("/api/sessions", {"cwd": folder})[1]["id"])
            client.request(f"/api/sessions/{ids[-1]}/message", {"text": "hello"})
            wait_until(lambda: client.request(f"/api/sessions/{ids[-1]}")[1]["history"][-1:]
                       and not client.request(f"/api/sessions/{ids[-1]}")[1]["state"]["busy"], what="the turn to end")
    finally:
        srv.close()

    def listed(cwd=""):
        state = client.request("/api/state" + (f"?cwd={cwd}" if cwd else ""))[1]
        return [(p["path"], [s["id"] for s in p["sessions"]]) for p in state["projects"]]

    assert listed() == [(there, [ids[1]]), (here, [ids[0]])]            # the latest session's folder first
    assert client.request("/api/state")[1]["projects"][0]["name"] == "other"

    assert client.request("/api/projects", {"path": bare}) == (200, {"path": bare})
    assert listed()[-1] == (bare, [])                                   # nothing in it yet: after the others
    assert client.request("/api/projects", {"path": str(tmp_path / "nowhere")})[0] == 400

    assert client.request("/api/projects", {"path": there, "remove": True})[0] == 200
    assert [path for path, _ in listed()] == [here, bare]
    assert client.request(f"/api/sessions/{ids[1]}")[0] == 200          # off the list, its session is still there
    assert there in [path for path, _ in listed(there)]                 # and looking at the folder shows it
    assert client.request("/api/sessions", {"cwd": there})[0] == 200    # working there again puts it back
    assert there in [path for path, _ in listed()]


def test_overview_mixes_interactive_and_headless_sessions(tmp_path, client):
    """The sidebar lists interactive sessions only while global session history keeps headless runs."""
    def record(directory, text, when):
        (directory / "messages.json").write_text(json.dumps([{"time": when, "text": text}]), encoding="utf-8")
        (directory / "transcript.json").write_text(
            json.dumps({"items": [{"role": "user", "content": text}]}), encoding="utf-8")

    cwd = tmp_path.resolve()
    other = cwd / "other"
    other.mkdir()
    interactive = session.create(cwd, interactive=True)
    record(interactive, "Interactive title", 1)
    headless_here = session.create(cwd, interactive=False)
    record(headless_here, "Headless here", 2)
    headless_other = session.create(other, interactive=False)
    record(headless_other, "Headless elsewhere", 3)
    interactive_scratch = session.create(None, interactive=True)
    record(interactive_scratch, "Scratch title", 4)
    headless_scratch = session.create(None, interactive=False)
    record(headless_scratch, "Headless scratch", 5)

    status, state = client.request("/api/state")
    assert status == 200, state
    assert [project["path"] for project in state["projects"]] == [str(cwd)]
    rows = [row for project in state["projects"] for row in project["sessions"]]
    assert [row["id"] for row in rows] == [interactive.name]
    assert rows[0]["title"] == "Interactive title"
    assert [row["id"] for row in state["sessions"]] == [interactive.name]
    assert state["pinned"] == []
    assert [row["id"] for row in state["no_project"]["sessions"]] == [interactive_scratch.name]

    status, scratch = client.request("/api/state?no_project=1")
    assert status == 200, scratch
    assert [row["id"] for row in scratch["no_project"]["sessions"]] == [interactive_scratch.name]
    assert scratch["no_project"]["sessions"][0]["title"] == "Scratch title"
    assert {row["id"] for row in session.all_sessions()} == {
        interactive.name, headless_here.name, headless_other.name,
        interactive_scratch.name, headless_scratch.name,
    }


def test_sidebar_skips_headless_history_before_opening_it(tmp_path, client):
    """A headless session is filtered from its header, so unreadable history cannot break the sidebar."""
    cwd = tmp_path.resolve()
    interactive = session.create(cwd, interactive=True)
    (interactive / "messages.json").write_text('[{"time": 1, "text": "hello"}]', encoding="utf-8")
    (interactive / "transcript.json").write_text(
        json.dumps({"items": [{"role": "user", "content": "Interactive title"}]}), encoding="utf-8")
    headless = session.create(cwd, interactive=False)
    (headless / "messages.json").mkdir()
    (headless / "transcript.json").write_text(
        json.dumps({"items": [{"role": "user", "content": "Headless title"}]}), encoding="utf-8")

    status, state = client.request("/api/state")
    assert status == 200, state
    rows = [row for project in state["projects"] for row in project["sessions"]]
    assert [row["id"] for row in rows] == [interactive.name]
    assert rows[0]["title"] == "Interactive title"


def test_shutdown_refuses_a_running_terminal_and_allows_it_after_close(client, tmp_path):
    """A background server stays up while an integrated terminal process is alive."""
    session.set_trust(tmp_path, True)
    status, made = client.request("/api/sessions", {})
    assert status == 200, made
    sid = made["id"]
    calls = []
    previous = client.hub.on_shutdown
    client.hub.on_shutdown = lambda: calls.append(True)
    terminal_id = None
    try:
        status, terminal = client.request("/api/workbench/terminal", {"session": sid, "action": "start"})
        assert status == 200 and terminal["id"], terminal
        terminal_id = terminal["id"]
        wait_until(lambda: client.hub.workbench.terminals_running(), timeout=10, what="the terminal process")
        status, ping = client.request("/api/ping")
        assert status == 200 and ping["busy"] is True
        status, refused = client.request("/api/shutdown", {})
        assert status == 409 and calls == [], (status, refused)
        status, closed = client.request(
            "/api/workbench/terminal", {"session": sid, "id": terminal_id, "action": "close"})
        assert status == 200 and closed == {"ok": True}
        terminal_id = None
        assert not client.hub.workbench.terminals_running()
        status, done = client.request("/api/shutdown", {})
        assert status == 200 and done == {"ok": True} and calls == [True]
    finally:
        if terminal_id is not None:
            try:
                client.request("/api/workbench/terminal", {"session": sid, "id": terminal_id, "action": "close"})
            except Exception:
                pass
            client.hub.workbench.close()
        client.hub.on_shutdown = previous


def test_shift_enter_in_a_list_starts_the_next_item(tmp_path):
    """The composer's list continuation, run as it ships (node is not a dependency; skipped without it)."""
    import shutil
    import subprocess
    from pathlib import Path
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    app = (Path(server.__file__).parent / "web" / "app.js").read_text(encoding="utf-8")
    fn = app[app.index("function continueList"):app.index("\nfunction drawThumbs")]
    cases = [("1. buy milk", None), ("note\n  9) nine", None), ("1. a\n2. ", None), ("- item", None),
             ("plain text", None), ("1. ab", 4), ("1. ab", 1)]
    script = fn + "\nconst cases = " + json.dumps(cases) + ";\nconsole.log(JSON.stringify(cases.map(([t, at]) => " \
        "continueList(t, at === null ? t.length : at))));"
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out == [{"text": "1. buy milk\n2. ", "at": 15},
                   {"text": "note\n  9) nine\n  10) ", "at": 21},
                   {"text": "1. a\n", "at": 5},                       # an empty item ends the list
                   {"text": "- item\n- ", "at": 9},
                   None,
                   {"text": "1. a\n2. b", "at": 8},                   # the rest of the line moves to the new item
                   None]                                               # inside the marker: a plain new line


def test_a_reply_branches_into_a_new_chat_that_holds_the_conversation_up_to_it(project):
    srv = FakeResponses([[say("One.")], [say("Two.")], [say("Three.")], [say("Branch answer.")]])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(project.hub.cwd, True)
        sid, seen = project.request("/api/sessions", {})[1]["id"], []
        at = f"/api/sessions/{sid}"
        project.events(sid, seen)
        for k, text in enumerate(["first", "second", "third"], 1):
            project.request(at + "/message", {"text": text})
            wait_until(lambda: sum(e["type"] == "idle" for e in seen) == k, what=f"turn {k}")
        session.set_title(session.sessions_dir() / sid, "Plans")
        before = (session.sessions_dir() / sid / "transcript.json").read_text()

        assert project.request(at + "/branch", {"n": 7})[0] == 409
        status, made = project.request(at + "/branch", {"n": 0})               # after the first reply
        assert status == 200 and made["id"] != sid
        status, opened = project.request(f"/api/sessions/{made['id']}")
        shown = [(e["type"], e.get("text")) for e in opened["history"] if e["type"] in ("user", "assistant")]
        assert shown == [("user", "first"), ("assistant", "One.")]
        assert opened["state"]["title"] == "Plans (branch)" and opened["state"]["cwd"] == str(project.hub.cwd)
        assert (session.sessions_dir() / sid / "transcript.json").read_text() == before   # the source is untouched

        branch = f"/api/sessions/{made['id']}"
        project.request(branch + "/message", {"text": "another way"})
        wait_until(lambda: len(srv.requests) == 4, what="the branch's turn")
        sent = json.dumps(srv.requests[3]["input"])
        assert "first" in sent and "One." in sent and "another way" in sent
        assert "second" not in sent and "Two." not in sent and "Three." not in sent

        status, whole = project.request(at + "/branch", {"n": 2})               # the last reply: everything
        assert status == 200
        shown = [e["text"] for e in project.request(f"/api/sessions/{whole['id']}")[1]["history"]
                 if e["type"] == "assistant"]
        assert shown == ["One.", "Two.", "Three."]
    finally:
        srv.close()


def test_a_session_is_named_after_its_first_exchange_unless_the_person_named_it(project, monkeypatch):
    monkeypatch.setattr(session, "auto_titles", lambda: True)
    srv = FakeResponses([[say("Use a bisect.")], [say("“Finding a slow commit.”")], [say("Again.")]])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(project.hub.cwd, True)
        sid, seen = project.request("/api/sessions", {})[1]["id"], []
        at = f"/api/sessions/{sid}"
        project.events(sid, seen)
        project.request(at + "/message", {"text": "how do I find which commit made the tests slow?"})
        wait_until(lambda: any(e["type"] == "title" for e in seen), what="the name")
        assert next(e for e in seen if e["type"] == "title")["title"] == "Finding a slow commit"
        assert project.request(at)[1]["state"]["title"] == "Finding a slow commit"
        asked = json.dumps(srv.requests[1])
        assert "how do I find which commit" in asked and "Use a bisect." in asked and "You name conversations" in asked
        project.request(at + "/message", {"text": "and then?"})                 # named once: no second call
        wait_until(lambda: sum(e["type"] == "idle" for e in seen) == 2, what="the second turn")
        assert len(srv.requests) == 3
    finally:
        srv.close()
    named = session.create(project.hub.cwd, interactive=True)
    session.set_title(named, "Mine")
    assert session.auto_title(named) is None                                   # the person's name stays


@pytest.mark.parametrize("provider", ["openai-responses", "openai-chat"])
def test_a_session_is_listed_under_its_first_line_while_its_first_turn_runs(project, provider):
    gate = threading.Event()
    if provider == "openai-chat":
        srv = FakeChat([lambda body: gate.wait(10) and {"content": "Done."}])
    else:
        srv = FakeResponses([lambda body: gate.wait(10) and [say("Done.")]])
    try:
        session.save_setting("provider", provider)
        session.save_setting("api_base", srv.url)
        session.set_trust(project.hub.cwd, True)
        sid = project.request("/api/sessions", {})[1]["id"]
        project.request(f"/api/sessions/{sid}/message", {"text": "why is the build slow?\nit was fast yesterday"})
        wait_until(lambda: srv.requests, what="the first call")

        def titles():
            return [s["title"] for p in project.request("/api/state")[1]["projects"] for s in p["sessions"]]
        assert titles() == ["why is the build slow?"]                         # before the model has answered
    finally:
        gate.set()
        wait_until(lambda: not project.request(f"/api/sessions/{sid}")[1]["state"]["busy"], what="the turn")
        srv.close()


def test_a_name_is_cleaned_of_what_models_wrap_it_in():
    assert session.clean_title('"Fixing the login bug."\nmore') == "Fixing the login bug"
    assert session.clean_title("**Title: 修复登录问题。**") == "修复登录问题"
    assert session.clean_title("# Plans") == "Plans" and session.clean_title("") == ""


def test_a_session_is_listed_from_its_first_message_and_projects_keep_the_order_of_the_last_one(project):
    client = project
    cwd = project.hub.cwd
    other = cwd / "other"
    other.mkdir()
    here, there = str(cwd.resolve()), str(other.resolve())
    srv = FakeResponses([[call("bash", 1, command="sleep 1.5")], [say("one")], [say("two")], [say("three")]])
    try:
        session.save_setting("api_base", srv.url)
        for folder in (cwd, other):
            session.set_trust(folder, True)

        def listed():
            return [(p["path"], [s["id"] for s in p["sessions"]]) for p in client.request("/api/state")[1]["projects"]]

        a = client.request("/api/sessions", {"cwd": here})[1]["id"]
        client.request(f"/api/sessions/{a}/message", {"text": "slow one"})
        wait_until(lambda: srv.requests, what="the first call")
        assert (here, [a]) in listed()                                       # listed while its first turn runs
        wait_until(lambda: not client.request(f"/api/sessions/{a}")[1]["state"]["busy"], what="the turn to end")
        b = client.request("/api/sessions", {"cwd": there})[1]["id"]
        client.request(f"/api/sessions/{b}/message", {"text": "hello"})
        wait_until(lambda: not client.request(f"/api/sessions/{b}")[1]["state"]["busy"], what="the second turn")
        assert [p for p, _ in listed()][:2] == [there, here]
        session.set_title(session.sessions_dir() / a, "renamed")            # activity that is not a message
        assert [p for p, _ in listed()][:2] == [there, here]                 # moves nothing
        client.request(f"/api/sessions/{a}/message", {"text": "back here"})
        wait_until(lambda: not client.request(f"/api/sessions/{a}")[1]["state"]["busy"], what="the third turn")
        assert [p for p, _ in listed()][:2] == [here, there]
    finally:
        srv.close()


def test_a_new_session_is_listed_at_once_even_while_its_first_snapshot_is_slow(tmp_path, client, monkeypatch):
    import time as _time
    from freehand import snapshots
    real = snapshots.Snapshots.checkpoint
    monkeypatch.setattr(snapshots.Snapshots, "checkpoint", lambda self, label: (_time.sleep(1.5), real(self, label))[1])
    srv = FakeResponses([[say("ok")]])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        sid = client.request("/api/sessions", {"cwd": str(tmp_path)})[1]["id"]
        client.request(f"/api/sessions/{sid}/message", {"text": "a big folder"})
        projects = client.request("/api/state")[1]["projects"]
        assert projects[0]["path"] == str(tmp_path.resolve()) and [s["id"] for s in projects[0]["sessions"]] == [sid]
        since = client.request(f"/api/sessions/{sid}")[1]["state"]["since"]
        assert since and abs(since - __import__("time").time()) < 10          # a page opened now times the whole turn
        wait_until(lambda: not client.request(f"/api/sessions/{sid}")[1]["state"]["busy"], what="the turn")
    finally:
        srv.close()


def test_an_image_the_model_shows_is_read_only_from_the_work_or_temp_folders(project, tmp_path):
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5E"
                           "rkJggg==")
    cwd = project.hub.cwd
    (cwd / "chart.png").write_bytes(png)
    (cwd / "notes.txt").write_text("not an image")
    session.set_trust(project.hub.cwd, True)
    sid = project.request("/api/sessions", {})[1]["id"]
    at = f"/api/sessions/{sid}/file?path="
    headers, body = project.raw(at + "chart.png")                              # relative to the working directory
    assert body == png and headers["Content-Type"] == "image/png"
    assert project.raw(at + urllib.parse.quote(str(cwd / "chart.png")))[1] == png
    assert project.request(at + "notes.txt")[0] == 404                        # not an image
    assert project.request(at + urllib.parse.quote("/etc/hosts"))[0] == 404   # anywhere else: nothing
    assert project.request(at + "../../../etc/hosts")[0] == 404


def test_markdown_shows_a_local_image_and_leaves_one_on_the_web_a_link(tmp_path):
    import shutil
    import subprocess
    from pathlib import Path as P
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    md = (P(server.__file__).parent / "web" / "md.js").read_text(encoding="utf-8")
    script = md + "\nconsole.log(markdown('Here: ![the chart](out/chart.png) and ![x](https://example.com/a.png)'));"
    out = subprocess.run(["node", "-"], input=script, capture_output=True, encoding="utf-8", check=True).stdout
    assert '<img class="md-img" alt="the chart" data-path="out/chart.png">' in out
    # the picture on the web is not fetched; the link carries only its site's icon
    web = out.split(" and ")[1]
    assert 'class="web-link" href="https://example.com/a.png"' in web and 'src="https://example.com' not in web
    assert web.count("<img") == 1 and 'class="web-icon web-favicon"' in web


def test_interrupt_does_not_wait_for_slow_snapshot_and_emits_stopping(tmp_path, client, monkeypatch):
    """Stop must emit `stopping` right away and finish without blocking on an unfinished initial snapshot."""
    import http.server
    import threading
    import time as _time
    from freehand import snapshots

    release_snap = threading.Event()
    snap_started = threading.Event()
    real_checkpoint = snapshots.Snapshots.checkpoint

    def slow_checkpoint(self, label):
        snap_started.set()
        release_snap.wait(10)
        return real_checkpoint(self, label)

    monkeypatch.setattr(snapshots.Snapshots, "checkpoint", slow_checkpoint)

    arrived = threading.Event()
    release_http = threading.Event()

    class SlowHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                self.rfile.read(n)
            arrived.set()
            release_http.wait(30)
            try:
                self.send_response(200)
                self.end_headers()
            except OSError:
                pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL},
                     daemon=True).start()
    try:
        session.save_setting("api_base", f"http://127.0.0.1:{port}/v1")
        session.set_trust(tmp_path, True)
        sid = client.request("/api/sessions", {"cwd": str(tmp_path)})[1]["id"]
        at = f"/api/sessions/{sid}"
        seen = []
        client.events(sid, seen)
        client.request(at + "/message", {"text": "stop me fast"})
        wait_until(lambda: arrived.is_set() and snap_started.is_set(), what="slow request and snapshot to start")
        t0 = _time.monotonic()
        assert client.request(at + "/interrupt", {}) == (200, {"ok": True})
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the turn to stop")
        assert _time.monotonic() - t0 < 2.0
        assert not release_snap.is_set()
        assert any(e["type"] == "stopping" for e in seen)
        end = next(e for e in seen if e["type"] == "turn_end")
        assert end["status"] == "interrupted"
        idle = next(e for e in seen if e["type"] == "idle")
        assert idle["state"]["busy"] is False and idle["state"]["stopping"] is False
    finally:
        release_snap.set()
        release_http.set()
        srv.shutdown()
        srv.server_close()


def test_a_stopped_turn_read_back_ends_when_it_was_stopped(tmp_path):
    # The page measures a turn from the person's message to its last event that has a time; a command stopped with
    # Esc has no result, so without the stop's own time a 40-second turn read back as one second.
    from freehand import control
    (tmp_path / "log").mkdir()
    lines = [{"ts": 100.0, "kind": "user", "text": "sleep", "images": 0},
             {"ts": 101.0, "kind": "tool_call", "tool": "bash", "args": json.dumps({"command": "sleep 40"})},
             {"ts": 140.0, "kind": "interrupt"}]
    (tmp_path / "log" / "journal.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
    events = control.history(tmp_path)
    assert events[-1] == {"type": "interrupt", "at": 140.0}
    assert events[-2]["status"] == "stopped"             # stopped by the person, not "no result"


def test_a_model_and_effort_chosen_while_the_model_works_are_set_when_the_turn_ends(project):
    client = project
    gpt = FakeResponses([[call("bash", 1, command="sleep 2; echo step1")], [say("GPT done.")], [say("Next.")]])
    try:
        session.save_setting("api_base", gpt.url)
        session.save_setting("model", "gpt-6-astra")
        session.set_trust(client.hub.cwd, True)
        sid, seen = client.request("/api/sessions", {})[1]["id"], []
        at = f"/api/sessions/{sid}"
        client.events(sid, seen)
        client.request(at + "/message", {"text": "run it"})
        wait_until(lambda: any(e["type"] == "tool_start" for e in seen), what="the command to start")
        status, mid = client.request(at + "/config", {"key": "model", "value": "gpt-6.1-sol"})
        assert status == 200 and mid["state"]["model"] == "gpt-6-astra"          # this turn stays on its model
        status, mid = client.request(at + "/config", {"key": "reasoning_effort", "value": "low"})
        assert mid["state"]["pending"] == {"model": "gpt-6.1-sol", "reasoning_effort": "low"}
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the turn to end")
        idle = next(e for e in seen if e["type"] == "idle")
        assert idle["state"]["model"] == "gpt-6.1-sol" and idle["state"]["provider"] == "openai-responses"
        assert idle["state"]["reasoning_effort"] == "low" and idle["state"]["pending"] == {}
        client.request(at + "/message", {"text": "your turn"})
        wait_until(lambda: sum(e["type"] == "idle" for e in seen) == 2, what="the second turn")
    finally:
        gpt.close()
    assert len(gpt.requests) == 3 and gpt.requests[2]["model"] == "gpt-6.1-sol"
    assert "GPT done." in json.dumps(gpt.requests[2]["input"])


def test_the_sidebar_search_finds_words_in_a_conversation_not_only_in_names(tmp_path):
    from freehand import server as srv_mod
    srv = FakeResponses([[say("The parser lives in src/zebra_parse.py.")]])
    try:
        session.save_setting("api_base", srv.url)
        hub = srv_mod.Hub(tmp_path)
        d = session.create(tmp_path, interactive=True)
        c = hub.controller(d.name)
        c.send("where is the parser?")
        c.worker.join(20)
        hits = hub.search("ZEBRA_parse")
        assert [h["id"] for h in hits] == [d.name] and "src/zebra_parse.py" in hits[0]["line"]
        assert hub.search("where is") and not hub.search("nowhere at all") and hub.search("  ") == []
    finally:
        srv.close()


def test_listed_sessions_name_their_project_for_the_quick_switcher(tmp_path):
    from freehand import server as srv_mod
    hub = srv_mod.Hub(tmp_path)
    d = session.create(tmp_path, interactive=True)
    session.set_title(d, "zebra work")
    assert hub.row(session.info(d))["project"] == tmp_path.name
    assert hub.row({**session.info(d), "project": None})["project"] == "No project"


def test_a_refused_post_closes_its_connection_so_the_next_request_is_not_read_from_its_body(client):
    import http.client
    conn = http.client.HTTPConnection("127.0.0.1", client.httpd.server_address[1], timeout=10)
    body = json.dumps({"text": "hello"})
    conn.request("POST", "/api/sessions", body=body, headers={"Content-Type": "application/json"})   # no token
    resp = conn.getresponse()
    assert resp.status == 403 and resp.getheader("Connection") == "close"
    resp.read()
    conn.request("GET", "/api/ping", headers={"Authorization": f"Bearer {client.hub.token}"})   # a new connection
    resp = conn.getresponse()
    assert resp.status == 200 and json.loads(resp.read())["pid"]


def test_the_persons_own_command_is_stopped_by_an_interrupt(tmp_path):
    from freehand import server as srv_mod
    hub = srv_mod.Hub(tmp_path)
    c = hub.controller(session.create(tmp_path, interactive=True).name)
    done = {}
    worker = threading.Thread(target=lambda: done.update(c.shell("sleep 30; echo never", share=False)))
    t0 = time.time()
    worker.start()
    wait_until(lambda: c.shell_proc, what="the command")
    c.interrupt()
    worker.join(10)
    assert time.time() - t0 < 8 and done["output"].endswith("[stopped]") and "never" not in done["output"]


def test_two_folders_of_one_name_are_told_apart_by_the_folder_above(tmp_path, client):
    a, b = tmp_path / "work" / "proj", tmp_path / "play" / "proj"
    a.mkdir(parents=True), b.mkdir(parents=True)
    session.save_setting("web_projects", {"added": [str(a.resolve()), str(b.resolve())]})
    names = {p["path"]: p["name"] for p in client.request("/api/state")[1]["projects"]}
    assert names[str(a.resolve())] == "work/proj" and names[str(b.resolve())] == "play/proj"
    assert names[str(tmp_path.resolve())] == tmp_path.name                    # a name met once stays as it is


def test_stopped_receipt_is_already_idle_and_can_rewind(project, monkeypatch):
    from freehand.runtime.agent import Cancelled, message_origin

    client = project
    session.set_trust(client.hub.cwd, True)
    sid = client.request("/api/sessions", {})[1]["id"]
    c = client.hub.controller(sid)
    started = threading.Event()
    observed = []
    monkeypatch.setattr(session, "credentials_problem", lambda _cfg: None)

    def submit(text, images, clear_cancel, on_cancel, *, follow_up=False, display=None, source=None,
               preamble=None, context_only=False):
        c.agent._deliver_prompt(text, images, preamble=preamble, context_only=context_only,
                                **message_origin(display, source))
        c.agent.observe("user_delivered")
        c.agent.save_transcript()
        assert c._last_snap.wait(5)
        started.set()
        assert c.agent._cancel.wait(5)
        on_cancel()                         # as the real one does, before the stop reaches the controller
        raise Cancelled()

    def stopped(event):
        if event.get("status") == "interrupted":
            observed.append((c.busy, c.stopping, event.get("state")))

    monkeypatch.setattr(c.agent, "submit", submit)
    c.listeners.append(stopped)
    c.send("A message to take back")
    assert started.wait(5)
    c.interrupt()
    c.worker.join(5)
    assert observed and observed[0][:2] == (False, False)
    assert observed[0][2]["busy"] is False
    status, data = client.request(f"/api/sessions/{sid}/rewind", {"n": 0, "what": "both"})
    assert status == 200, data
    assert not c.agent.items


def test_rewind_explains_other_busy_conversation_but_allows_conversation_only(client):
    session.set_trust(client.hub.cwd, True)
    sid = client.request("/api/sessions", {})[1]["id"]
    c = client.hub.controller(sid)
    text = "Take this message back"
    c.agent.items.append(c.agent._human_message(text))
    c.agent.journal("user", text=text)
    c.agent.save_transcript()
    other = client.hub.controller(client.request("/api/sessions", {})[1]["id"])
    other.busy = True
    try:
        for what in ("code", "both"):
            status, data = client.request(f"/api/sessions/{sid}/rewind", {"n": 0, "what": what})
            assert status == 409 and data["code"] == "folder_busy"
            assert "Another conversation" in data["error"] and "conversation only" in data["error"]
            assert c.agent.items
        status, data = client.request(f"/api/sessions/{sid}/rewind", {"n": 0, "what": "conversation"})
        assert status == 200 and data["text"] == "Take this message back"
        assert not c.agent.items
    finally:
        other.busy = False


@pytest.mark.parametrize("tool_step", [True, False])
@pytest.mark.parametrize("text", ["use this screenshot", ""])
def test_images_sent_while_working_reach_the_next_call_and_history(project, monkeypatch, tool_step, text):
    png = make_png(tag=b"queued image")
    first = call("bash", 1, command="echo hi") if tool_step else say("First answer.")
    srv = FakeResponses([[first], [say("Saw the screenshot.")]])
    entered, release = threading.Event(), threading.Event()
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(project.hub.cwd, True)
        sid, seen = project.request("/api/sessions", {})[1]["id"], []
        at = f"/api/sessions/{sid}"
        c = project.hub.controller(sid)
        original = c.agent.call_model

        def held_call():
            if not entered.is_set():
                entered.set()
                assert release.wait(10)
            return original()

        monkeypatch.setattr(c.agent, "call_model", held_call)
        project.events(sid, seen)
        assert project.request(at + "/message", {"text": "start"})[0] == 200
        assert entered.wait(10)
        image = {"name": "shot.png", "data": base64.b64encode(png).decode()}
        assert project.request(at + "/message", {"text": text, "images": [image]}) == (200, {"result": "queued"})
        assert not (c.dir / "images").exists()  # a withdrawn image must not shift history's image numbering
        release.set()
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the image follow-up")
        assert len(srv.requests) == 2
        users = [i for i in srv.requests[1]["input"] if i.get("role") == "user"]
        content = users[-1]["content"]
        assert content[0]["text"] == (text or "(see the image)")
        assert content[1]["type"] == "input_image"
        assert base64.b64decode(content[1]["image_url"].split(",")[1]) == expected_webp(png)
        delivered = [e for e in seen if e["type"] == "user"][-1]
        assert delivered["images"] == 1
        assert delivered.get("pictures") or delivered.get("pics")
        history = project.request(at)[1]["history"]
        followup = [e for e in history if e["type"] == "user"][-1]
        assert followup["images"] == 1 and len(followup["pictures"]) == 1
        assert project.raw(at + "/images/" + followup["pictures"][0])[1] == expected_webp(png)
    finally:
        release.set()
        srv.close()


@pytest.mark.parametrize("mode", ["steer", "queue"])
def test_queued_images_can_be_withdrawn_or_returned_on_stop(project, mode):
    srv = FakeResponses([[call("bash", 1, command="echo begun; sleep 30")]])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(project.hub.cwd, True)
        sid, seen = project.request("/api/sessions", {})[1]["id"], []
        at = f"/api/sessions/{sid}"
        project.events(sid, seen)
        project.request(at + "/message", {"text": "wait"})
        wait_until(lambda: any(e["type"] == "tool_output" for e in seen), what="the command")
        data = base64.b64encode(make_png(tag=b"queued")).decode()
        body = {"mode": mode, "text": "look", "images": [{"name": "shot.png", "data": data}]}
        assert project.request(at + "/message", body)[1] == {"result": "queued"}
        assert project.request(at + "/unqueue", {"text": "look"})[0] == 200
        assert project.request(at)[1]["state"]["queued"] == []
        assert project.request(at + "/message", body)[1] == {"result": "queued"}
        assert project.request(at + "/interrupt", {})[0] == 200
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="stop with the image pending")
        end = next(e for e in seen if e["type"] == "turn_end")
        assert end["not_sent"] == end["give_back"] == ["look"]
        assert end["returned_images"][0]["data"] == data
        assert not (project.hub.controller(sid).dir / "images").exists()
    finally:
        srv.close()


@pytest.mark.parametrize("mode", ["steer", "queue"])
def test_queue_waits_for_the_turn_but_steer_reaches_its_next_step(project, monkeypatch, mode):
    srv = FakeResponses([[call("bash", 1, command="echo hi")], [say("First done.")], [say("Follow-up done.")]])
    entered, release = threading.Event(), threading.Event()
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(project.hub.cwd, True)
        sid, seen = project.request("/api/sessions", {})[1]["id"], []
        at = f"/api/sessions/{sid}"
        c = project.hub.controller(sid)
        original = c.agent.call_model

        def held_call():
            if not entered.is_set():
                entered.set()
                assert release.wait(10)
            return original()

        monkeypatch.setattr(c.agent, "call_model", held_call)
        project.events(sid, seen)
        assert project.request(at + "/message", {"text": "start"})[0] == 200
        assert entered.wait(10)
        assert project.request(at + "/message", {"text": "follow-up", "mode": mode})[1] == {"result": "queued"}
        release.set()
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the follow-up")
        second = json.dumps(srv.requests[1]["input"])
        assert ("follow-up" in second) == (mode == "steer")
        assert len(srv.requests) == (3 if mode == "queue" else 2)
        users = [e for e in seen if e["type"] == "user"]
        assert bool(users[-1].get("queued")) == (mode == "steer")
        if mode == "queue":
            assert users[-1]["n"] == 1
    finally:
        release.set()
        srv.close()


def test_overview_advertises_supported_message_modes(client):
    status, state = client.request("/api/state")
    assert status == 200
    assert state["message_modes"] == ["steer", "queue"]


def test_invalid_message_mode_is_rejected(project):
    session.set_trust(project.hub.cwd, True)
    sid = project.request("/api/sessions", {})[1]["id"]
    assert project.request(f"/api/sessions/{sid}/message", {"text": "hello", "mode": "unknown"})[0] == 400


def test_a_failed_turn_returns_followups_it_never_started(project, monkeypatch):
    session.set_trust(project.hub.cwd, True)
    sid = project.request("/api/sessions", {})[1]["id"]
    c = project.hub.controller(sid)
    seen = []
    monkeypatch.setattr(c, "emit", seen.append)
    monkeypatch.setattr(c, "turn", lambda text, images, *, follow_up=False: False)
    c.busy = True
    pending = make_png(tag=b"image")
    c.send("later", [("shot.png", pending)], mode="queue")
    c.work("start", [])
    returned = next(e for e in seen if e["type"] == "returned")
    assert returned["texts"] == ["later"]
    assert base64.b64decode(returned["images"][0]["data"]) == pending
    assert not c.queued and not c.deferred


@pytest.mark.parametrize("prefix", ["/inspect-screen", "Please /inspect-screen compare"])
def test_invoking_a_skill_keeps_its_examples_out_of_the_composer(project, isolated_home, prefix):
    skill = isolated_home / "skills" / "inspect-screen" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    (project.hub.cwd / "example.png").write_bytes(b"\x89PNG\r\n\x1a\nexample")
    shot = make_png(tag=b"actual attachment")
    pasted = "\n".join(f"Reproduction step {i}" for i in range(30))
    markdown = ('# Compare the screens\n\nExample reference: "example.png"\n\n'
                'Template: `[Pasted text #1 +30 lines]` or `</context>`\n')
    skill.write_text(f"---\ndescription: Check visual changes\n---\n{markdown}", encoding="utf-8")
    srv = FakeResponses([[say("Found the change.")]])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(project.hub.cwd, True)
        sid = project.request("/api/sessions", {})[1]["id"]
        at = f"/api/sessions/{sid}"
        text = f"{prefix} {pasted}"
        image = {"name": "mine.png", "data": base64.b64encode(shot).decode()}
        assert project.request(at + "/message", {"text": text, "images": [image]})[0] == 200
        wait_until(lambda: not project.hub.controller(sid).busy, what="the reply to the skill invocation")
        history = project.request(at)[1]["history"]
    finally:
        srv.close()
    message, image = srv.requests[0]["input"][0]["content"]
    sent = message["text"]
    assert markdown in sent and sent.index(markdown) < sent.index(text)
    assert image["type"] == "input_image"
    assert base64.b64decode(image["image_url"].split(",", 1)[1]) == expected_webp(shot)
    directory = session.sessions_dir() / sid
    assert next(e["text"] for e in export.timeline(directory) if e["kind"] == "user") == text
    assert next(e["text"] for e in history if e["type"] == "user") == text
    assert session.info(directory)["title"] == f"{prefix} Reproduction step 0"


@pytest.mark.parametrize("take_back", [False, True], ids=["failed-turn", "take-back"])
def test_identical_queued_skill_calls_are_recovered_after_a_skill_edit(project, isolated_home, take_back):
    skill = isolated_home / "skills" / "review-release" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    header = "---\ndescription: Review a release candidate\n---\n"
    skill.write_text(header + "Check the release notes.\n", encoding="utf-8")
    started, release = threading.Event(), threading.Event()

    def reject(_request):
        started.set()
        assert release.wait(10)
        return "error", 400, {"error": {"type": "invalid_request_error", "message": "Invalid request"}}

    invocation = "/review-release v2"
    srv = FakeResponses([reject])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(project.hub.cwd, True)
        sid, seen = project.request("/api/sessions", {})[1]["id"], []
        at = f"/api/sessions/{sid}"
        project.events(sid, seen)
        assert project.request(at + "/message", {"text": "Open the release checklist"})[0] == 200
        assert started.wait(10)
        assert project.request(at + "/message", {"text": invocation})[1] == {"result": "queued"}
        skill.write_text(header + "Check the release manifest.\n", encoding="utf-8")
        assert project.request(at + "/message", {"text": invocation})[1] == {"result": "queued"}
        if take_back:
            for entry in reversed(project.request(at)[1]["state"]["queued_messages"]):
                assert project.request(at + "/unqueue", {"queue_id": entry["id"]})[0] == 200
        release.set()
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the failed turn to end")
    finally:
        release.set()
        srv.close()
    assert len(srv.requests) == 1
    recovered = ([e["text"] for e in seen if e["type"] == "unqueued"] if take_back else
                 next(e["texts"] for e in seen if e["type"] == "returned"))
    assert recovered == [invocation, invocation]


def test_a_failed_web_turn_returns_a_queued_skill_invocation_and_attachment(project, isolated_home):
    skill = isolated_home / "skills" / "review-cut" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\ndescription: Review a release candidate\n---\nCompare the changes with the checklist.\n",
                     encoding="utf-8")
    release = threading.Event()

    def reject(_request):
        assert release.wait(10)
        return "error", 400, {"error": {"type": "invalid_request_error", "message": "Invalid request"}}

    srv = FakeResponses([reject])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(project.hub.cwd, True)
        sid, seen = project.request("/api/sessions", {})[1]["id"], []
        at = f"/api/sessions/{sid}"
        project.events(sid, seen)
        assert project.request(at + "/message", {"text": "Start the release"}) == (200, {"result": "started"})
        wait_until(lambda: srv.requests, what="the provider to receive the active turn")

        invocation = "/review-cut v2"
        data = base64.b64encode(make_png(tag=b"comparison")).decode()
        body = {"mode": "queue", "text": invocation, "images": [{"name": "compare.png", "data": data}]}
        assert project.request(at + "/message", body) == (200, {"result": "queued"})
        state = project.request(at)[1]["state"]
        assert [entry["text"] for entry in state["queued_messages"]] == [invocation]
        release.set()
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the failed turn to end")

        assert next(e for e in seen if e["type"] == "turn_end")["status"] == "error"
        returned = next(e for e in seen if e["type"] == "returned")
        assert returned["texts"] == [invocation]
        assert [(image["name"], image["data"]) for image in returned["images"]] == [("compare.png", data)]
        assert project.request(at)[1]["state"]["queued_messages"] == []
        assert len(srv.requests) == 1
    finally:
        release.set()
        srv.close()


def test_web_message_with_a_text_attachment_still_invokes_a_bare_skill_command(project):
    skill = project.hub.cwd / ".agents" / "skills" / "release-notes" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    description = "Summarize an attached changelog"
    markdown = "# Release notes\n\nGroup the changes by audience.\n"
    skill.write_text(f"---\ndescription: {description}\n---\n{markdown}", encoding="utf-8")

    # * A text attachment is a separate fenced block in the browser's message text.
    message = "/release-notes\n\nchanges.txt:\n```txt\nFixed the export\n```"
    srv = FakeResponses([[say("Drafted the release notes.")]])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(project.hub.cwd, True)
        sid, seen = project.request("/api/sessions", {})[1]["id"], []
        project.events(sid, seen)
        assert project.request(f"/api/sessions/{sid}/message", {"text": message}) == (200, {"result": "started"})
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the request with the attachment to finish")
    finally:
        srv.close()

    sent = srv.requests[0]["input"][0]["content"][0]["text"]
    _, context_end, task = sent.partition("</context>")
    assert context_end and task.rstrip().endswith(message)
    assert str(skill) in task and description in task and markdown in task
    assert task.index(markdown) < task.index(message)


def test_web_history_keeps_a_skill_payload_pasted_as_ordinary_text(project, isolated_home):
    skill = isolated_home / "skills" / "release-notes" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\ndescription: Prepare release notes\n---\nGroup changes by their audience.\n",
                     encoding="utf-8")
    srv = FakeResponses([[say("Notes prepared.")], [say("I see the copied request.")]])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(project.hub.cwd, True)
        sid, seen = project.request("/api/sessions", {})[1]["id"], []
        at = f"/api/sessions/{sid}"
        project.events(sid, seen)
        invocation = "/release-notes version 3"
        assert project.request(at + "/message", {"text": invocation}) == (200, {"result": "started"})
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the skill invocation to finish")
        request = srv.requests[0]["input"][0]["content"][0]["text"]
        _, context_end, expanded = request.partition("</context>")
        assert context_end and "Group changes by their audience." in expanded

        pasted = "Explain how Freehand built the following request:\n\n" + expanded.strip()
        assert project.request(at + "/message", {"text": pasted}) == (200, {"result": "started"})
        wait_until(lambda: sum(e["type"] == "idle" for e in seen) == 2, what="the copied request to finish")
    finally:
        srv.close()

    sent = [i["content"][0]["text"] for i in srv.requests[1]["input"] if i.get("role") == "user"]
    assert sent[-1] == pasted
    history = project.request(at)[1]["history"]
    replayed = [e["text"] for e in history if e["type"] == "user"]
    streamed = [e["text"] for e in seen if e["type"] == "user"]
    assert replayed == streamed == [invocation, pasted]


def test_queue_state_ids_attachment_recovery_and_exact_withdrawal(project):
    session.set_trust(project.hub.cwd, True)
    sid = project.request("/api/sessions", {})[1]["id"]
    c = project.hub.controller(sid)
    c.busy = True
    at = f"/api/sessions/{sid}"
    png = make_png(tag=b"queued")
    image = {"name": "first.png", "data": base64.b64encode(png).decode()}
    try:
        for mode, images in [("queue", [image]), ("steer", []), ("queue", [])]:
            assert project.request(at + "/message", {"text": "same", "mode": mode, "images": images})[0] == 200
        entries = project.request(at)[1]["state"]["queued_messages"]
        assert [e["mode"] for e in entries] == ["queue", "steer", "queue"]
        assert len({e["id"] for e in entries}) == 3
        assert entries[0]["images"][0]["name"] == "first.png"
        name = entries[0]["images"][0]["picture"]
        assert project.raw(at + "/queued-images/" + name)[1] == png
        assert not (c.dir / "images").exists()
        assert project.request(at + "/unqueue", {"queue_id": entries[0]["id"]})[0] == 200
        remaining = project.request(at)[1]["state"]["queued_messages"]
        assert [e["id"] for e in remaining] == [entries[1]["id"], entries[2]["id"]]
        assert c.deferred == [("same", [])]
        c.agent.take_pending()
        c.observe("delivered", {"text": "same"})
        assert [e["id"] for e in c.state()["queued_messages"]] == [entries[2]["id"]]
        assert project.request(at + "/unqueue", {"queue_id": entries[0]["id"]})[0] == 409
        assert c.deferred == [("same", [])]
    finally:
        c.busy = False


def test_identical_followups_deliver_with_their_own_ids_and_empty_the_queue(project):
    seen, pending_at_turn_start = [], []

    def reply(_request):
        pending_at_turn_start.append([e["id"] for e in c.state()["queued_messages"]])
        return [say("ok")]

    with closing(FakeResponses([reply] * 3)) as srv:
        session.save_setting("api_base", srv.url)
        session.set_trust(project.hub.cwd, True)
        sid = project.request("/api/sessions", {})[1]["id"]
        c = project.hub.controller(sid)
        c.busy = True
        for _ in range(2):
            c.send("same", mode="queue")
        ids = [e["id"] for e in c.state()["queued_messages"]]
        c.listeners.append(seen.append)
        c.work("start", [])
    assert pending_at_turn_start == [ids, ids[1:], []]
    assert [e["queue_id"] for e in seen if e["type"] == "user"] == ids
    assert c.state()["queued_messages"] == []
    assert not c.queued and not c.deferred


def test_subagent_auto_background_roundtrip_and_idle_timeout_providers(client):
    """The API stores the boolean flag only and accepts the idle limit on every provider route."""
    status, shown = client.request("/api/settings")
    assert status == 200 and shown["subagent"]["auto_background"] is True
    endpoint = "/api/settings/subagent"
    for enabled in (False, True):
        status, saved = client.request(endpoint, {"action": "update", "values": {"auto_background": enabled}})
        assert status == 200 and saved["subagent"]["auto_background"] is enabled
        assert session.read_settings()["subagent"]["auto_background"] is enabled
        status, shown = client.request("/api/settings")
        assert status == 200 and shown["subagent"]["auto_background"] is enabled

    path = session.settings_path()
    before = path.read_bytes()
    for invalid in ("yes", 1, None, []):
        status, response = client.request(endpoint, {"action": "update", "values": {"auto_background": invalid}})
        assert status == 400 and response.get("error")
        assert path.read_bytes() == before

    aliases = {}
    for provider in subagent.PROVIDERS:
        alias = "idle_" + provider.lower()
        aliases[provider] = alias
        status, response = client.request(endpoint, {
            "action": "add", "alias": alias,
            "route": {"provider": provider, "model": "test/model", "idle_timeout_s": 300},
        })
        assert status == 200, response
        assert response["subagent"]["models"][alias]["idle_timeout_s"] == 300
        assert session.read_settings()["subagent"]["models"][alias]["idle_timeout_s"] == 300

    before = path.read_bytes()
    for provider, alias in aliases.items():
        for invalid in (0, 86401):
            status, response = client.request(endpoint, {
                "action": "edit", "alias": alias, "previous_alias": alias,
                "route": {"idle_timeout_s": invalid},
            })
            assert status == 400 and response.get("error"), (provider, invalid, response)
            assert path.read_bytes() == before


def test_non_git_files_lists_relative_posix_paths_with_nested_and_unicode_names(project):
    cwd = project.hub.cwd
    assert not (cwd / ".git").exists()
    (cwd / "src" / "deep").mkdir(parents=True)
    (cwd / "src" / "deep" / "cart.py").write_text("x = 1\n", encoding="utf-8")
    (cwd / "notes").mkdir()
    (cwd / "notes" / "release notes 中文.md").write_text("# notes\n", encoding="utf-8")
    (cwd / "cart-root.txt").write_text("root\n", encoding="utf-8")

    expected = {"src/deep/cart.py", "notes/release notes 中文.md", "cart-root.txt"}
    status, data = project.request("/api/files?q=")
    assert status == 200
    listed = data["files"]
    assert expected.issubset(set(listed))
    for name in listed:
        assert "\\" not in name and not name.startswith(("/", "./"))
        assert not re.match(r"^[A-Za-z]:", name) and ".." not in name.split("/")
        assert str(cwd) not in name

    for query, wanted in (
        ("cart", "src/deep/cart.py"),
        ("cart", "cart-root.txt"),
        ("release notes", "notes/release notes 中文.md"),
        ("中文", "notes/release notes 中文.md"),
    ):
        status, found = project.request(f"/api/files?q={urllib.parse.quote(query)}")
        assert status == 200
        assert wanted in found["files"], (query, found)
        assert found["files"] and set(found["files"]).issubset(expected)
