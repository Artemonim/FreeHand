"""R.5b memory blocks, checkpoint store integrity, legacy cleanup, cards and recovery probes."""
from __future__ import annotations

import json
import os

import pytest

from edit_helpers import decoded_image_bytes, expected_webp, journal_records, make_png, read_transcript
from fake_providers import FakeChat
from fakes import FakeResponses, say
from freehand import session
from freehand.runtime import compaction
from freehand.runtime.agent import Agent
from r5b_helpers import (CHAT, RESPONSES, card_session, checkpoint_call, checkpoint_receipt,
                         configure_fixed_summarizer, configure_web, folded_anchor, item_text, last_tool_result,
                         read_checkpoints, read_meta, reply, request_items, send, start_agent, start_web, tool_call,
                         user_msg_id, write_meta)
from test_dsml import block
from test_server import Client


def _track(provider, body, state):
    """Keep the exact provider-visible prefix stable across ordinary tool steps."""
    wire = request_items(provider, body)
    if "wire" in state:
        previous = state["wire"]
        assert wire[:len(previous)] == previous
    state["wire"] = wire


def _find_user_id(root, visible):
    matches = [record["msg_id"] for record in journal_records(root, "user")
               if record.get("display") == visible or record.get("text") == visible]
    assert len(matches) == 1, matches
    return matches[0]


def _checkpoint_calls(provider, items):
    calls = []
    for item in items:
        if provider == RESPONSES:
            if item.get("type") == "function_call" and item.get("name") == "checkpoint":
                calls.append(item)
        elif item.get("role") == "assistant":
            for entry in item.get("tool_calls") or []:
                if (entry.get("function") or {}).get("name") == "checkpoint":
                    calls.append(entry)
    return calls


def _message_content(message):
    content = message.get("content")
    if isinstance(content, str):
        return content
    assert isinstance(content, list)
    return "".join(part.get("text", "") for part in content
                   if isinstance(part, dict) and part.get("type") in ("text", "input_text", "output_text"))


def _state_bytes(root):
    names = ("transcript.json", ".state/meta.json", ".state/transcript.last_good.json",
             "checkpoints.json", "messages.json", "log/journal.jsonl")
    return {name: (root / name).read_bytes() if (root / name).is_file() else None for name in names}


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_block_edits_keep_cached_prefix_and_memory_file(tmp_path, provider):
    """add/update/merge/drop change checkpoints.json without mutating the cached prefix or calling the summarizer."""
    holder, state = {}, {}
    summary = FakeChat([])
    client = srv = None

    def track(body):
        _track(provider, body, state)

    def first(body):
        track(body)
        return reply(provider, "first reply")

    def add_design(body):
        track(body)
        state["prefix"] = read_transcript(holder["root"])
        return checkpoint_call(provider, 1, action="add", title="Design", content="alpha")

    def add_work(body):
        track(body)
        receipt = checkpoint_receipt(last_tool_result(provider, body))
        assert receipt["status"] == "ok" and receipt["action"] == "add"
        state["design"] = receipt["id"]
        data = read_checkpoints(holder["root"])
        assert data == {"version": 1, "blocks": [{"id": state["design"], "title": "Design", "content": "alpha"}]}
        return checkpoint_call(provider, 2, action="add", title="Work", content="beta")

    def update_design(body):
        track(body)
        receipt = checkpoint_receipt(last_tool_result(provider, body))
        assert receipt["status"] == "ok" and receipt["action"] == "add"
        state["work"] = receipt["id"]
        assert state["work"] != state["design"]
        data = read_checkpoints(holder["root"])
        assert [entry["id"] for entry in data["blocks"]] == [state["design"], state["work"]]
        return checkpoint_call(provider, 3, action="update", id=state["design"], title="Design v2")

    def merge_blocks(body):
        track(body)
        receipt = checkpoint_receipt(last_tool_result(provider, body))
        assert receipt["status"] == "ok" and receipt["action"] == "update" and receipt["id"] == state["design"]
        data = read_checkpoints(holder["root"])
        assert data["blocks"][0] == {"id": state["design"], "title": "Design v2", "content": "alpha"}
        return checkpoint_call(provider, 4, action="merge", ids=[state["design"], state["work"]])

    def finish_second(body):
        track(body)
        receipt = checkpoint_receipt(last_tool_result(provider, body))
        assert receipt["status"] == "ok" and receipt["action"] == "merge" and receipt["id"] == state["design"]
        assert receipt["count"] == 1
        data = read_checkpoints(holder["root"])
        assert data == {"version": 1, "blocks": [
            {"id": state["design"], "title": "Design v2", "content": "alpha\n\nbeta"}]}
        return reply(provider, "memory merged")

    def drop_design(body):
        track(body)
        return checkpoint_call(provider, 5, action="drop", id=state["design"])

    def finish_third(body):
        track(body)
        receipt = checkpoint_receipt(last_tool_result(provider, body))
        assert receipt["status"] == "ok" and receipt["action"] == "drop" and receipt["id"] == state["design"]
        assert receipt["count"] == 0
        assert read_checkpoints(holder["root"]) == {"version": 1, "blocks": []}
        final_items = read_transcript(holder["root"])
        assert final_items[:len(state["prefix"])] == state["prefix"]
        assert not [path for path in holder["root"].rglob("*") if path.name.endswith(".tmp")]
        return reply(provider, "memory dropped")

    script = [first, add_design, add_work, update_design, merge_blocks, finish_second, drop_design, finish_third]
    try:
        configure_fixed_summarizer(summary)
        srv = FakeResponses(script) if provider == RESPONSES else FakeChat(script)
        client, sid, root, seen = start_web(tmp_path, provider, srv)
        holder["root"] = root
        send(client, sid, seen, "first question")
        send(client, sid, seen, "second question")
        send(client, sid, seen, "third question")
        assert len(srv.requests) == 8
        assert summary.requests == []
        assert "checkpoints.json" in {path.name for path in root.iterdir()}
    finally:
        if client is not None:
            client.close()
        if srv is not None:
            srv.close()
        summary.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
