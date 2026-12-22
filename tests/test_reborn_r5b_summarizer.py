"""R.5b context_summarizer routes, minimum fold length, report cards, fold_users and originals."""
from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from edit_helpers import (decoded_image_bytes, expected_webp, image_data_url, journal_records, make_png,
                          read_transcript, request_notes, write_transcript)
from fake_providers import FakeChat
from fakes import FakeResponses, say
from freehand import session
from r5b_helpers import (CHAT, MODELS, RESPONSES, assistant_msg_id, checkpoint_call, checkpoint_receipt,
                         configure_fixed_summarizer, folded_anchor, item_text, last_tool_result, read_checkpoints,
                         read_meta, reply, request_items, send, start_agent, tool_call, visible_user_msg_id)
import test_subagent as subagent_fixtures
from test_server import Client
from test_subagent import relay_config

relay = subagent_fixtures.relay

MAIN_KEY = "R5B_MAIN_PLACEHOLDER_KEY"
FIXED_KEY = "R5B_FIXED_PLACEHOLDER_KEY"
PLACEHOLDERS = {"main": "placeholder-main-key-value", "fixed": "placeholder-fixed-key-value"}


def _message_content(message):
    content = message.get("content")
    if isinstance(content, str):
        return content
    assert isinstance(content, list)
    return "".join(part.get("text", "") for part in content
                   if isinstance(part, dict) and part.get("type") in ("text", "input_text", "output_text"))


def _request_text(provider, body):
    if provider == RESPONSES:
        return "".join(_message_content(item) for item in body.get("input", []))
    messages = body.get("messages", [])
    return _message_content(messages[1]) if len(messages) > 1 else ""


def _is_summary(provider, body):
    return not body.get("tools")


def _write_routes(provider, main_srv, fixed_srv, main_model=None, main_extra=None, fixed_provider=CHAT):
    main_cfg = {
        "provider": provider, "api_base": main_srv.url, "model": main_model or MODELS[provider],
        "auth": "api_key", "api_key_env": MAIN_KEY,
    }
    if main_extra:
        main_cfg["request_extra"] = main_extra
    fixed_cfg = {
        "provider": fixed_provider, "api_base": fixed_srv.url, "model": "fixed-route-model",
        "auth": "api_key", "api_key_env": FIXED_KEY,
    }
    session.write_settings({
        "connections_version": 1,
        "active_connection": "main",
        "connections": {
            "main": {"name": "Main", "config": main_cfg},
            "fixed": {"name": "Fixed", "config": fixed_cfg},
        },
    })


def _web_session(tmp_path, extra_files=None):
    client = Client(tmp_path / "project")
    cwd = client.hub.cwd
    for name, content in (extra_files or {}).items():
        path = cwd / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    session.set_trust(cwd, True)
    status, made = client.request("/api/sessions", {})
    assert status == 200, made
    sid = made["id"]
    root = session.sessions_dir() / sid
    seen = []
    client.events(sid, seen)
    return client, sid, root, seen


@pytest.fixture
def route_keys(monkeypatch):
    monkeypatch.setenv(MAIN_KEY, PLACEHOLDERS["main"])
    monkeypatch.setenv(FIXED_KEY, PLACEHOLDERS["fixed"])
    return PLACEHOLDERS


def _delegation(relay, extra_models=None):
    models = {"route": {"provider": "Pi", "model": "test/route"}}
    models.update(extra_models or {})
    return relay_config(relay.script, models, audit="off")


@pytest.mark.parametrize("variant", ["absent", "disabled", "title-only", "missing-profile",
                                     "missing-title-model"])
@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_summarizer_disabled_or_title_only_sends_nothing(tmp_path, route_keys, provider, variant):
    """A disabled or unavailable summarizer refuses summarize/fold without sending to any endpoint."""
    holder, state = {}, {}
    long_question = "Q" * 2050 + " first question"
    summary = FakeChat([])
    client = main = None

    def first(body):
        return reply(provider, "first answer")

    def ask_report(body):
        state["assistant"] = assistant_msg_id(holder["root"], "first answer")
        return checkpoint_call(provider, 1, action="compact", summarize=[state["assistant"]], keep_recent_turns=2)

    def ask_fold(body):
        receipt = checkpoint_receipt(last_tool_result(provider, body))
        assert receipt["status"] == "error"
        state["report_error"] = receipt
        uid = visible_user_msg_id(holder["root"], long_question)
        return checkpoint_call(provider, 2, action="compact", fold_users=[uid])

    def finish(body):
        receipt = checkpoint_receipt(last_tool_result(provider, body))
        assert receipt["status"] == "error"
        state["fold_error"] = receipt
        return reply(provider, "nothing sent")

    script = [first, ask_report, ask_fold, finish]
    try:
        main = FakeResponses(script) if provider == RESPONSES else FakeChat(script)
        _write_routes(provider, main, summary)
        if variant == "disabled":
            session.save_setting("context_summarizer", {"enabled": False})
        elif variant == "title-only":
            session.save_setting("title_model", {"connection_id": "fixed", "model": "TITLE-MODEL"})
            session.save_setting("session_titles", "off")
        elif variant == "missing-profile":
            session.save_setting("context_summarizer", {
                "enabled": True, "mode": "fixed", "connection_id": "gone", "model": "GONE-MODEL"})
        elif variant == "missing-title-model":
            session.save_setting("title_model", {"connection_id": "gone", "model": "GONE-TITLE"})
            session.save_setting("session_titles", "off")
            session.save_setting("context_summarizer", {"enabled": True, "mode": "title_model"})
        client, sid, root, seen = _web_session(tmp_path)
        holder["root"] = root
        send(client, sid, seen, long_question)
        before_items = read_transcript(root)
        before_entries = read_meta(root)["user_origins"]["entries"]
        send(client, sid, seen, "try summarize")
        assert state["report_error"]["status"] == "error" and state["fold_error"]["status"] == "error"
        assert len(main.requests) == 4 and summary.requests == []
        assert all(_is_summary(provider, body) is False for body in main.requests)
        assert not (root / "checkpoints.json").exists()
        items = read_transcript(root)
        assert items[:len(before_items)] == before_items
        assert any(item.get("role") == "assistant" and item_text(item) == "first answer" for item in items)
        long_items = [item for item in items if item.get("role") == "user" and long_question in item_text(item)]
        assert len(long_items) == 1
        entries = read_meta(root)["user_origins"]["entries"]
        assert entries[:len(before_entries)] == before_entries
        assert all(entry["state"] == "verbatim" for entry in entries)
    finally:
        if client is not None:
            client.close()
        if main is not None:
            main.close()
        summary.close()


