"""`freehand web`'s API for what the page does beyond a turn: following another process's turn, a reply stopped
midway, images sent again, slash commands that are messages, pins and archives, a long sidebar."""
from __future__ import annotations

import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from edit_helpers import expected_webp
from fakes import SERVER_POLL_INTERVAL, FakeResponses, say, send_sse, stream_events
from waiting import wait_until
from test_server import Client
from freehand import server, session
from freehand.runtime.agent import Agent

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5E"
                       "rkJggg==")


def _client(tmp_path, url):
    c = Client(tmp_path / "project")
    session.save_setting("api_base", url)
    session.set_trust(c.hub.cwd, True)
    return c


def test_a_turn_another_process_runs_is_followed_and_a_message_sent_meanwhile_is_refused(tmp_path, isolated_home):
    def slow(body):
        time.sleep(1.5)
        return [say("from the terminal")]
    srv = FakeResponses([[say("first")], slow, [say("after it")]])
    client = _client(tmp_path, srv.url)
    try:
        sid, seen = client.request("/api/sessions", {})[1]["id"], []
        at = f"/api/sessions/{sid}"
        client.events(sid, seen)
        client.request(at + "/message", {"text": "hello"})
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the first turn")
        other = Agent(session.sessions_dir() / sid)          # the terminal, on the same session
        other.log_to_stderr = False
        other.start()
        threading.Thread(target=other.submit, args=("asked in the terminal",), daemon=True).start()
        wait_until(lambda: any(e["type"] == "external" and e["state"]["elsewhere"] for e in seen),
                   what="the page to hear of the other turn")
        status, refused = client.request(at + "/message", {"text": "me too"})
        assert status == 409 and "another Freehand window or terminal" in refused["error"]
        assert client.request("/api/state")[1]["sessions"][0]["busy"] is True     # the sidebar says it works
        wait_until(lambda: any(e["type"] == "external" and e.get("done") for e in seen), timeout=15,
                   what="the other turn to end")
        done = next(e for e in seen if e["type"] == "external" and e.get("done"))
        assert done["state"]["elsewhere"] is False
        assert [e["text"] for e in done["history"] if e["type"] == "assistant"] == ["first", "from the terminal"]
        assert client.request(at + "/message", {"text": "and now here"})[0] == 200
        wait_until(lambda: len([e for e in seen if e["type"] == "idle"]) >= 2, what="the turn here")
    finally:
        client.close()
        srv.close()
    sent = json.dumps(srv.requests[2]["input"])
    assert "asked in the terminal" in sent and "from the terminal" in sent and "me too" not in sent
    assert sent.count("<context>") == 1                       # the session's context went in once


class Stalls:
    """A Responses API that streams the start of a reply and then waits; the next request is answered at once."""

    def __init__(self):
        self.requests, self.stop = [], threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                outer.requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                if len(outer.requests) > 1:
                    send_sse(self, stream_events({"id": "r2", "status": "completed", "model": "fake",
                                                  "output": [say("go on")], "usage": {}}))
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for ev in ({"type": "response.created", "response": {"id": "r1", "output": []}},
                           {"type": "response.output_text.delta", "output_index": 0, "delta": "Half of a "},
                           {"type": "response.output_text.delta", "output_index": 0, "delta": "reply"}):
                    self.wfile.write(f"event: {ev['type']}\ndata: {json.dumps(ev)}\n\n".encode())
                self.wfile.flush()
                outer.stop.wait(20)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL},
                         daemon=True).start()

    def close(self):
        self.stop.set()
        self.httpd.shutdown()
        self.httpd.server_close()