@pytest.mark.parametrize("bad", ["broken-json", "unknown-version"])
def test_corrupt_checkpoint_store_blocks_edits_and_recovers(tmp_path, provider, bad):
    """Broken memory rejects add/drop/compact without rewriting bytes; repairing it restores the tool."""
    corrupt = (b'{"version": 1, "blocks": [' if bad == "broken-json"
               else json.dumps({"version": 7, "blocks": []}).encode("utf-8"))
    holder, state = {}, {}
    client = srv = None

    def first(body):
        return reply(provider, "first reply")

    def try_add(body):
        return checkpoint_call(provider, 1, action="add", title="Plan", content="alpha")

    def try_drop(body):
        receipt = checkpoint_receipt(last_tool_result(provider, body))
        assert receipt["status"] == "error"
        return checkpoint_call(provider, 2, action="drop", id="b0000000000")

    def try_compact(body):
        receipt = checkpoint_receipt(last_tool_result(provider, body))
        assert receipt["status"] == "error"
        return checkpoint_call(provider, 3, action="compact", keep_recent_turns=0)

    def still_broken(body):
        receipt = checkpoint_receipt(last_tool_result(provider, body))
        assert receipt["status"] == "error"
        assert (holder["root"] / "checkpoints.json").read_bytes() == corrupt
        return reply(provider, "still broken")

    def good_add(body):
        return checkpoint_call(provider, 4, action="add", title="Recovered", content="ok")

    def good_compact(body):
        receipt = checkpoint_receipt(last_tool_result(provider, body))
        assert receipt["status"] == "ok" and receipt["action"] == "add"
        state["id"] = receipt["id"]
        return checkpoint_call(provider, 5, action="compact", keep_recent_turns=0)

    def done(body):
        receipt = checkpoint_receipt(last_tool_result(provider, body))
        assert receipt["status"] == "ok"
        assert receipt["blocks"] == [{"id": state["id"], "title": "Recovered", "content": "ok"}]
        return reply(provider, "recovered")

    script = [first, try_add, try_drop, try_compact, still_broken, good_add, good_compact, done]
    try:
        srv = FakeResponses(script) if provider == RESPONSES else FakeChat(script)
        client, sid, root, seen = start_web(tmp_path, provider, srv)
        holder["root"] = root
        send(client, sid, seen, "first question")
        (root / "checkpoints.json").write_bytes(corrupt)
        before_items = read_transcript(root)
        before_entries = read_meta(root)["user_origins"]["entries"]
        send(client, sid, seen, "second question")
        assert (root / "checkpoints.json").read_bytes() == corrupt
        items = read_transcript(root)
        assert items[:len(before_items)] == before_items
        entries = read_meta(root)["user_origins"]["entries"]
        assert entries[:len(before_entries)] == before_entries
        (root / "checkpoints.json").write_text(json.dumps({"version": 1, "blocks": []}) + "\n", encoding="utf-8")
        send(client, sid, seen, "repair")
        saved = read_checkpoints(root)
        assert saved == {"version": 1, "blocks": [{"id": state["id"], "title": "Recovered", "content": "ok"}]}
        final_items = read_transcript(root)
        assert not any(item_text(item) == "first reply" for item in final_items)
        assert len(srv.requests) == 8
    finally:
        if client is not None:
            client.close()
        if srv is not None:
            srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_legacy_compact_cleans_harness_keeps_literal_and_pending_view(tmp_path, provider):
    """Legacy complete=False compacts service notes, keeps repeated literals and only strips processed views."""
    literal = "[harness] keep me"
    note = "[harness] WARNING: legacy status note"
    png = make_png(2, 3, b"r5b-legacy")
    webp = expected_webp(png)
    warmup_answer = "warmup reply " + "a" * 3000
    holder, state = {}, {}

    def first(body):
        return reply(provider, warmup_answer)

    def view_two(body):
        return tool_call(provider, "view_image", 2, path="pic.png")

    def first_answer(body):
        return reply(provider, "first answer")

    def summary_reply(body):
        return reply(provider, "rolling summary text")

    def add_plan(body):
        return checkpoint_call(provider, 5, action="add", title="Plan", content="alpha")

    def first_reply(body):
        return reply(provider, "first reply")

    def second_reply(body):
        return reply(provider, "second reply")

    def view_three(body):
        return tool_call(provider, "view_image", 3, path="pic.png")

    def compact_request(body):
        state["pre"] = read_transcript(holder["root"])
        return checkpoint_call(provider, 6, action="compact", summary="legacy compact", keep_recent_turns=2)

    def final_reply(body):
        state["post_body"] = body
        return reply(provider, "done")

    script = [first, first_answer, summary_reply, summary_reply, view_two, add_plan, first_reply, second_reply,
              view_three, compact_request, final_reply]
    srv = FakeResponses(script) if provider == RESPONSES else FakeChat(script)
    try:
        root, agent = start_agent(tmp_path, provider, srv)
        holder["root"] = root
        (root.parent / "work" / "pic.png").write_bytes(png)
        assert agent.submit("warmup") == ("replied", warmup_answer)
        assert agent.submit("first request") == ("replied", "first answer")
        agent.cfg["compaction"] = {"enabled": True, "threshold_tokens": 1, "keep_recent_tokens": 0}
        assert agent.compact_context(force=True) is True
        agent.cfg["compaction"] = {"enabled": False}
        assert item_text(read_transcript(root)[0]).startswith(compaction.PREFIX)
        assert agent.submit(literal) == ("replied", "first reply")
        assert agent.submit(literal) == ("replied", "second reply")
        agent.append_note(note)
        agent.save_transcript()
        agent.save_meta()

        meta_data = read_meta(root)
        literal_events = [event for event in journal_records(root, "user") if event.get("text") == literal]
        assert len(literal_events) == 2
        entries = {entry["msg_id"]: entry for entry in meta_data["user_origins"]["entries"]}
        digests = [entries[event["msg_id"]]["original_digest"] for event in literal_events]
        meta_data["user_origins"] = {"version": 1, "complete": False, "digests": digests}
        for key in ("rollback_user_origins", "pending_edit_report", "rollback_cards"):
            meta_data.pop(key, None)
        write_meta(root, meta_data)

        reloaded = Agent(root)
        reloaded.log_to_stderr = False
        reloaded.start()
        assert reloaded.submit("last request") == ("replied", "done")
    finally:
        srv.close()

    final = read_transcript(root)
    literal_items = [item for item in final if item.get("role") == "user" and item_text(item) == literal]
    assert len(literal_items) == 2
    assert not any("rolling summary text" in item_text(item) for item in final)
    assert not any(note in item_text(item) for item in final)
    assert len(_checkpoint_calls(provider, final)) == 1
    references = [item for item in final
                  if item.get("role") == "user" and "[image msg_id=" in item_text(item)
                  and not any(part.get("type") in ("image", "input_image", "image_url")
                              for part in item.get("content", []) if isinstance(part, dict))]
    assert len(references) == 1
    views = [event for event in journal_records(root, "tool_result") if event.get("tool") == "view_image"]
    assert len(views) == 2
    view = next(event for event in views if event["msg_id"] in item_text(references[0]))
    ref = view["attachments"][0]
    assert ref["path"] in item_text(references[0])
    assert f"{ref['width']}x{ref['height']}" in item_text(references[0])
    pending = [item for item in final if item.get("role") == "user"
               and item_text(item).startswith("[harness] view_image ")
               and any(part.get("type") in ("image", "input_image", "image_url")
                       for part in item.get("content", []) if isinstance(part, dict))]
    assert len(pending) == 1
    assert decoded_image_bytes(pending[0]["content"]) == [webp]

    receipt = checkpoint_receipt(last_tool_result(provider, state["post_body"]))
    assert receipt["status"] == "ok" and len(receipt["blocks"]) == 1
    assert [entry[key] for entry in receipt["blocks"] for key in ("title", "content")] == ["Plan", "alpha"]
    wire = json.dumps(request_items(provider, state["post_body"]), ensure_ascii=False)
    assert wire.count(literal) == 2
    assert note not in wire and "rolling summary text" not in wire
    assert len(_checkpoint_calls(provider, request_items(provider, state["post_body"]))) == 1


