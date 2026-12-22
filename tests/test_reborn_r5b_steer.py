"""R.5b live steering on a scripted Responses WebSocket service, including ACK failures and config changes."""
from __future__ import annotations

import base64
import hashlib
import json
import queue
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from fake_ws import GUID, _frame, _read_frame
from fakes import call, say, stream_events
from freehand import session
from freehand.runtime import shellenv
from freehand.runtime.agent import Agent
from r5b_helpers import RESPONSES, item_text
import test_subagent as subagent_fixtures
from waiting import wait_until

relay = subagent_fixtures.relay


@pytest.fixture(autouse=True)
def _clean_guard_env(monkeypatch):
    """Keep delegated-session guards out of subagent schemas and steering behavior."""
    for key in shellenv.GUARD_ENV:
        monkeypatch.delenv(key, raising=False)


def updates_in(items):
    text = "\n".join(item_text(item) for item in items)
    return re.findall(r"<context_update>.*?</context_update>", text, re.S)


class SteerService:
    """Real WebSocket endpoint with gates for response.created, steer ACK and manual completion."""

    def __init__(self, script):
        self.script = list(script)
        self.creates: list[dict] = []
        self.steers: list[dict] = []
        self.http: list[dict] = []
        self.entered = threading.Event()
        self.holding = threading.Event()
        self.steer_received = threading.Event()
        self._inbox = None
        srv = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                srv.http.append(body)
                entry = srv.script.pop(0) if srv.script else [say("script exhausted")]
                output = entry.get("output") if isinstance(entry, dict) else entry
                resp = {"id": f"http{len(srv.http)}", "status": "completed", "model": "fake", "output": output,
                        "usage": {"input_tokens": 10, "output_tokens": 1}}
                data = "".join(f"data: {json.dumps(e)}\n\n" for e in stream_events(resp)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                accept = base64.b64encode(hashlib.sha1((self.headers["Sec-WebSocket-Key"] + GUID).encode()).digest())
                self.send_response(101)
                self.send_header("Upgrade", "websocket")
                self.send_header("Connection", "Upgrade")
                self.send_header("Sec-WebSocket-Accept", accept.decode())
                self.end_headers()
                self.wfile.flush()
                inbox: queue.Queue = queue.Queue()
                srv._inbox = inbox

                def reader():
                    try:
                        while True:
                            op, data = _read_frame(self.rfile)
                            if op == 8:
                                break
                            if op == 1:
                                inbox.put(json.loads(data))
                    except Exception:  # noqa: BLE001
                        inbox.put(None)

                threading.Thread(target=reader, daemon=True).start()
                send = lambda ev: (self.wfile.write(_frame(ev)), self.wfile.flush())  # noqa: E731
                while True:
                    msg = inbox.get()
                    if msg is None or msg.get("type") != "response.create":
                        return
                    srv.creates.append(msg)
                    srv.entered.set()
                    entry = srv.script.pop(0) if srv.script else [say("script exhausted")]
                    spec = entry if isinstance(entry, dict) else {"output": entry}
                    number = len(srv.creates)
                    resp = {"id": f"resp{number}", "status": "completed", "model": "fake",
                            "output": spec.get("output", []),
                            "usage": {"input_tokens": 100, "output_tokens": 5}}
                    events = list(stream_events(resp))
                    gate = spec.get("wait_created")
                    if gate is not None and not gate.wait(15):
                        return
                    for ev in events[:-1]:
                        send(ev)
                    if not spec.get("hold"):
                        send(events[-1])
                        continue
                    srv.holding.set()
                    while True:
                        try:
                            steer = inbox.get(timeout=15)
                        except queue.Empty:
                            return
                        if steer is None:
                            return
                        if steer.get("type") == "__release__":
                            send(events[-1])
                            break
                        if steer.get("type") != "response.steer":
                            continue
                        srv.steers.append(steer)
                        srv.steer_received.set()
                        gate = spec.get("wait_ack")
                        if gate is not None and not gate.wait(15):
                            return
                        previous = steer.get("previous_response_id")
                        if spec.get("ack") == "failed":
                            send({"type": "response.steer.failed",
                                  "steer": {"id": "steer1", "previous_response_id": previous},
                                  "error": {"code": "steer_failed", "message": "scripted failure"}})
                            send(events[-1])
                            break
                        send({"type": "response.steer.accepted",
                              "steer": {"id": "steer1", "previous_response_id": previous}})
                        send(events[-1])
                        continuation = spec.get("continue")
                        if continuation is not None:
                            number += 1
                            nxt = {"id": f"resp{number}", "status": "completed", "model": "fake",
                                   "output": continuation, "usage": {"input_tokens": 120, "output_tokens": 3}}
                            for ev in stream_events(nxt):
                                send(ev)
                        break

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def release(self):
        assert self._inbox is not None
        self._inbox.put({"type": "__release__"})

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def start_ws_agent(tmp_path, service, **overrides):
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    (project / "AGENTS.md").write_text("RULE_A\n", encoding="utf-8")
    session.set_trust(project, True)
    config = {"provider": RESPONSES, "api_base": service.url, "model": "fake-model", "auth": "none",
              "api_key_env": None, "mid_turn_steering": True, "status_line": False}
    config.update(overrides)
    root = session.create(project, interactive=True, web=True, overrides=config)
    agent = Agent(root)
    agent.log_to_stderr = False
    agent.start()
    agent.steerable = True
    return root, agent, project


def submit_while_steering(agent, service, text, steer, before=None):
    result = {}
    creates = len(service.creates)

    def run():
        result["reply"] = agent.submit(text)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    wait_until(lambda: len(service.creates) == creates + 1 and service.holding.is_set(),
               what="the held WebSocket response")
    if before is not None:
        before()
    agent.queue_message(steer)
    thread.join(20)
    assert not thread.is_alive()
    return result["reply"]


def test_live_steer_ack_commits_instruction_update_once(tmp_path):
    """An acknowledged live steer adds one delta, keeps item order and never repeats the notice later."""
    service = SteerService([
        [say("first answer")],
        {"output": [say("Half a poem.")], "hold": True, "continue": [say("Steered.")]},
        [say("third answer")],
    ])
    try:
        root, agent, project = start_ws_agent(tmp_path, service)
        assert agent.submit("first question") == ("replied", "first answer")
        edit = lambda: (project / "AGENTS.md").write_text("RULE_B\n", encoding="utf-8")
        reply = submit_while_steering(agent, service, "write a poem", "stop, steer this", before=edit)
        assert reply[0] == "replied" and reply[1].endswith("Steered.")
        assert len(service.steers) == 1
        wire = service.steers[0]
        assert wire["previous_response_id"] is not None
        assert "stop, steer this" in wire["input"]
        assert wire["input"].count("<context_update>") == 1 and "RULE_B" in wire["input"]
        items = json.loads((root / "transcript.json").read_text(encoding="utf-8"))["items"]
        updates = updates_in(items)
        assert len(updates) == 1 and "RULE_B" in updates[0]
        texts = [item_text(item) for item in items]
        assert texts.index("Half a poem.") < texts.index("stop, steer this") < texts.index("Steered.")
        journal = [json.loads(line) for line in
                   (root / "log" / "journal.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        steered = [row for row in journal if row.get("kind") == "user" and row.get("steered")]
        assert len(steered) == 1 and steered[0]["text"] == "stop, steer this"

        assert agent.submit("third question") == ("replied", "third answer")
        dumped = json.dumps(service.creates[-1]["input"], ensure_ascii=False)
        assert dumped.count("RULE_B") == 1
    finally:
        service.close()
        agent.cancel()


def test_two_early_steers_keep_fifo_and_commit_baseline_only_after_created(tmp_path):
    """Two messages before response.created leave the second in the inbox and commit one delta on continuation."""
    created = threading.Event()
    service = SteerService([
        [say("first answer")],
        {"output": [say("Before")], "wait_created": created, "hold": True,
         "continue": [say("After first")]},
        [say("after second")],
    ])
    try:
        root, agent, project = start_ws_agent(tmp_path, service)
        assert agent.submit("first question") == ("replied", "first answer")
        result = {}

        def run():
            result["reply"] = agent.submit("second question")

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        wait_until(lambda: len(service.creates) == 2, what="the second WebSocket request")
        (project / "AGENTS.md").write_text("RULE_B\n", encoding="utf-8")
        agent.queue_message("early one")
        agent.queue_message("early two")
        assert service.steers == []
        assert updates_in(json.loads(
            (root / "transcript.json").read_text(encoding="utf-8"))["items"]) == []
        created.set()
        thread.join(20)
        assert not thread.is_alive()
        assert result["reply"][0] == "replied" and result["reply"][1].endswith("After first")
        assert len(service.steers) == 1
        wire = service.steers[0]["input"]
        assert "early one" in wire and "early two" not in wire
        items = json.loads((root / "transcript.json").read_text(encoding="utf-8"))["items"]
        updates = updates_in(items)
        assert len(updates) == 1 and "RULE_B" in updates[0]
        assert "early one" in [item_text(item) for item in items]
        assert "early two" not in json.dumps(items, ensure_ascii=False)

        assert agent.submit("third question") == ("replied", "after second")
        dumped = json.dumps(service.creates[-1]["input"], ensure_ascii=False)
        assert "early two" in dumped and "third question" in dumped
        assert dumped.count("<context_update>") == 1
        final_items = json.loads((root / "transcript.json").read_text(encoding="utf-8"))["items"]
        final_texts = [item_text(item) for item in final_items]
        assert final_texts.index("early one") < final_texts.index("early two")
    finally:
        service.close()
        agent.cancel()


def test_failed_steer_keeps_message_and_update_for_next_full_request(tmp_path):
    """A failed steer does not advance the baseline or drop the message; the next full request delivers both."""
    service = SteerService([
        [say("first answer")],
        {"output": [say("Before")], "hold": True, "ack": "failed"},
        [say("after failure")],
    ])
    try:
        root, agent, project = start_ws_agent(tmp_path, service)
        assert agent.submit("first question") == ("replied", "first answer")
        edit = lambda: (project / "AGENTS.md").write_text("RULE_B\n", encoding="utf-8")
        reply = submit_while_steering(agent, service, "second question", "failed steer", before=edit)
        assert reply == ("replied", "Before")
        assert len(service.steers) == 1 and "RULE_B" in service.steers[0]["input"]
        items = json.loads((root / "transcript.json").read_text(encoding="utf-8"))["items"]
        assert updates_in(items) == []
        assert "failed steer" not in json.dumps(items, ensure_ascii=False)

        assert agent.submit("next full") == ("replied", "after failure")
    finally:
        service.close()
    request = service.creates[-1]
    dumped = json.dumps(request["input"], ensure_ascii=False)
    assert "failed steer" in dumped and "next full" in dumped
    assert updates_in(request["input"]) and "RULE_B" in updates_in(request["input"])[0]
    assert len(updates_in(request["input"])) == 1
    items = json.loads((root / "transcript.json").read_text(encoding="utf-8"))["items"]
    assert len(updates_in(items)) == 1
    agent.cancel()


def test_config_change_blocks_live_steer_until_full_delivery_refreshes_schema(tmp_path):
    """A route change during a response keeps the steer queued for a full request with the new schema and notice."""
    old = {"old": {"provider": "Pi", "model": "old/model", "description": "Old route"}}
    new = {"fresh": {"provider": "Pi", "model": "fresh/model", "description": "Fresh route"}}
    base = {"enabled": True, "relay_script": str(tmp_path / "relay.ps1"), "shell": "pwsh"}
    session.save_setting("subagent", {**base, "models": old, "default_model": "old"})
    service = SteerService([
        [say("first answer")],
        {"output": [say("Held answer")], "hold": True},
        [say("follow one")],
    ])
    try:
        root, agent, _project = start_ws_agent(tmp_path, service)
        assert agent.submit("first question") == ("replied", "first answer")
        old_schema = next(tool for tool in service.creates[0]["tools"] if tool.get("name") == "subagent")
        result = {}

        def run():
            result["reply"] = agent.submit("second question")

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        wait_until(lambda: len(service.creates) == 2 and service.holding.is_set(),
                   what="the held response before the route change")
        session.save_setting("subagent", {**base, "models": new, "default_model": "fresh"})
        agent.queue_message("blocked steer")
        agent.queue_message("blocked tail")
        assert service.steers == []
        service.release()
        thread.join(20)
        assert not thread.is_alive()
        assert result["reply"] == ("replied", "Held answer")
        assert service.steers == []
        assert updates_in(json.loads(
            (root / "transcript.json").read_text(encoding="utf-8"))["items"]) == []

        assert agent.submit("full next") == ("replied", "follow one")
    finally:
        service.close()

    latest = service.creates[-1]
    assert latest["tools"] != [old_schema]
    schema = next(tool for tool in latest["tools"] if tool.get("name") == "subagent")
    description = schema["parameters"]["properties"]["model"]["description"]
    assert '"fresh"' in description and "Fresh route" in description
    assert '"old"' not in description and "Old route" not in description
    dumped = json.dumps(latest["input"], ensure_ascii=False)
    assert "blocked steer" in dumped and "blocked tail" in dumped and "full next" in dumped
    updates = updates_in(latest["input"])
    assert len(updates) == 1 and "subagent.models" in updates[0]
    agent.cancel()


def test_continuation_after_config_change_keeps_old_snapshot_then_next_full_refreshes(tmp_path, relay):
    """A settings edit after the steer was sent keeps old-route dispatch in continuation, then full refreshes."""
    old = {"old": {"provider": "Pi", "model": "old/model", "description": "Old route"}}
    new = {"fresh": {"provider": "Pi", "model": "fresh/model", "description": "Fresh route"}}
    session.save_setting("subagent", subagent_fixtures.relay_config(relay.script, old, default_model="old"))
    gate = threading.Event()
    service = SteerService([
        [say("first answer")],
        {"output": [say("Before")], "hold": True, "wait_ack": gate,
         "continue": [call("subagent", 1, description="Old route", prompt="old task", model="old",
                           mode="read_only")]},
        [say("continuation answer")],
        [call("subagent", 2, description="Fresh route", prompt="fresh task", model="fresh",
               mode="read_only")],
        [say("second answer")],
    ])
    try:
        root, agent, _project = start_ws_agent(tmp_path, service)
        assert agent.submit("first question") == ("replied", "first answer")
        result = {}

        def run():
            result["reply"] = agent.submit("second question")

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        wait_until(lambda: len(service.creates) == 2 and service.holding.is_set(),
                   what="the held response before steering")
        agent.queue_message("steer in flight")
        assert service.steer_received.wait(10)
        session.save_setting("subagent", subagent_fixtures.relay_config(relay.script, new, default_model="fresh"))
        gate.set()
        thread.join(20)
        assert not thread.is_alive()
        assert result["reply"][0] == "replied" and result["reply"][1].endswith("continuation answer")
        assert len(service.steers) == 1
        wire = service.steers[0]["input"]
        assert "steer in flight" in wire and "subagent.models" not in wire
        items = json.loads((root / "transcript.json").read_text(encoding="utf-8"))["items"]
        assert updates_in(items) == []
        assert [trace["model"] for trace in subagent_fixtures.traces(relay)] == ["old/model"]
        assert len(service.creates) == 3

        full_start = len(service.creates)
        assert agent.submit("full next") == ("replied", "second answer")
        assert len(service.creates) > full_start
    finally:
        service.close()

    ordered = sorted(subagent_fixtures.traces(relay), key=lambda trace: trace["started_at"])
    assert [trace["model"] for trace in ordered] == ["old/model", "fresh/model"]
    new_requests = service.creates[full_start:]
    assert new_requests
    for request in (new_requests[0], new_requests[-1]):
        description = next(tool for tool in request["tools"]
                           if tool.get("name") == "subagent")["parameters"]["properties"]["model"]["description"]
        assert '"fresh"' in description and '"old"' not in description
        updates = updates_in(request["input"])
        assert len(updates) == 1 and "subagent.models" in updates[0]
        dumped = json.dumps(request["input"], ensure_ascii=False)
        assert "steer in flight" in dumped and "full next" in dumped
    agent.cancel()