@pytest.mark.parametrize("mode", ["current", "fixed", "title_model"])
@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_summarizer_routes_credentials_and_data_minimization(tmp_path, route_keys, provider, mode):
    """Only the selected destination receives the request, with its own key and only the selected original."""
    holder = {}
    long_question = "LONG_REQUEST_SENTINEL " + "u" * 2050
    assistant_text = "ASSISTANT_REPORT_SENTINEL " + "a" * 60
    png = make_png(2, 3, b"r5b-route")
    encoded = base64.b64encode(png).decode("ascii")
    summary = FakeChat([{"content": "report summary"}, {"content": "short title"}])
    client = main = None

    def first(body):
        assert body.get("tools")
        return reply(provider, assistant_text)

    def ask_compact(body):
        assert body.get("tools")
        aid = assistant_msg_id(holder["root"], assistant_text)
        uid = visible_user_msg_id(holder["root"], long_question)
        return checkpoint_call(provider, 2, action="compact", summarize=[aid], fold_users=[uid],
                               keep_recent_turns=2)

    def report_or_final(body):
        if _is_summary(provider, body):
            return reply(provider, "report summary")
        return reply(provider, "done")

    def title_or_final(body):
        if _is_summary(provider, body):
            return reply(provider, "short title")
        return reply(provider, "done")

    def final_only(body):
        return reply(provider, "done")

    script = [first, ask_compact, report_or_final, title_or_final, final_only]
    try:
        main = FakeResponses(script) if provider == RESPONSES else FakeChat(script)
        _write_routes(provider, main, summary, main_extra={"model": "REQUEST-EXTRA-MODEL"})
        if mode == "current":
            session.save_setting("context_summarizer", {"enabled": True, "mode": "current"})
        elif mode == "fixed":
            session.save_setting("context_summarizer", {
                "enabled": True, "mode": "fixed", "connection_id": "fixed", "model": "FIXED-MODEL"})
        else:
            session.save_setting("title_model", {"connection_id": "fixed", "model": "TITLE-MODEL"})
            session.save_setting("session_titles", "off")
            session.save_setting("context_summarizer", {"enabled": True, "mode": "title_model"})
        files = {"AGENTS.md": "# Project\nPROJECT_HIDDEN_ROUTE_R5B\n"}
        client, sid, root, seen = _web_session(tmp_path, files)
        holder["root"] = root
        send(client, sid, seen, long_question, images=[{"name": "pic.png", "data": encoded}])
        send(client, sid, seen, "compact it")
    finally:
        if client is not None:
            client.close()
        if main is not None:
            main.close()
        summary.close()

    main_summaries = [body for body in main.requests if _is_summary(provider, body)]
    fixed_summaries = [body for body in summary.requests if _is_summary(CHAT, body)]
    if mode == "current":
        assert len(main_summaries) == 2 and summary.requests == []
        target_provider = provider
    else:
        assert main_summaries == [] and len(fixed_summaries) == 2
        target_provider = CHAT
    summaries = main_summaries if mode == "current" else fixed_summaries
    by_report = [body for body in summaries if _request_text(target_provider, body).find(assistant_text) >= 0]
    by_user = [body for body in summaries if _request_text(target_provider, body).find(long_question) >= 0]
    assert len(by_report) == 1 and len(by_user) == 1
    report_body, user_body = by_report[0], by_user[0]
    assert "LONG_REQUEST_SENTINEL" not in json.dumps(report_body, ensure_ascii=False)
    assert "ASSISTANT_REPORT_SENTINEL" not in json.dumps(user_body, ensure_ascii=False)
    for body in summaries:
        serialized = json.dumps(body, ensure_ascii=False)
        assert "PROJECT_HIDDEN_ROUTE_R5B" not in serialized
        assert "compact it" not in serialized
        assert "data:image" not in serialized and encoded not in serialized
        assert not body.get("tools")
        if target_provider == CHAT:
            assert len(body["messages"]) == 2 and isinstance(body["messages"][1]["content"], str)
        else:
            assert not body.get("tools")
    if mode == "current" and provider == CHAT:
        assert all(body["model"] == "REQUEST-EXTRA-MODEL" for body in main.requests)
    if mode == "current" and provider == RESPONSES:
        assert all(body["model"] == MODELS[RESPONSES] for body in main.requests)
    if mode == "fixed":
        assert all(body["model"] == "FIXED-MODEL" for body in fixed_summaries)
    if mode == "title_model":
        assert all(body["model"] == "TITLE-MODEL" for body in fixed_summaries)
    main_headers = json.dumps(main.headers)
    fixed_headers = json.dumps(summary.headers)
    assert PLACEHOLDERS["main"] in main_headers and PLACEHOLDERS["fixed"] not in main_headers
    assert PLACEHOLDERS["main"] not in fixed_headers
    if mode != "current":
        assert PLACEHOLDERS["fixed"] in fixed_headers
    assert "PROJECT_HIDDEN_ROUTE_R5B" in json.dumps(main.requests[0], ensure_ascii=False)
    assert "ASSISTANT_REPORT_SENTINEL" not in json.dumps(main.requests[0], ensure_ascii=False)
    saved = read_checkpoints(root)
    assert saved["version"] == 2 and len(saved["cards"]) == 1
    assert saved["cards"][0]["summary"] == "report summary"
    uid = visible_user_msg_id(root, long_question)
    assert any(folded_anchor(item_text(item), uid, "short title") for item in read_transcript(root))