def test_legacy_queued_harness_literal_keeps_pair_with_keep_two(tmp_path):
    """A legacy queued [harness] literal makes both copies continuations; keep=2 must not cut the pair."""
    literal = "[harness] legacy literal X"
    holder, state = {}, {}

    def first(body):
        holder["agent"].queue_message(literal)
        return tool_call(RESPONSES, "session_history", 1, msg_id="0" * 32)

    def after_pair(body):
        return reply(RESPONSES, "pair reply")

    def ask_compact(body):
        return checkpoint_call(RESPONSES, 2, action="compact", keep_recent_turns=2)

    def finish(body):
        receipt = checkpoint_receipt(last_tool_result(RESPONSES, body))
        state["receipt"] = receipt
        return reply(RESPONSES, "done")

    srv = FakeResponses([first, after_pair, ask_compact, finish])
    agent = None
    try:
        root, agent = start_agent(tmp_path, RESPONSES, srv)
        holder["agent"] = agent
        assert agent.submit(literal) == ("replied", "pair reply")
        meta_data = read_meta(root)
        user_events = [event for event in journal_records(root, "user") if event.get("text") == literal]
        assert len(user_events) == 2 and sum(bool(event.get("queued")) for event in user_events) == 1
        entries = {entry["msg_id"]: entry for entry in meta_data["user_origins"]["entries"]}
        digests = [entries[event["msg_id"]]["original_digest"] for event in user_events]
        meta_data["user_origins"] = {"version": 1, "complete": False, "digests": digests}
        for key in ("rollback_user_origins", "pending_edit_report", "rollback_cards"):
            meta_data.pop(key, None)
        write_meta(root, meta_data)
        reloaded = Agent(root)
        reloaded.log_to_stderr = False
        reloaded.start()
        assert reloaded.submit("current request") == ("replied", "done")
    finally:
        if agent is not None:
            agent.cancel()
        srv.close()

    assert state["receipt"]["status"] == "ok"
    final = read_transcript(root)
    calls = [item for item in final if item.get("type") == "function_call" and item.get("name") == "session_history"]
    assert len(calls) == 1
    assert any(item.get("type") == "function_call_output" and item.get("call_id") == calls[0].get("call_id")
               for item in final)
    assert sum(item.get("role") == "user" and item_text(item) == literal for item in final) == 2
    assert any(item.get("role") == "assistant" and item_text(item) == "pair reply" for item in final)
    assert any(item.get("role") == "user" and item_text(item) == "current request" for item in final)


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_branch_and_rewind_copy_blocks_and_prune_cut_cards(tmp_path, provider):
    """A cut keeps the current named blocks and card IDs, drops cut cards, and never drops a user message."""
    with card_session(tmp_path, provider) as scene:
        root, sid, client = scene.root, scene.sid, scene.client
        data = read_checkpoints(root)
        assert data["version"] == 2
        assert [entry["title"] for entry in data["blocks"]] == ["Design", "Work"]
        assert [entry["id"] for entry in data["blocks"]] == [scene.state["design"], scene.state["work"]]
        card, = data["cards"]
        assert card["id"] == scene.state["card"]
        assert card["msg_ids"] == [scene.state["second_answer"]]
        assert card["summary"] == "summary of second answer"
        assert len(scene.summary.requests) == 1
        source_items = read_transcript(root)
        assert not any(item.get("role") == "assistant" and item_text(item) == "second answer"
                       for item in source_items)

        status, branch = client.request(f"/api/sessions/{sid}/branch", {"n": 0})
        assert status == 200, branch
        branch_root = session.sessions_dir() / branch["id"]
        branch_data = read_checkpoints(branch_root)
        assert branch_data["version"] == 2
        assert branch_data["blocks"] == data["blocks"]
        assert branch_data["cards"] == []
        branch_items = read_transcript(branch_root)
        assert not any(item.get("role") == "user" and item_text(item) == "second question"
                       for item in branch_items)
        assert not any(item.get("role") == "assistant" and item_text(item) == "second answer"
                       for item in branch_items)
        assert read_checkpoints(root) == data

        status, body = client.request(f"/api/sessions/{sid}/rewind", {"n": 1, "what": "conversation"})
        assert status == 200 and body["conversation"] is True and body["text"] == "second question"
        rewound = read_checkpoints(root)
        assert rewound["version"] == 2
        assert rewound["blocks"] == data["blocks"]
        assert [entry["id"] for entry in rewound["blocks"]] == [scene.state["design"], scene.state["work"]]
        assert rewound["cards"] == []
        items = read_transcript(root)
        user_texts = [item_text(item) for item in items if item.get("role") == "user"]
        assert any(text.endswith("first question") for text in user_texts)
        assert not any(text == "second question" for text in user_texts)
        assert not any(item.get("role") == "assistant" and item_text(item) == "second answer" for item in items)
        assert len(scene.summary.requests) == 1


