"""Shared real-entry-point scaffolding for R.5b memory, summarizer, fold and cut tests."""
from __future__ import annotations

import json
from contextlib import contextmanager
from types import SimpleNamespace

from edit_helpers import journal_records, read_transcript
from fake_providers import FakeChat
from fakes import FakeResponses, call, make_session, say
from freehand import session
from freehand.runtime import providers
from freehand.runtime.agent import Agent
from test_server import Client
from waiting import wait_until

RESPONSES, CHAT = providers.RESPONSES, providers.CHAT
PREFIX = "[harness] checkpoint "
MODELS = {RESPONSES: "fake-model", CHAT: "fake-chat-model"}
SUMMARY_ID = "r5b-summary"
SUMMARY_MODEL = "summary-model"


def item_text(item):
    if not isinstance(item, dict):
        return ""
    content = item.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(part.get("text", "") for part in content
                       if isinstance(part, dict) and part.get("type") in ("text", "input_text", "output_text"))
    return ""


def reply(provider, text):
    return [say(text)] if provider == RESPONSES else {"content": text}


def tool_call(provider, name, number=1, **args):
    if provider == RESPONSES:
        return [call(name, number, **args)]
    return {"tool_calls": [(name, args)]}


def checkpoint_call(provider, number, **args):
    return tool_call(provider, "checkpoint", number, **args)


def request_items(provider, body):
    if provider == RESPONSES:
        return body.get("input", [])
    messages = body.get("messages", [])
    return messages[1:] if messages and messages[0].get("role") == "system" else messages


def last_tool_result(provider, body):
    items = request_items(provider, body)
    if provider == RESPONSES:
        for item in reversed(items):
            if item.get("type") == "function_call_output":
                return item.get("output")
    else:
        for item in reversed(items):
            if item.get("role") == "tool":
                return item.get("content")
    raise AssertionError("no tool result in the request")


def checkpoint_receipt(value):
    assert isinstance(value, str) and value.startswith(PREFIX), value
    payload = json.loads(value[len(PREFIX):])
    assert isinstance(payload, dict)
    return payload


def user_msg_id(root, text):
    matches = [record["msg_id"] for record in journal_records(root, "user") if record.get("text") == text]
    assert len(matches) == 1, matches
    return matches[0]


def assistant_msg_id(root, text):
    matches = [record["msg_id"] for record in journal_records(root, "assistant") if record.get("text") == text]
    assert len(matches) == 1, matches
    return matches[0]


def visible_user_msg_id(root, text):
    matches = [record["msg_id"] for record in journal_records(root, "user")
               if record.get("display") == text or record.get("text") == text]
    assert len(matches) == 1, matches
    return matches[0]


def folded_anchor(text, uid, title=None):
    """Match the active folded representation by its stable original ID and read-only pointer."""
    return (isinstance(text, str) and str(uid) in text and "session_history" in text
            and (title is None or title in text))


def read_meta(root):
    return json.loads((root / ".state" / "meta.json").read_text(encoding="utf-8"))