@pytest.mark.parametrize("failure", ["empty", "too-long", "error", "refusal"])
@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_summarizer_failure_keeps_history_without_fallback(tmp_path, route_keys, provider, failure):
    """An empty, oversized, refused or failed summary rejects the compact and never retries another endpoint."""
    holder, state = {}, {}
    partial_refusal = "partial refusal text"
    summary_response = {
        "empty": {"content": ""},
        "too-long": {"content": "Z" * 1501},
        "error": ("error", 400, {"error": {"message": "fixture rejection"}}),
    }
    responses_refusal = failure == "refusal" and provider == RESPONSES
    fixed_provider = RESPONSES if responses_refusal else CHAT
    if responses_refusal:
        refusal = {"type": "message", "id": "msg1", "role": "assistant", "status": "completed",
                   "content": [{"type": "refusal", "refusal": "no"}]}
        summary = FakeResponses([[refusal], [say("good summary")]])
    elif failure == "refusal":
        summary = FakeChat([{"content": partial_refusal, "finish_reason": "content_filter"},
                            {"content": "good summary"}])
    else:
        summary = FakeChat([summary_response[failure], {"content": "good summary"}])
    client = main = None

    def first(body):
        return reply(provider, "first answer")

    def ask_compact(body):
        aid = assistant_msg_id(holder["root"], "first answer")
        state["aid"] = aid
        return checkpoint_call(provider, 1, action="compact", summarize=[aid], keep_recent_turns=2)

    def after_failure(body):
        receipt = checkpoint_receipt(last_tool_result(provider, body))
        assert receipt["status"] == "error"
        state["failed"] = receipt
        return reply(provider, "failed")

    def ask_again(body):
        return checkpoint_call(provider, 2, action="compact", summarize=[state["aid"]], keep_recent_turns=2)

    def after_success(body):
        receipt = checkpoint_receipt(last_tool_result(provider, body))
        assert receipt["status"] == "ok" and receipt["cards"][0]["summary"] == "good summary"
        state["success"] = receipt
        return reply(provider, "recovered")

    script = [first, ask_compact, after_failure, ask_again, after_success]
    try:
        main = FakeResponses(script) if provider == RESPONSES else FakeChat(script)
        _write_routes(provider, main, summary, fixed_provider=fixed_provider)
        session.save_setting("context_summarizer", {
            "enabled": True, "mode": "fixed", "connection_id": "fixed", "model": "FIXED-MODEL"})
        client, sid, root, seen = _web_session(tmp_path)
        holder["root"] = root
        send(client, sid, seen, "first question")
        before_items = read_transcript(root)
        before_entries = read_meta(root)["user_origins"]["entries"]
        send(client, sid, seen, "try compact")
        assert state["failed"]["status"] == "error"
        assert len(summary.requests) == 1
        assert all(_is_summary(provider, body) is False for body in main.requests)
        items = read_transcript(root)
        assert items[:len(before_items)] == before_items
        assert any(item.get("role") == "assistant" and item_text(item) == "first answer" for item in items)
        assert partial_refusal not in json.dumps(items, ensure_ascii=False)
        assert not (root / "checkpoints.json").exists()
        entries = read_meta(root)["user_origins"]["entries"]
        assert entries[:len(before_entries)] == before_entries
        send(client, sid, seen, "compact again")
        assert state["success"]["status"] == "ok"
        assert len(summary.requests) == 2
        cards = read_checkpoints(root)["cards"]
        assert len(cards) == 1 and cards[0]["summary"] == "good summary"
    finally:
        if client is not None:
            client.close()
        if main is not None:
            main.close()
        summary.close()