def test_c4_rewind_write_failure_restores_cards_and_journal(tmp_path, monkeypatch):
    """A transcript replace OSError during Web rewind must not publish the card cut or a rewind marker."""
    with card_session(tmp_path, RESPONSES) as scene:
        root, sid, client = scene.root, scene.sid, scene.client
        before = _state_bytes(root)
        cards_before = read_checkpoints(root)
        real_replace = os.replace
        destination = os.path.normcase(os.path.abspath(os.fspath(root / "transcript.json")))
        failed = []

        def flaky_replace(src, dst, *args, **kwargs):
            if os.path.normcase(os.path.abspath(os.fspath(dst))) == destination and not failed:
                failed.append(os.fspath(dst))
                raise OSError("simulated transcript replace failure")
            return real_replace(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, "replace", flaky_replace)
        status, body = client.request(f"/api/sessions/{sid}/rewind", {"n": 1, "what": "conversation"})
        assert len(failed) == 1
        assert status == 409 and body.get("code") == "refused", (status, body)
        assert _state_bytes(root) == before
        assert read_checkpoints(root) == cards_before
        assert not any(record.get("kind") == "rewind" for record in journal_records(root))

        status, body = client.request(f"/api/sessions/{sid}/rewind", {"n": 1, "what": "conversation"})
        assert status == 200 and body["conversation"] is True and body["text"] == "second question"
        saved = read_checkpoints(root)
        assert saved["version"] == 2
        assert saved["blocks"] == cards_before["blocks"]
        assert saved["cards"] == []
        assert sum(record.get("kind") == "rewind" for record in journal_records(root)) == 1