def write_meta(root, data):
    (root / ".state" / "meta.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def read_checkpoints(root):
    return json.loads((root / "checkpoints.json").read_text(encoding="utf-8"))


def add_connection(cid, name, config):
    with session.edit_settings() as settings:
        settings["connections"][cid] = {"name": name, "config": dict(config)}


def configure_fixed_summarizer(srv, *, cid=SUMMARY_ID, model=SUMMARY_MODEL, min_chars=None):
    """Point explicit summarizer requests at one saved local connection with synthetic, keyless auth."""
    add_connection(cid, "R5B summary", {
        "provider": CHAT, "api_base": srv.url, "model": "summary-route-model",
        "auth": "none", "api_key_env": None,
    })
    options = {"enabled": True, "mode": "fixed", "connection_id": cid, "model": model}
    if min_chars is not None:
        options["min_fold_user_chars"] = min_chars
    session.save_setting("context_summarizer", options)


def configure_web(provider, srv, *, model=None, **extra):
    session.save_setting("provider", provider)
    session.save_setting("model", model or MODELS[provider])
    session.save_setting("api_base", srv.url)
    session.save_setting("auth", "none")
    session.save_setting("api_key_env", None)
    for key, value in extra.items():
        session.save_setting(key, value)


def start_web(tmp_path, provider, srv, **extra):
    configure_web(provider, srv, **extra)
    client = Client(tmp_path / "project")
    try:
        session.set_trust(client.hub.cwd, True)
        status, made = client.request("/api/sessions", {})
        assert status == 200, made
        sid = made["id"]
        root = session.sessions_dir() / sid
        seen = []
        client.events(sid, seen)
        return client, sid, root, seen
    except BaseException:
        client.close()
        raise


def send(client, sid, seen, text, **extra):
    before = sum(event.get("type") == "idle" for event in seen)
    status, body = client.request(f"/api/sessions/{sid}/message", {"text": text, **extra})
    assert status == 200, body
    wait_until(lambda: sum(event.get("type") == "idle" for event in seen) == before + 1,
               what=f"the turn for {text[:40]!r}")
    return body


def start_agent(tmp_path, provider, srv, **config):
    opts = {
        "provider": provider, "model": MODELS[provider], "auth": "none", "api_key_env": None,
        "status_line": False, "checkpoint_tool": {"enabled": True}, "session_history": {"enabled": True},
    }
    opts.update(config)
    root = make_session(tmp_path, srv.url, **opts)
    agent = Agent(root)
    agent.log_to_stderr = False
    agent.start()
    return root, agent


def _card_script(provider, state):
    def add_design(body):
        return tool_call(provider, "checkpoint", 1, action="add", title="Design", content="alpha")

    def first_answer(body):
        return reply(provider, "first answer")

    def add_work(body):
        receipt = checkpoint_receipt(last_tool_result(provider, body))
        assert receipt["status"] == "ok" and receipt["action"] == "add"
        state["design"] = receipt["id"]
        return tool_call(provider, "checkpoint", 2, action="add", title="Work", content="beta")

    def second_answer(body):
        receipt = checkpoint_receipt(last_tool_result(provider, body))
        assert receipt["status"] == "ok" and receipt["action"] == "add"
        state["work"] = receipt["id"]
        return reply(provider, "second answer")

    def drop_user(body):
        return tool_call(provider, "checkpoint", 3, action="compact",
                         drop_cards=[user_msg_id(state["h"], "second question")])

    def summarize_second(body):
        receipt = checkpoint_receipt(last_tool_result(provider, body))
        assert receipt["status"] == "error"
        items = read_transcript(state["h"])
        assert any(item_text(item) == "second question" for item in items)
        state["second_answer"] = assistant_msg_id(state["h"], "second answer")
        return tool_call(provider, "checkpoint", 4, action="compact", summarize=[state["second_answer"]],
                         keep_recent_turns=2)

    def third_answer(body):
        receipt = checkpoint_receipt(last_tool_result(provider, body))
        assert receipt["status"] == "ok"
        card, = receipt["cards"]
        state["card"] = card["id"]
        state["card_msg_ids"] = card["msg_ids"]
        return reply(provider, "third answer")

    return [add_design, first_answer, add_work, second_answer, drop_user, summarize_second, third_answer]


@contextmanager
def card_session(tmp_path, provider):
    """Three real Web turns that add two blocks, refuse a user drop and create one report card."""
    summary = FakeChat([{"content": "summary of second answer"}])
    main = FakeResponses([]) if provider == RESPONSES else FakeChat([])
    client = None
    try:
        configure_fixed_summarizer(summary)
        configure_web(provider, main)
        client = Client(tmp_path / "project")
        session.set_trust(client.hub.cwd, True)
        status, made = client.request("/api/sessions", {})
        assert status == 200, made
        sid = made["id"]
        root = session.sessions_dir() / sid
        seen = []
        client.events(sid, seen)
        state = {"h": root}
        main.script.extend(_card_script(provider, state))
        send(client, sid, seen, "first question")
        send(client, sid, seen, "second question")
        send(client, sid, seen, "third question")
        yield SimpleNamespace(client=client, sid=sid, root=root, seen=seen, main=main, summary=summary, state=state)
    finally:
        if client is not None:
            client.close()
        main.close()
        summary.close()