@pytest.mark.parametrize("size", [1999, 2000])
@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_min_fold_user_chars_uses_visible_text_with_literal_tags(tmp_path, route_keys, provider, size):
    """Hidden context and skill expansion do not count; literal tags count, so 1999 refuses and 2000 folds."""
    holder, state = {}, {}
    title = "short linked title"
    summary = FakeChat([{"content": title}])
    client = main = None
    literal = "<context></context> /invoked_skill "
    typed = "/deploy " + literal + "x" * (size - len("/deploy ") - len(literal))
    assert len(typed) == size and all(ord(char) < 128 for char in typed)

    def first(body):
        return reply(provider, "first answer")

    def ask_fold(body):
        uid = visible_user_msg_id(holder["root"], typed)
        state["uid"] = uid
        return checkpoint_call(provider, 2, action="compact", fold_users=[uid], keep_recent_turns=2)

    def finish(body):
        receipt = checkpoint_receipt(last_tool_result(provider, body))
        state["receipt"] = receipt
        return reply(provider, "folded" if receipt["status"] == "ok" else "refused")

    script = [first, ask_fold, finish]
    try:
        main = FakeResponses(script) if provider == RESPONSES else FakeChat(script)
        _write_routes(provider, main, summary)
        session.save_setting("context_summarizer", {
            "enabled": True, "mode": "fixed", "connection_id": "fixed", "model": "FIXED-MODEL"})
        skill = ("---\nname: deploy\ndescription: ship it\n---\n" + "SKILL_ENTRY_SENTINEL " + "s" * 400 + "\n")
        client, sid, root, seen = _web_session(
            tmp_path, {"AGENTS.md": "# Project\nPROJECT_SENTINEL_R5B\n",
                       ".agents/skills/deploy/SKILL.md": skill})
        holder["root"] = root
        send(client, sid, seen, typed)
        send(client, sid, seen, "fold it")
    finally:
        if client is not None:
            client.close()
        if main is not None:
            main.close()
        summary.close()

    items = read_transcript(root)
    users = [item for item in items if item.get("role") == "user"]
    if size == 1999:
        assert state["receipt"]["status"] == "error"
        assert summary.requests == []
        assert sum(typed in item_text(item) for item in users) == 1
    else:
        assert state["receipt"]["status"] == "ok" and state["receipt"]["folded_users"] == 1
        assert len(summary.requests) == 1
        body = summary.requests[0]
        assert not body.get("tools")
        assert _message_content(body["messages"][1]) == typed
        serialized = json.dumps(body, ensure_ascii=False)
        assert "PROJECT_SENTINEL_R5B" not in serialized and "SKILL_ENTRY_SENTINEL" not in serialized
        folded = [item for item in users if folded_anchor(item_text(item), state["uid"], title)]
        assert len(folded) == 1
        text = item_text(folded[0])
        assert title in text and "PROJECT_SENTINEL_R5B" in text and "SKILL_ENTRY_SENTINEL" in text
        assert "x" * 100 not in text


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_cards_evict_selected_reports_and_drop_keeps_originals(tmp_path, route_keys, provider, relay):
    """summarize creates cards for assistant, job and panel; drop removes one card without losing originals."""
    holder, state = {}, {}
    assistant_text = "ASSISTANT_REPORT_TEXT " + "A" * 60
    pic = make_png(2, 3, b"r5b-pic")
    summary = FakeChat([{"content": "card assistant"}, {"content": "card job"}, {"content": "card panel"}])
    main = None

    def call_single(body):
        return tool_call(provider, "subagent", 1, description="Single", prompt="Inspect", model="route")

    def call_panel(body):
        result = json.loads(last_tool_result(provider, body))
        assert result["status"] == "ok" and result["job_id"] and result["artifact"]
        state["single"] = result
        return tool_call(provider, "subagent", 2, description="Panel", prompt="Check", models=["route", "route"])

    def call_view(body):
        result = json.loads(last_tool_result(provider, body))
        assert result["status"] == "ok" and result["count"] == 2
        state["panel"] = result
        state["batch_id"] = result["results"][0]["batch_id"]
        return tool_call(provider, "view_image", 3, path="pic.png")

    def first_reply(body):
        return reply(provider, assistant_text)

    def ask_cards(body):
        state["assistant"] = assistant_msg_id(holder["root"], assistant_text)
        return checkpoint_call(provider, 4, action="compact",
                               summarize=[state["assistant"], state["single"]["job_id"], state["batch_id"]],
                               keep_recent_turns=2)

    def after_cards(body):
        receipt = checkpoint_receipt(last_tool_result(provider, body))
        assert receipt["status"] == "ok"
        cards = receipt["cards"]
        assert [card["summary"] for card in cards] == ["card assistant", "card job", "card panel"]
        assert all(card["id"] and card["msg_ids"] for card in cards)
        state["cards"] = cards
        active = read_transcript(holder["root"])
        state["active_after_cards"] = active
        serialized = json.dumps(active, ensure_ascii=False)
        assert assistant_text not in serialized
        assert "offline answer" not in serialized
        assert "view_image" in serialized and "pic.png" in serialized
        return tool_call(provider, "session_history", 5, batch_id=state["batch_id"])

    def read_panel(body):
        payload = json.loads(last_tool_result(provider, body))
        rows = payload["messages"]
        results = state["panel"]["results"]
        terminals = {record["job_id"]: record["msg_id"]
                     for record in journal_records(holder["root"], "subagent_job")
                     if record.get("state") == "terminal"
                     and record.get("batch_id") == state["batch_id"]}
        assert payload["status"] == "ok" and rows
        assert [row["job_id"] for row in rows] == [result["job_id"] for result in results]
        assert [row["msg_id"] for row in rows] == [terminals[result["job_id"]] for result in results]
        assert [row["index"] for row in rows] == [result["index"] for result in results]
        assert [row["route"] for row in rows] == [result["route"] for result in results]
        assert all(row["kind"] == "subagent_job" and row["batch_id"] == state["batch_id"] for row in rows)
        assert len({row["msg_id"] for row in rows}) == len(results)
        state["panel_history"] = payload
        return tool_call(provider, "session_history", 6, msg_id=state["cards"][1]["msg_ids"][0])

    def finish_turn2(body):
        payload = json.loads(last_tool_result(provider, body))
        assert payload["status"] == "ok"
        assert any("offline answer" in row.get("text", "") for row in payload["messages"])
        state["history_payload"] = payload
        return reply(provider, "cards made")

    def ask_drop(body):
        state["drop"] = state["cards"][1]
        return checkpoint_call(provider, 6, action="compact", drop_cards=[state["drop"]["id"]], keep_recent_turns=3)

    def after_drop(body):
        receipt = checkpoint_receipt(last_tool_result(provider, body))
        assert receipt["status"] == "ok" and receipt["dropped_cards"] == 1
        state["drop_receipt"] = receipt
        remaining = [card["id"] for card in receipt.get("cards", [])]
        assert state["drop"]["id"] not in remaining
        assert set(remaining) == {state["cards"][0]["id"], state["cards"][2]["id"]}
        return tool_call(provider, "session_history", 7, msg_id=state["drop"]["msg_ids"][0])

    def finish_turn3(body):
        payload = json.loads(last_tool_result(provider, body))
        assert payload["status"] == "ok"
        assert any("offline answer" in row.get("text", "") for row in payload["messages"])
        return reply(provider, "dropped card")

    script = [call_single, call_panel, call_view, first_reply, ask_cards, after_cards, read_panel, finish_turn2,
              ask_drop, after_drop, finish_turn3]
    try:
        configure_fixed_summarizer(summary)
        main = FakeResponses(script) if provider == RESPONSES else FakeChat(script)
        root, agent = start_agent(tmp_path, provider, main, subagent=_delegation(relay))
        holder["root"] = root
        (root.parent / "work" / "pic.png").write_bytes(pic)
        assert agent.submit("review request") == ("replied", assistant_text)
        assert len(list(relay.traces.glob("trace-*.json"))) == 3
        assert agent.submit("second request") == ("replied", "cards made")
        assert agent.submit("drop the job card") == ("replied", "dropped card")
    finally:
        if main is not None:
            main.close()
        summary.close()

    assert len(summary.requests) == 3
    contents = [_message_content(body["messages"][1]) for body in summary.requests]
    assert assistant_text in contents[0] and "second request" not in contents[0]
    assert "offline answer" in contents[1] and state["single"]["job_id"] not in contents[1]
    assert contents[2].count("offline answer") == 2
    for body in summary.requests:
        assert not body.get("tools")
        assert len(body["messages"]) == 2
        assert "review request" not in json.dumps(body, ensure_ascii=False)
    checkpoints = read_checkpoints(root)
    assert checkpoints["version"] == 2
    assert [card["id"] for card in checkpoints["cards"]] == [state["cards"][0]["id"], state["cards"][2]["id"]]
    receipts = [record for record in journal_records(root, "tool_result") + journal_records(root, "tool_error")
                if record.get("tool") == "checkpoint"]
    serialized_receipts = json.dumps(receipts, ensure_ascii=False)
    for label in ("card assistant", "card job", "card panel"):
        assert label not in serialized_receipts
    assert state["cards"][0]["id"] in serialized_receipts
    full = Path(state["single"]["artifact"]).read_text(encoding="utf-8")
    assert full == "offline answer"
    assert any(record.get("kind") == "assistant" and record.get("text") == assistant_text
               for record in journal_records(root))
    assert any(record.get("kind") == "subagent_job" and record.get("state") == "terminal"
               for record in journal_records(root))