def test_c4_damaged_display_is_unavailable_to_history_original(tmp_path):
    """Changing only the journal display leaves the proof invalid, so history returns an error, not the forgery."""
    holder, state = {}, {}
    question = "visible original question"

    def first(body):
        return reply(RESPONSES, "first answer")

    def read_original(body):
        uid = _find_user_id(holder["root"], question)
        state["uid"] = uid
        return tool_call(RESPONSES, "session_history", 2, msg_id=uid)

    def finish(body):
        result = last_tool_result(RESPONSES, body)
        payload = json.loads(result)
        assert payload.get("status") == "error"
        assert "FORGED DISPLAY" not in result and question not in result
        return reply(RESPONSES, "done")

    srv = FakeResponses([first, read_original, finish])
    try:
        root, agent = start_agent(tmp_path, RESPONSES, srv)
        holder["root"] = root
        assert agent.submit(question) == ("replied", "first answer")
        path = root / "log" / "journal.jsonl"
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        uid = next(record["msg_id"] for record in records
                   if record.get("kind") == "user" and record.get("text") == question)
        for record in records:
            if record.get("kind") == "user" and record.get("msg_id") == uid:
                record["display"] = "FORGED DISPLAY"
        path.write_text("".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
                        encoding="utf-8")
        assert agent.submit("read it") == ("replied", "done")
    finally:
        srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_c4_visible_context_literal_folds_as_data_with_low_threshold(tmp_path, provider):
    """With min 9 the generated preamble is separated from a visible <context> literal sent as user data."""
    holder, state = {}, {}
    summary = FakeChat([{"content": "linked title"}])
    client = srv = None
    visible = "<context>\n<environment>\nLITERAL_R5B_CONTEXT\n" + "v" * 24 + " /fold-skill\n</context>"

    def first(body):
        return reply(provider, "first answer")

    def ask_fold(body):
        uid = _find_user_id(holder["root"], visible)
        state["uid"] = uid
        return checkpoint_call(provider, 2, action="compact", fold_users=[uid], keep_recent_turns=2)

    def after_fold(body):
        receipt = checkpoint_receipt(last_tool_result(provider, body))
        assert receipt["status"] == "ok" and receipt["folded_users"] == 1
        return reply(provider, "folded")

    script = [first, ask_fold, after_fold]
    try:
        configure_fixed_summarizer(summary, min_chars=9)
        srv = FakeResponses(script) if provider == RESPONSES else FakeChat(script)
        client = Client(tmp_path / "project")
        cwd = client.hub.cwd
        (cwd / "AGENTS.md").write_text("# Project\nPROJECT_SENTINEL_R5B\n", encoding="utf-8")
        skill = cwd / ".agents" / "skills" / "fold-skill" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("---\nname: fold-skill\ndescription: fixture skill\n---\n"
                         "SKILL_BODY_SENTINEL_R5B\n", encoding="utf-8")
        configure_web(provider, srv)
        session.set_trust(cwd, True)
        status, made = client.request("/api/sessions", {})
        assert status == 200, made
        sid = made["id"]
        root = session.sessions_dir() / sid
        holder["root"] = root
        seen = []
        client.events(sid, seen)
        send(client, sid, seen, visible)
        send(client, sid, seen, "fold it")
    finally:
        if client is not None:
            client.close()
        if srv is not None:
            srv.close()
        summary.close()

    assert len(summary.requests) == 1
    body = summary.requests[0]
    assert not body.get("tools")
    sent = _message_content(body["messages"][1])
    assert sent == visible
    serialized = json.dumps(body, ensure_ascii=False)
    assert "PROJECT_SENTINEL_R5B" not in serialized and "SKILL_BODY_SENTINEL_R5B" not in serialized
    assert "fold it" not in serialized
    final = read_transcript(root)
    folded = [item for item in final if item.get("role") == "user"
              and folded_anchor(item_text(item), state["uid"], "linked title")]
    assert len(folded) == 1
    text = item_text(folded[0])
    assert "linked title" in text and "PROJECT_SENTINEL_R5B" in text and "SKILL_BODY_SENTINEL_R5B" in text
    assert "LITERAL_R5B_CONTEXT" not in text