def test_a_reply_stopped_midway_is_kept_for_the_model_and_the_history(tmp_path, isolated_home):
    srv = Stalls()
    client = _client(tmp_path, srv.url)
    try:
        sid, seen = client.request("/api/sessions", {})[1]["id"], []
        at = f"/api/sessions/{sid}"
        client.events(sid, seen)
        client.request(at + "/message", {"text": "tell me"})
        wait_until(lambda: "".join(e.get("delta", "") for e in seen if e["type"] == "text") == "Half of a reply",
                   what="the start of the reply")
        client.request(at + "/interrupt", {})
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the stop")
        assert next(e for e in seen if e["type"] == "turn_end")["kept"] is True
        history = client.request(at)[1]["history"]
        assert [(e["type"], e.get("text"), e.get("cut")) for e in history[1:3]] == [
            ("assistant", "Half of a reply", True), ("interrupt", None, None)]
        client.request(at + "/message", {"text": "go on"})
        wait_until(lambda: len([e for e in seen if e["type"] == "idle"]) >= 2, what="the next turn")
    finally:
        client.close()
        srv.close()
    again = srv.requests[1]["input"]
    said = [i for i in again if i.get("role") == "assistant"]
    assert said and said[-1]["content"] == [{"type": "output_text", "text": "Half of a reply"}]
    assert again.index(said[-1]) < len(again) - 1             # before the message that follows it


def test_images_of_a_message_come_back_with_a_rewind_and_are_sent_again(tmp_path, isolated_home):
    srv = FakeResponses([[say("A dot.")], [say("Still a dot.")]])
    client = _client(tmp_path, srv.url)
    try:
        sid, seen = client.request("/api/sessions", {})[1]["id"], []
        at = f"/api/sessions/{sid}"
        client.events(sid, seen)
        client.request(at + "/message", {"text": "what is this?",
                                         "images": [{"name": "dot.png", "data": base64.b64encode(PNG).decode()}]})
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the turn")
        status, back = client.request(at + "/rewind", {"n": 0, "what": "conversation"})
        assert status == 200 and back["pictures"] == ["0001.webp"] and back["text"] == "what is this?"
        assert client.request(at + "/message", {"text": "x", "pictures": ["../config.json"]})[0] == 404
        assert client.request(at + "/message", {"text": back["text"], "pictures": back["pictures"]})[0] == 200
        wait_until(lambda: len([e for e in seen if e["type"] == "idle"]) >= 2, what="the turn again")
        history = client.request(at)[1]["history"]
        assert len([e for e in history if e["type"] == "user"]) == 1
        assert client.raw(f"{at}/images/{history[0]['pictures'][0]}")[1] == expected_webp(PNG)
    finally:
        client.close()
        srv.close()
    assert '"input_image"' in json.dumps(srv.requests[1]["input"])


def test_slash_commands_that_are_messages_are_listed_and_sent_as_their_text(tmp_path, isolated_home):
    srv = FakeResponses([[say("ok")], [say("ok")]])
    client = _client(tmp_path, srv.url)
    try:
        mine = isolated_home / "commands"
        mine.mkdir(parents=True)
        (mine / "hello.md").write_text("---\ndescription: say hello\n---\nSay hello to $ARGUMENTS.\n")
        (mine / "model.md").write_text("not this one\n")                # the page's own /model stays the page's
        status, listed = client.request("/api/commands")
        names = {c["name"]: c for c in listed["commands"]}
        assert status == 200 and {"hello", "init", "review"} <= set(names) and "model" not in names
        assert names["hello"]["description"] == "say hello" and "path" not in names["hello"]
        sid, seen = client.request("/api/sessions", {})[1]["id"], []
        at = f"/api/sessions/{sid}"
        client.events(sid, seen)
        assert {c["name"] for c in client.request(f"/api/commands?session={sid}")[1]["commands"]} == set(names)
        client.request(at + "/message", {"text": "/hello the world"})
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the turn")
        client.request(at + "/message", {"text": "/nothing-like-it stays as written"})
        wait_until(lambda: len([e for e in seen if e["type"] == "idle"]) >= 2, what="the second turn")
    finally:
        client.close()
        srv.close()
    assert "Say hello to the world." in json.dumps(srv.requests[0]["input"])
    assert "/nothing-like-it stays as written" in json.dumps(srv.requests[1]["input"])


def _listed(d, title, asked):
    session.set_title(d, title)
    (d / "messages.json").write_text(json.dumps([{"items": 0, "commit": None, "text": title, "time": asked}]))