def test_cards_reject_tampered_panel_and_recover_after_repair(tmp_path, route_keys, relay):
    """A changed panel member rejects the whole compact before any service call; restoring it allows the card."""
    holder, state = {}, {}
    summary = FakeChat([{"content": "panel card"}])
    main = None

    def call_panel(body):
        return tool_call(RESPONSES, "subagent", 1, description="Panel", prompt="Check", models=["route", "route"])

    def first_reply(body):
        result = json.loads(last_tool_result(RESPONSES, body))
        assert result["status"] == "ok" and result["count"] == 2
        state["panel"] = result
        state["batch_id"] = result["results"][0]["batch_id"]
        return reply(RESPONSES, "first answer")

    def ask_broken(body):
        return checkpoint_call(RESPONSES, 2, action="compact", summarize=[state["batch_id"]], keep_recent_turns=2)

    def after_broken(body):
        receipt = checkpoint_receipt(last_tool_result(RESPONSES, body))
        assert receipt["status"] == "error"
        state["broken"] = receipt
        return reply(RESPONSES, "rejected")

    def ask_repaired(body):
        return checkpoint_call(RESPONSES, 3, action="compact", summarize=[state["batch_id"]], keep_recent_turns=2)

    def after_repaired(body):
        receipt = checkpoint_receipt(last_tool_result(RESPONSES, body))
        assert receipt["status"] == "ok" and receipt["cards"][0]["summary"] == "panel card"
        state["repaired"] = receipt
        return reply(RESPONSES, "fixed")

    script = [call_panel, first_reply, ask_broken, after_broken, ask_repaired, after_repaired]
    try:
        configure_fixed_summarizer(summary)
        main = FakeResponses(script)
        root, agent = start_agent(tmp_path, RESPONSES, main, subagent=_delegation(relay))
        holder["root"] = root
        assert agent.submit("review request") == ("replied", "first answer")
        member = state["panel"]["results"][1]
        artifact = Path(member["artifact"])
        original = artifact.read_bytes()
        artifact.write_text("tampered answer", encoding="utf-8")
        before_items = read_transcript(root)
        assert agent.submit("summarize broken") == ("replied", "rejected")
        assert state["broken"]["status"] == "error"
        assert summary.requests == []
        assert read_transcript(root)[:len(before_items)] == before_items
        assert not (root / "checkpoints.json").exists()
        artifact.write_bytes(original)
        assert agent.submit("summarize repaired") == ("replied", "fixed")
        assert state["repaired"]["status"] == "ok"
        assert len(summary.requests) == 1
    finally:
        if main is not None:
            main.close()
        summary.close()