def test_c4_duplicate_fold_users_in_dsml_is_rejected_before_mutation(tmp_path):
    """Repeated DSML parameters fail before folding while one parameter folds the same long request."""
    holder, state = {}, {}
    long_text = "L" * 2050 + " DSML_FOLD_SENTINEL"
    title = "dsml folded title"
    summary = FakeChat([{"content": title}])
    srv = None

    def duplicate(body):
        uid = user_msg_id(holder["root"], long_text)
        state["uid"] = uid
        content = "Before " + block(("checkpoint", [
            ("action", "false", json.dumps("compact")),
            ("fold_users", "false", json.dumps([uid])),
            ("fold_users", "false", json.dumps([uid])),
        ]))
        return {"content": content}

    def after_duplicate(body):
        receipt = checkpoint_receipt(last_tool_result(CHAT, body))
        assert receipt["status"] == "error"
        state["duplicate"] = receipt
        items = read_transcript(holder["root"])
        assert any(item.get("role") == "user" and item_text(item) == long_text for item in items)
        assert not any(folded_anchor(item_text(item), state["uid"]) for item in items)
        assert summary.requests == [] and not (holder["root"] / "checkpoints.json").exists()
        content = "Single " + block(("checkpoint", [
            ("action", "false", json.dumps("compact")),
            ("fold_users", "false", json.dumps([state["uid"]])),
        ]))
        return {"content": content}

    def after_single(body):
        receipt = checkpoint_receipt(last_tool_result(CHAT, body))
        assert receipt["status"] == "ok" and receipt["folded_users"] == 1
        state["single"] = receipt
        return {"content": "after single"}

    try:
        configure_fixed_summarizer(summary)
        srv = FakeChat([duplicate, after_duplicate, after_single])
        root, agent = start_agent(tmp_path, CHAT, srv, model="deepseek-v4-pro")
        holder["root"] = root
        assert agent.submit(long_text) == ("replied", "after single")
        items = read_transcript(root)
        folded = [item for item in items if item.get("role") == "user"
                  and folded_anchor(item_text(item), state["uid"], title)]
        assert len(folded) == 1
        assert len(summary.requests) == 1
        assert _message_content(summary.requests[0]["messages"][1]) == long_text
    finally:
        if srv is not None:
            srv.close()
        summary.close()