def test_sessions_are_pinned_and_archived_and_the_sidebar_lists_every_project(tmp_path, isolated_home):
    client = Client(tmp_path / "home")
    try:
        here = client.hub.cwd
        ids = []
        for i in range(3):
            d = session.create(here, interactive=True)
            _listed(d, f"talk {i}", 1000.0 + i)
            ids.append(d.name)
        oldest, middle, newest = ids
        state = lambda q="": client.request("/api/state" + q)[1]       # noqa: E731
        assert [s["id"] for s in state()["sessions"]] == [newest, middle, oldest]
        assert client.request(f"/api/sessions/{oldest}/flag", {"name": "pinned", "on": True})[0] == 200
        assert client.request(f"/api/sessions/{middle}/flag", {"name": "archived", "on": True})[0] == 200
        assert client.request(f"/api/sessions/{middle}/flag", {"name": "starred", "on": True})[0] == 400
        listed = state()
        assert [s["id"] for s in listed["sessions"]] == [oldest, newest] and listed["sessions"][0]["pinned"]
        assert listed["projects"][0]["archived"] == 1 and listed["projects"][0]["count"] == 2
        hits = client.request("/api/search?q=talk%201")[1]["hits"]        # archived, and still found
        assert [(h["id"], h["archived"]) for h in hits] == [(middle, True)]
        assert json.loads((session.sessions_dir() / middle / "session.json").read_text())["archived"] is True
        client.request(f"/api/sessions/{middle}/flag", {"name": "archived", "on": False})
        assert len(state()["sessions"]) == 3

        # more projects than are listed at first, and a project with more sessions than are sent at first
        for i in range(server.MAX_LISTED + 2):
            folder = tmp_path / f"proj-{i:02d}"
            folder.mkdir()
            _listed(session.create(folder, interactive=True), f"in {i}", 2000.0 + i)
        crowded = tmp_path / "proj-00"
        for i in range(server.MAX_LISTED):
            _listed(session.create(crowded, interactive=True), f"more {i}", 500.0 + i)
        first = state()
        assert len(first["projects"]) == server.MAX_LISTED and first["projects_total"] == server.MAX_LISTED + 3
        every = state(f"?projects=1000&all={crowded}")
        assert len(every["projects"]) == server.MAX_LISTED + 3
        full = next(p for p in every["projects"] if p["path"] == str(crowded))
        assert len(full["sessions"]) == full["count"] == server.MAX_LISTED + 1
        found = client.request("/api/search?q=proj-0")[1]
        assert {p["name"] for p in found["projects"]} >= {"proj-00", "proj-01"} and found["hits"]  # by project name
        status, err = client.request("/api/projects", {"path": str(tmp_path / "no-such-folder")})
        assert status == 400 and err["error"].endswith("does not exist.")
    finally:
        client.close()


def test_a_service_that_needs_no_key_is_not_said_to_be_signed_out_and_models_are_listed_before_a_session(
        tmp_path, isolated_home, monkeypatch):
    srv = FakeResponses([])
    client = _client(tmp_path, srv.url)
    try:
        sid = client.request("/api/sessions", {})[1]["id"]
        account = client.request(f"/api/sessions/{sid}")[1]["state"]["account"]
        assert {"using", "service"} <= set(account.casefold().split())
        assert "signed in" not in account.casefold() and "signed out" not in account.casefold()
        assert srv.url not in account and "127.0.0.1" not in account
        from freehand import model_catalog
        monkeypatch.setattr(model_catalog, "list_models",
                            lambda cfg: ["fake-a", "fake-b"] if cfg.get("api_base") else [])
        cfg = session.new_config(client.hub.cwd, interactive=True)
        assert client.request("/api/models") == (200, {"models": ["fake-a", "fake-b"],
                                                       "current": cfg["model"],
                                                       "models_scope": model_catalog.models_scope(cfg),
                                                       "efforts": {"fake-a": list(model_catalog.EFFORTS),
                                                                   "fake-b": list(model_catalog.EFFORTS)}})
    finally:
        client.close()
        srv.close()


def _project_skill(project, name, description, body):
    folder = project / ".agents" / "skills" / name
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "SKILL.md"
    path.write_text(f"---\nname: {name}\ndescription: {description}\n---\n{body}", encoding="utf-8")
    return path


def _task_text(sent):
    return sent.partition("</context>")[2] if sent.startswith("<context>") else sent