def test_cards_reject_incomplete_failed_panel(tmp_path, route_keys, relay, monkeypatch):
    """A panel with a failed member cannot become a card and sends no report to the service."""
    holder, state = {}, {}
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "partial-fanout")
    summary = FakeChat([])
    main = None

    def call_panel(body):
        return tool_call(RESPONSES, "subagent", 1, description="Panel", prompt="Check", models=["route", "bad"])

    def first_reply(body):
        result = json.loads(last_tool_result(RESPONSES, body))
        assert result["status"] == "partial"
        state["panel"] = result
        state["batch_id"] = next(row["batch_id"] for row in result["results"] if row.get("batch_id"))
        return reply(RESPONSES, "first answer")

    def ask_summary(body):
        return checkpoint_call(RESPONSES, 2, action="compact", summarize=[state["batch_id"]], keep_recent_turns=2)

    def after_summary(body):
        receipt = checkpoint_receipt(last_tool_result(RESPONSES, body))
        state["receipt"] = receipt
        assert receipt["status"] == "error"
        return reply(RESPONSES, "incomplete")

    script = [call_panel, first_reply, ask_summary, after_summary]
    try:
        configure_fixed_summarizer(summary)
        main = FakeResponses(script)
        delegation = _delegation(relay, {"bad": {"provider": "Pi", "model": "test/error"}})
        root, agent = start_agent(tmp_path, RESPONSES, main, subagent=delegation)
        holder["root"] = root
        assert agent.submit("review request") == ("replied", "first answer")
        assert agent.submit("summarize") == ("replied", "incomplete")
        assert state["receipt"]["status"] == "error"
        assert summary.requests == []
        assert not (root / "checkpoints.json").exists()
        assert any("first answer" == item_text(item) for item in read_transcript(root)
                   if item.get("role") == "assistant")
    finally:
        if main is not None:
            main.close()
        summary.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_fold_users_links_title_replay_independent_images_and_tamper(tmp_path, route_keys, provider):
    """Fold replaces only the selected request, drops its replays, keeps other images and detects later tampering."""
    holder, state = {}, {}
    other_provider = CHAT if provider == RESPONSES else RESPONSES
    u1_text = "<context> LITERAL_REQUEST " + "y" * 2050 + " </context>"
    u2_text = "second question"
    title = "folded title"
    png1, png2, pic = make_png(4, 5, b"fold1"), make_png(2, 3, b"fold2"), make_png(3, 2, b"view")
    part1 = {"type": "input_image", "image_url": image_data_url(png1)}
    part2 = {"type": "input_image", "image_url": image_data_url(png2)}
    summary = FakeChat([{"content": title}])
    main = other = None

    def turn1_history(body):
        uid = visible_user_msg_id(holder["root"], u1_text)
        state["uid"] = uid
        return tool_call(provider, "session_history", 1, msg_id=uid)

    def turn1_reply(body):
        payload = json.loads(last_tool_result(provider, body))
        assert payload["status"] == "ok" and payload["messages"][0]["text"] == u1_text
        assert payload["messages"][0].get("images") == 1
        return reply(provider, "first answer")

    def view_step(body):
        return tool_call(provider, "view_image", 2, path="pic.png")

    def fold_step(body):
        return checkpoint_call(provider, 3, action="compact", fold_users=[state["uid"]], keep_recent_turns=2)

    def turn2_reply(body):
        receipt = checkpoint_receipt(last_tool_result(provider, body))
        assert receipt["status"] == "ok" and receipt["folded_users"] == 1
        state["fold_receipt"] = receipt
        state["post_fold_body"] = body
        state["after_fold_items"] = read_transcript(holder["root"])
        return reply(provider, "second answer")

    script = [turn1_history, turn1_reply, view_step, fold_step, turn2_reply]
    try:
        configure_fixed_summarizer(summary)
        main = FakeResponses(script) if provider == RESPONSES else FakeChat(script)
        root, agent = start_agent(tmp_path, provider, main)
        holder["root"] = root
        (root.parent / "work" / "pic.png").write_bytes(pic)
        assert agent.submit(u1_text, [part1]) == ("replied", "first answer")
        before = {entry["msg_id"]: entry for entry in read_meta(root)["user_origins"]["entries"]}
        assert agent.submit(u2_text, [part2]) == ("replied", "second answer")
    finally:
        if main is not None:
            main.close()

    assert len(summary.requests) == 1
    after_fold = state["after_fold_items"]
    folded = [item for item in after_fold if item.get("role") == "user"
              and folded_anchor(item_text(item), state["uid"], title)]
    assert len(folded) == 1
    folded_text = item_text(folded[0])
    assert title in folded_text and u1_text not in folded_text
    assert "[image msg_id=" in folded_text and "data:image" not in json.dumps(folded[0], ensure_ascii=False)
    assert not any(item.get("role") == "user"
                   and item_text(item).startswith(f"[harness] session_history {state['uid']} ")
                   for item in after_fold)
    independent = next(item for item in after_fold if item.get("role") == "user" and item_text(item) == u2_text)
    assert [part for part in independent["content"] if isinstance(part, dict) and part.get("type") in
            ("image", "input_image", "image_url")]
    assert decoded_image_bytes(independent["content"]) == [expected_webp(png2)]
    pending = [item for item in after_fold if item.get("role") == "user"
               and item_text(item).startswith("[harness] view_image ")]
    assert len(pending) == 1
    assert decoded_image_bytes(pending[0]["content"]) == [expected_webp(pic)]
    entries = {entry["msg_id"]: entry for entry in read_meta(root)["user_origins"]["entries"]}
    entry = entries[state["uid"]]
    assert entry["state"] == "folded_ref"
    assert entry["original_digest"] == before[state["uid"]]["original_digest"]
    assert entry["images"] == before[state["uid"]]["images"] and entry["images"]
    assert entry["active_digest"] != entry["original_digest"]
    assert entries[visible_user_msg_id(root, u2_text)]["state"] == "verbatim"
    notes = request_notes(state["post_fold_body"], provider)
    assert not any("WARNING" in note or "missing or changed" in note for note in notes)

    def read_after_switch(body):
        notes = request_notes(body, other_provider)
        assert not any("WARNING" in note or "missing or changed" in note for note in notes)
        wire = json.dumps(request_items(other_provider, body), ensure_ascii=False)
        assert u1_text not in wire and folded_anchor(wire, state["uid"], title)
        return tool_call(other_provider, "session_history", 2, msg_id=state["uid"])

    def history_after_switch(body):
        payload = json.loads(last_tool_result(other_provider, body))
        assert payload["status"] == "ok"
        assert payload["messages"][0]["text"] == u1_text
        assert payload["messages"][0].get("images") == 1
        state["switch_history"] = payload
        return reply(other_provider, "read original")

    def after_tamper(body):
        state["tamper_notes"] = request_notes(body, other_provider)
        return reply(other_provider, "done")

    try:
        other = FakeResponses([read_after_switch, history_after_switch, after_tamper]) \
            if other_provider == RESPONSES else FakeChat([read_after_switch, history_after_switch, after_tamper])
        agent.switch_api(MODELS[other_provider], other_provider, api_base=other.url, auth="none",
                         api_key_env=None)
        assert agent.submit("read after switch") == ("replied", "read original")
        switched = read_transcript(root)
        replay = [item for item in switched if item.get("role") == "user"
                  and item_text(item).startswith(f"[harness] session_history {state['uid']} ")]
        assert len(replay) == 1
        assert decoded_image_bytes(replay[0]["content"]) == [expected_webp(png1)]
        items = read_transcript(root)
        for item in items:
            if item.get("role") == "user" and title in item_text(item):
                content = item["content"]
                if isinstance(content, str):
                    item["content"] = content.replace(title, "FORGED TITLE")
                else:
                    item["content"] = [
                        {**part, "text": part["text"].replace(title, "FORGED TITLE")}
                        if isinstance(part, dict) and isinstance(part.get("text"), str) else part
                        for part in content]
        write_transcript(root, items)
        assert agent.submit("after tamper") == ("replied", "done")
    finally:
        if other is not None:
            other.close()
        summary.close()

    assert any("WARNING" in note for note in state["tamper_notes"])
    edits = journal_records(root, "transcript_edit")
    assert edits and edits[-1]["original_users_missing"] >= 1
    entries = {entry["msg_id"]: entry for entry in read_meta(root)["user_origins"]["entries"]}
    assert entries[state["uid"]]["original_digest"] == before[state["uid"]]["original_digest"]