def test_c4_rolling_summary_cut_removes_wrapper_and_keeps_user_literal(tmp_path):
    """A rolling summary that covers cut turns is discarded by both branch and rewind; the user anchor stays."""
    srv = FakeResponses([[say("first answer")], [say("second answer")], [say("third answer")],
                         [say("rolling summary text")]])
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, RESPONSES, srv)
        send(client, sid, seen, "first request")
        send(client, sid, seen, "second request")
        send(client, sid, seen, "third request")
        agent = client.hub.controller(sid).agent
        agent.cfg["compaction"] = {"enabled": True, "threshold_tokens": 1, "keep_recent_tokens": 0}
        assert agent.compact_context(force=True) is True
        agent.cfg["compaction"] = {"enabled": False}
        compacted = read_transcript(root)
        assert item_text(compacted[0]).startswith(compaction.PREFIX)
        assert "rolling summary text" in item_text(compacted[0])

        status, branch = client.request(f"/api/sessions/{sid}/branch", {"n": 0})
        assert status == 200, branch
        branch_items = read_transcript(session.sessions_dir() / branch["id"])
        user_texts = [item_text(item) for item in branch_items if item.get("role") == "user"]
        assert len(user_texts) == 1 and user_texts[0].endswith("first request")
        assert not any("rolling summary text" in item_text(item) for item in branch_items)

        status, body = client.request(f"/api/sessions/{sid}/rewind", {"n": 1, "what": "conversation"})
        assert status == 200 and body["conversation"] is True and body["text"] == "second request"
        rewound = read_transcript(root)
        user_texts = [item_text(item) for item in rewound if item.get("role") == "user"]
        assert len(user_texts) == 1 and user_texts[0].endswith("first request")
        assert not any("rolling summary text" in item_text(item) for item in rewound)
        assert "rolling_summary" not in read_meta(root)["user_origins"]
    finally:
        if client is not None:
            client.close()
        srv.close()