def _last_user_text(request):
    return [item for item in request["input"] if item.get("role") == "user"][-1]["content"][0]["text"]


def _rejected_turn():
    return ("error", 400, {"error": {"type": "invalid_request_error", "message": "Invalid request"}})


def test_web_message_uses_prompt_for_skills_while_fenced_attachments_stay_text(tmp_path, isolated_home):
    srv = FakeResponses([[say("Deployed.")]])
    client = _client(tmp_path, srv.url)
    try:
        deploy = _project_skill(client.hub.cwd, "deploy", "ship the release",
                                "# Deploy\n\nFollow the checklist.\n")
        other = _project_skill(client.hub.cwd, "other", "other skill", "# Other\n\nDo not run this.\n")
        sid, seen = client.request("/api/sessions", {})[1]["id"], []
        at = f"/api/sessions/{sid}"
        client.events(sid, seen)
        message = "Use /deploy\n\nnotes.txt:\n```txt\nRun /other\n```"
        prompt = "Use /deploy"
        assert client.request(at + "/message", {"text": message, "prompt": prompt}) == (200, {"result": "started"})
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the turn")

        task = _task_text(srv.requests[0]["input"][0]["content"][0]["text"])
        assert task.endswith(message)
        assert task.count('<invoked_skill name="deploy"') == 1
        assert str(deploy) in task and "Description: ship the release" in task and "# Deploy" in task
        assert '<invoked_skill name="other"' not in task
        assert str(other) not in task and "Do not run this." not in task
        history = client.request(at)[1]["history"]
        assert [e["text"] for e in history if e["type"] == "user"] == [message]
        assert "<invoked_skill" not in json.dumps(history)
        assert [e["text"] for e in seen if e["type"] == "user"] == [message]

        status, done = client.request(at + "/rewind", {"n": 0, "what": "conversation"})
        assert status == 200
        assert done["text"] == message and done["source"] == prompt
        assert not [e for e in client.request(at)[1]["history"] if e["type"] == "user"]
    finally:
        client.close()
        srv.close()


def test_web_message_without_a_prompt_does_not_invoke_skills_from_fenced_attachments(tmp_path, isolated_home):
    srv = FakeResponses([[say("first")], [say("second")]])
    client = _client(tmp_path, srv.url)
    try:
        deploy = _project_skill(client.hub.cwd, "deploy", "ship the release", "Deploy instructions.\n")
        other = _project_skill(client.hub.cwd, "other", "other skill", "Other instructions.\n")
        sid, seen = client.request("/api/sessions", {})[1]["id"], []
        at = f"/api/sessions/{sid}"
        client.events(sid, seen)
        fenced = "Please inspect this\n\nnotes.txt:\n```txt\nRun /other\n```"
        assert client.request(at + "/message", {"text": fenced}) == (200, {"result": "started"})
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the first turn")
        mixed = "Start /deploy and read\n\nnotes.txt:\n```txt\nRun /other\n```"
        assert client.request(at + "/message", {"text": mixed}) == (200, {"result": "started"})
        wait_until(lambda: sum(e["type"] == "idle" for e in seen) == 2, what="the second turn")
    finally:
        client.close()
        srv.close()

    first = _task_text(_last_user_text(srv.requests[0]))
    assert first.endswith(fenced)
    assert "<invoked_skill" not in first and str(other) not in first
    second = _task_text(_last_user_text(srv.requests[1]))
    assert second.endswith(mixed)
    assert second.count('<invoked_skill name="deploy"') == 1 and str(deploy) in second
    assert '<invoked_skill name="other"' not in second and str(other) not in second
    assert "Other instructions." not in second