def test_fold_users_api_rejection_restores_previous_representation(tmp_path, route_keys):
    """A main-model rejection restores the verbatim long request, its inline image and absent cards."""
    state = {}
    u1_text = "LONG_REQUEST " + "w" * 2050
    png = make_png(3, 2, b"rollback")
    part = {"type": "input_image", "image_url": image_data_url(png)}
    summary = FakeChat([{"content": "assistant card"}, {"content": "folded title"}])
    main = None
    try:
        configure_fixed_summarizer(summary)

        def first_reply(body):
            return reply(RESPONSES, "first answer")

        def ask_compact(body):
            aid = assistant_msg_id(root_holder["root"], "first answer")
            uid = visible_user_msg_id(root_holder["root"], u1_text)
            return checkpoint_call(RESPONSES, 2, action="compact", summarize=[aid], fold_users=[uid],
                                   keep_recent_turns=2)

        def reject(body):
            receipt = checkpoint_receipt(last_tool_result(RESPONSES, body))
            assert receipt["status"] == "ok" and receipt["folded_users"] == 1 and len(receipt["cards"]) == 1
            state["compact"] = receipt
            return ("error", 400, {"error": {"message": "invalid request"}})

        def recover(body):
            items = read_transcript(root_holder["root"])
            assert items[:len(state["pre_items"])] == state["pre_items"]
            assert any(u1_text in item_text(item) for item in items if item.get("role") == "user")
            return reply(RESPONSES, "recovered")

        root_holder = {}
        main = FakeResponses([first_reply, ask_compact, reject, recover])
        root, agent = start_agent(tmp_path, RESPONSES, main)
        root_holder["root"] = root
        assert agent.submit(u1_text, [part]) == ("replied", "first answer")
        state["pre_items"] = read_transcript(root)
        state["before_entries"] = read_meta(root)["user_origins"]["entries"]
        assert agent.submit("second question") == ("replied", "recovered")
    finally:
        if main is not None:
            main.close()
        summary.close()
    assert state["compact"]["status"] == "ok" and len(summary.requests) == 2
    items = read_transcript(root)
    user = next(item for item in items if item.get("role") == "user" and u1_text in item_text(item))
    assert decoded_image_bytes(user["content"]) == [expected_webp(png)]
    entry = next(entry for entry in read_meta(root)["user_origins"]["entries"]
                 if entry["msg_id"] == visible_user_msg_id(root, u1_text))
    before_entry = next(entry for entry in state["before_entries"]
                        if entry["msg_id"] == visible_user_msg_id(root, u1_text))
    assert entry["state"] == "verbatim"
    assert entry["original_digest"] == before_entry["original_digest"]
    assert entry["active_digest"] == entry["original_digest"]
    assert entry["images"] == before_entry["images"]
    assert not (root / "checkpoints.json").exists()


@pytest.mark.parametrize("failure", ["too-long", "empty"])
@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_fold_users_rejects_unusable_title(tmp_path, route_keys, provider, failure):
    """An empty or over-240-character fold title rejects the compact and leaves the user verbatim."""
    holder, state = {}, {}
    long_text = "FOLD_REQUEST " + "f" * 2050
    value = "t" * 241 if failure == "too-long" else "   "
    summary = FakeChat([{"content": value}])
    main = None

    def first(body):
        return reply(provider, "first answer")

    def ask_fold(body):
        uid = visible_user_msg_id(holder["root"], long_text)
        state["uid"] = uid
        return checkpoint_call(provider, 2, action="compact", fold_users=[uid], keep_recent_turns=2)

    def finish(body):
        receipt = checkpoint_receipt(last_tool_result(provider, body))
        state["receipt"] = receipt
        assert receipt["status"] == "error"
        return reply(provider, "refused")

    script = [first, ask_fold, finish]
    try:
        configure_fixed_summarizer(summary)
        main = FakeResponses(script) if provider == RESPONSES else FakeChat(script)
        root, agent = start_agent(tmp_path, provider, main)
        holder["root"] = root
        assert agent.submit(long_text) == ("replied", "first answer")
        assert agent.submit("fold it") == ("replied", "refused")
    finally:
        if main is not None:
            main.close()
        summary.close()
    assert state["receipt"]["status"] == "error"
    assert len(summary.requests) == 1
    items = read_transcript(root)
    users = [item for item in items if item.get("role") == "user"]
    assert sum(item_text(item) == long_text for item in users) == 1
    entry = next(entry for entry in read_meta(root)["user_origins"]["entries"]
                 if entry["msg_id"] == state["uid"])
    assert entry["state"] == "verbatim"
    assert not (root / "checkpoints.json").exists()