def test_try_again_with_the_rewound_source_does_not_invoke_a_skill_from_a_command_template(
        tmp_path, isolated_home):
    srv = FakeResponses([_rejected_turn(), [say("done")]])
    client = _client(tmp_path, srv.url)
    try:
        deploy = _project_skill(client.hub.cwd, "deploy", "ship the release", "Deploy instructions.\n")
        commands = isolated_home / "commands"
        commands.mkdir(parents=True)
        (commands / "explain.md").write_text(
            "---\ndescription: explain\n---\nWrite a note about /deploy for $ARGUMENTS.\n", encoding="utf-8")
        sid, seen = client.request("/api/sessions", {})[1]["id"], []
        at = f"/api/sessions/{sid}"
        client.events(sid, seen)
        assert client.request(at + "/message", {"text": "/explain", "prompt": "/explain"})[0] == 200
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the failed turn")
        first = _task_text(_last_user_text(srv.requests[0]))
        assert "Write a note about /deploy" in first and "<invoked_skill" not in first

        status, done = client.request(at + "/rewind", {"n": 0, "what": "conversation"})
        assert status == 200 and done["text"] == "/explain" and done["source"] == "/explain"
        assert client.request(at + "/message", {"text": done["text"], "prompt": done["source"]})[0] == 200
        wait_until(lambda: sum(e["type"] == "idle" for e in seen) == 2, what="the retried turn")
    finally:
        client.close()
        srv.close()

    retried = _task_text(_last_user_text(srv.requests[1]))
    assert "Write a note about /deploy" in retried
    assert "<invoked_skill" not in retried
    assert str(deploy) not in retried and "Deploy instructions." not in retried


def test_try_again_of_a_skill_command_still_expands_the_skill_after_a_rewind(tmp_path, isolated_home):
    srv = FakeResponses([_rejected_turn(), [say("deployed")]])
    client = _client(tmp_path, srv.url)
    try:
        deploy = _project_skill(client.hub.cwd, "deploy", "ship the release", "Deploy instructions.\n")
        sid, seen = client.request("/api/sessions", {})[1]["id"], []
        at = f"/api/sessions/{sid}"
        client.events(sid, seen)
        assert client.request(at + "/message", {"text": "/deploy", "prompt": "/deploy"})[0] == 200
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the failed turn")
        assert '<invoked_skill name="deploy"' in _task_text(_last_user_text(srv.requests[0]))

        status, done = client.request(at + "/rewind", {"n": 0, "what": "conversation"})
        assert status == 200 and done["text"] == "/deploy" and done["source"] == "/deploy"
        assert client.request(at + "/message", {"text": done["text"], "prompt": done["source"]})[0] == 200
        wait_until(lambda: sum(e["type"] == "idle" for e in seen) == 2, what="the retried turn")
    finally:
        client.close()
        srv.close()

    retried = _task_text(_last_user_text(srv.requests[1]))
    assert retried.count('<invoked_skill name="deploy"') == 1
    assert str(deploy) in retried and "Deploy instructions." in retried


def test_a_queued_web_skill_message_shows_raw_display_without_internal_origin(tmp_path, isolated_home):
    entered, release = threading.Event(), threading.Event()

    def hold(_body):
        entered.set()
        assert release.wait(10)
        return [say("first done")]

    srv = FakeResponses([hold, [say("second done")]])
    client = _client(tmp_path, srv.url)
    try:
        deploy = _project_skill(client.hub.cwd, "deploy", "ship the release", "Deploy instructions.\n")
        sid, seen = client.request("/api/sessions", {})[1]["id"], []
        at = f"/api/sessions/{sid}"
        client.events(sid, seen)
        assert client.request(at + "/message", {"text": "start", "prompt": "start"})[0] == 200
        assert entered.wait(10)
        queued = "Use /deploy for staging"
        body = {"mode": "queue", "text": queued, "prompt": queued}
        assert client.request(at + "/message", body) == (200, {"result": "queued"})
        state = client.request(at)[1]["state"]
        entries = state["queued_messages"]
        assert [entry["text"] for entry in entries] == [queued]
        assert all(not key.startswith("_") for entry in entries for key in entry)
        assert "_origin" not in json.dumps(state) and "<invoked_skill" not in json.dumps(state)
        release.set()
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="both turns")
        history = client.request(at)[1]["history"]
        assert [e["text"] for e in history if e["type"] == "user"] == ["start", queued]
        assert [e["text"] for e in seen if e["type"] == "user"] == ["start", queued]
    finally:
        release.set()
        client.close()
        srv.close()

    assert len(srv.requests) == 2
    sent = _task_text(_last_user_text(srv.requests[1]))
    assert sent.count('<invoked_skill name="deploy"') == 1
    assert str(deploy) in sent and "Deploy instructions." in sent and queued in sent
