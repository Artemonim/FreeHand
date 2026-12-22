"""Registry lifecycle: compaction, rewind, fork/branch and image-strip/rollback recovery."""
from __future__ import annotations

import base64
import copy
import json

from edit_helpers import (decoded_image_bytes, edit_transcript, expected_webp, image_blocks, journal_records, make_png,
                          read_transcript, request_notes, user_item)
from fakes import FakeResponses, make_session, say
from freehand import session
from freehand.runtime import compaction, providers
from freehand.runtime.agent import Agent
from waiting import wait_until
from test_server import project as project_fixture

project = project_fixture
RESPONSES = providers.RESPONSES


def report_text(request, provider=RESPONSES):
    return "\n".join(request_notes(request, provider))


def latest_edit_note(request, provider=RESPONSES):
    notes = request_notes(request, provider)
    return notes[-1] if notes else ""


def user_texts(items):
    return ["".join(part.get("text", "") for part in item.get("content", [])
                    if isinstance(part, dict) and part.get("type") in ("input_text", "text", "output_text"))
            for item in items if item.get("type") == "message" and item.get("role") == "user"]


def bump_assistant(items):
    for item in items:
        if item.get("role") != "assistant":
            continue
        content = item.get("content")
        if isinstance(content, str):
            item["content"] = content + "!"
            return
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    block["text"] += "!"
                    return
    raise AssertionError("no assistant message to edit")


def _two_turn_agent(tmp_path, script):
    srv = FakeResponses(script)
    h = make_session(tmp_path, srv.url)
    agent = Agent(h)
    agent.start()
    assert agent.submit("old request\n" + "x" * 12000) == ("replied", "one")
    assert agent.submit("recent request\n" + "z" * 1200) == ("replied", "two")
    return srv, h, agent


def _append_harmless_edit(h):
    edit_transcript(h, lambda items: [*items, user_item(RESPONSES, "harmless edit", None)])


def test_compaction_prunes_summarized_origins_and_retains_recent_original(tmp_path):
    srv, h, agent = _two_turn_agent(tmp_path, [[say("one")], [say("two")], [say("summary")], [say("after")]])
    try:
        pre_compaction = copy.deepcopy(agent.items)
        assert len(agent.meta["user_origins"]["digests"]) == 2
        agent.cfg["compaction"] = {"enabled": True, "threshold_tokens": 1, "keep_recent_tokens": 200}
        assert agent.compact_context()
        assert agent.edited_pending is True
        compacted_items = read_transcript(h)
        assert compacted_items[0]["content"][0]["text"].startswith(compaction.PREFIX)
        assert not any(text.startswith("old request") for text in user_texts(compacted_items))
        assert any(text.startswith("recent request") for text in user_texts(compacted_items))
        assert len(agent.meta["user_origins"]["digests"]) == 1
        assert len(journal_records(h, "compaction")) == 1

        agent.cfg["compaction"] = {"enabled": False}
        _append_harmless_edit(h)
        agent.load_transcript_if_edited(when="between turns")
        assert agent.run_turn(interactive=True) == ("replied", "after")
    finally:
        srv.close()

    request = srv.requests[3]
    note = latest_edit_note(request)
    assert "Original user messages: preserved (1/1)" in note
    assert "WARNING:" not in note and "missing or changed" not in note
    sent = json.dumps(request["input"], ensure_ascii=False)
    assert "old request" not in sent and "recent request" in sent
    assert len(meta_json(h)["user_origins"]["digests"]) == 1
    assert pre_compaction[0]["content"][0]["text"].startswith("old request")


def meta_json(h):
    return json.loads((h / ".state" / "meta.json").read_text(encoding="utf-8"))


def test_compaction_keeps_a_previously_missing_original_missing_without_resurrection(tmp_path):
    srv, h, agent = _two_turn_agent(
        tmp_path, [[say("one")], [say("two")], [say("after delete")], [say("summary")], [say("after")]])
    try:
        def remove_old(items):
            for index, item in enumerate(items):
                if (item.get("type") == "message" and item.get("role") == "user"
                        and user_texts([item])[0].startswith("old request")):
                    del items[index]
                    return
            raise AssertionError("old original missing")

        edit_transcript(h, remove_old)
        agent.load_transcript_if_edited(when="between turns")
        assert agent.run_turn(interactive=True) == ("replied", "after delete")
        assert "WARNING: 1 of 2 tracked original user messages are missing or changed" in report_text(
            srv.requests[2], RESPONSES)
        assert len(meta_json(h)["user_origins"]["digests"]) == 2

        agent.cfg["compaction"] = {"enabled": True, "threshold_tokens": 1, "keep_recent_tokens": 200}
        assert agent.compact_context()
        assert len(agent.meta["user_origins"]["digests"]) == 2
        assert not any(text.startswith("old request") for text in user_texts(read_transcript(h)))

        agent.cfg["compaction"] = {"enabled": False}
        _append_harmless_edit(h)
        agent.load_transcript_if_edited(when="between turns")
        assert agent.run_turn(interactive=True) == ("replied", "after")
    finally:
        srv.close()

    request = srv.requests[4]
    note = latest_edit_note(request)
    assert "WARNING: 1 of 2 tracked original user messages are missing or changed" in note
    assert "Original user messages: preserved" not in note
    assert "old request" not in json.dumps(request["input"], ensure_ascii=False)
    assert len(meta_json(h)["user_origins"]["digests"]) == 2


def test_rejected_edit_after_compaction_restores_pre_compaction_origins_and_items(tmp_path):
    srv, h, agent = _two_turn_agent(
        tmp_path, [[say("one")], [say("two")], [say("summary")],
                  ("error", 400, {"error": {
                      "message": "No tool call found for function call output with call_id orphan.",
                      "code": "validation_error"}}),
                  [say("recovered")], [say("check")]])
    try:
        agent.cfg["compaction"] = {"enabled": True, "threshold_tokens": 1, "keep_recent_tokens": 200}
        assert agent.compact_context()
        assert len(agent.meta["user_origins"]["digests"]) == 1
        assert "compacted summary" not in json.dumps(read_transcript(h))
        agent.cfg["compaction"] = {"enabled": False}

        def add_orphan(items):
            items.append({"type": "function_call_output", "call_id": "orphan", "output": "invalid edit"})

        edit_transcript(h, add_orphan)
        assert agent.submit("after edit") == ("replied", "recovered")
        assert agent.edited_pending is False
        assert "transcript edited since" not in agent.status_line()
        restored_transcript = read_transcript(h)
        restored_texts = user_texts(restored_transcript)
        assert any(text.startswith("old request") for text in restored_texts)
        assert any(text.startswith("recent request") for text in restored_texts)
        assert "after edit" in restored_texts and not any("summary" in text for text in restored_texts)
        restored_meta = meta_json(h)
        assert len(restored_meta["user_origins"]["digests"]) == 3
        assert restored_meta["transcript_edit_pending"] is False
        assert "rollback_user_origins" not in restored_meta
        assert "pending_edit_report" not in restored_meta
        assert len(journal_records(h, "transcript_revert")) == 1
        sent = json.dumps(srv.requests[4]["input"], ensure_ascii=False)
        assert "old request" in sent and "recent request" in sent and "after edit" in sent
        assert "compacted summary" not in sent and "orphan" not in sent

        edit_transcript(h, bump_assistant)
        agent.load_transcript_if_edited(when="between turns")
        assert agent.run_turn(interactive=True) == ("replied", "check")
    finally:
        srv.close()

    note = latest_edit_note(srv.requests[5])
    assert "Original user messages: preserved (3/3)" in note
    assert "WARNING:" not in note and "missing or changed" not in note


def test_rewind_prunes_cut_origins_and_clears_pending_edit_state(tmp_path):
    srv = FakeResponses([[say("one")], [say("two")], [say("after rewind")]])
    try:
        h = make_session(tmp_path, srv.url)
        agent = Agent(h)
        agent.start()
        assert agent.submit("first") == ("replied", "one")
        cut = len(agent.items)
        assert agent.submit("second") == ("replied", "two")
        assert len(agent.meta["user_origins"]["digests"]) == 2
        edit_transcript(h, lambda items: [*items, user_item(RESPONSES, "pending edit", None)])
        agent.load_transcript_if_edited(when="between turns")
        assert agent.edited_pending is True and agent.context_est is not None
        assert "rollback_user_origins" in agent.meta and "pending_edit_report" in agent.meta
        session.rewind_conversation(agent, cut, users=1)
        retained = read_transcript(h)
        assert retained == agent.items
        assert user_texts(retained) == ["first"]
        saved = meta_json(h)
        assert len(saved["user_origins"]["digests"]) == 1 and saved["user_origins"]["complete"] is True
        assert saved["transcript_edit_pending"] is False
        assert "rollback_user_origins" not in saved and "pending_edit_report" not in saved
        assert agent.edited_pending is False and agent.context_est is None
        assert "transcript edited since" not in agent.status_line()

        assert agent.submit("after rewind") == ("replied", "after rewind")
        report = report_text(srv.requests[2])
        assert "WARNING:" not in report and "missing or changed" not in report
        sent = json.dumps(srv.requests[2]["input"], ensure_ascii=False)
        assert "first" in sent and "after rewind" in sent
        assert "second" not in sent and "pending edit" not in sent
        assert user_texts(read_transcript(h)) == ["first", "after rewind"]
        assert len(meta_json(h)["user_origins"]["digests"]) == 2
        assert "transcript edited since" not in agent.status_line()
    finally:
        srv.close()


def test_session_fork_prunes_origins_clears_pending_rollback_and_leaves_source(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    srv = FakeResponses([[say("one")], [say("two")], [say("branch reply")]])
    try:
        d = session.create(work, interactive=True, overrides={
            "api_base": srv.url, "model": "fake", "auth": "none", "progress_updates": False})
        agent = Agent(d)
        agent.start()
        assert agent.submit("first") == ("replied", "one")
        assert agent.submit("second") == ("replied", "two")
        assert len(meta_json(d)["user_origins"]["digests"]) == 2
        second_index = next(index for index, item in enumerate(agent.items)
                            if item.get("type") == "message" and item.get("role") == "user"
                            and user_texts([item]) == ["second"])
        cut_items = copy.deepcopy(agent.items[:second_index])
        edit_transcript(d, lambda items: [*items, user_item(RESPONSES, "pending edit", None)])
        agent.load_transcript_if_edited(when="between turns")
        agent.save_transcript(good=False)
        agent.save_meta()
        assert meta_json(d)["transcript_edit_pending"] is True
        source_files = {name: (d / name).read_bytes() for name in
                        ("transcript.json", ".state/meta.json", ".state/transcript.last_good.json")}
        branch = session.fork(d, items=cut_items, acquire_lock=False)
        assert {name: (d / name).read_bytes() for name in source_files} == source_files
        assert read_transcript(branch) == cut_items
        branch_meta = meta_json(branch)
        assert len(branch_meta["user_origins"]["digests"]) == 1
        assert branch_meta["transcript_edit_pending"] is False
        assert "rollback_user_origins" not in branch_meta and "pending_edit_report" not in branch_meta
        backup = json.loads((branch / ".state" / "transcript.last_good.json").read_text(encoding="utf-8"))
        assert backup["items"] == cut_items
        branch_agent = Agent(branch)
        assert branch_agent.start() is True
        assert branch_agent.edited_pending is False
        assert "transcript edited since" not in branch_agent.status_line()
        edit_transcript(branch, bump_assistant)
        assert branch_agent.submit("branch new") == ("replied", "branch reply")
        note = latest_edit_note(srv.requests[2])
        assert "Original user messages: preserved (2/2)" in note
        assert "WARNING:" not in note
        sent = json.dumps(srv.requests[2]["input"], ensure_ascii=False)
        assert "first" in sent and "branch new" in sent
        assert "second" not in sent and "pending edit" not in sent
        assert {name: (d / name).read_bytes() for name in source_files} == source_files
    finally:
        srv.close()


def test_web_branch_prunes_origins_and_has_consistent_pending_state(project):
    srv = FakeResponses([[say("One.")], [say("Two.")], [say("Branch reply.")]])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(project.hub.cwd, True)
        status, made = project.request("/api/sessions", {})
        assert status == 200
        sid = made["id"]
        at = f"/api/sessions/{sid}"
        seen = []
        project.events(sid, seen)
        for number, text in enumerate(["first", "second"], 1):
            project.request(at + "/message", {"text": text})
            wait_until(lambda: sum(event["type"] == "idle" for event in seen) == number,
                       what=f"turn {number}")
        source = session.sessions_dir() / sid
        source_files = {name: (source / name).read_bytes() for name in
                        ("transcript.json", ".state/meta.json", ".state/transcript.last_good.json")}
        status, branch_info = project.request(at + "/branch", {"n": 0})
        assert status == 200 and branch_info["id"] != sid
        branch = session.sessions_dir() / branch_info["id"]
        branch_items = read_transcript(branch)
        assert any("first" in text for text in user_texts(branch_items))
        assert "second" not in json.dumps(branch_items) and "Two." not in json.dumps(branch_items)
        branch_meta = meta_json(branch)
        assert len(branch_meta["user_origins"]["digests"]) == 1
        assert branch_meta["transcript_edit_pending"] is False
        assert "rollback_user_origins" not in branch_meta and "pending_edit_report" not in branch_meta
        backup = json.loads((branch / ".state" / "transcript.last_good.json").read_text(encoding="utf-8"))
        assert backup["items"] == branch_items
        assert {name: (source / name).read_bytes() for name in source_files} == source_files

        edit_transcript(branch, bump_assistant)
        project.request(f"/api/sessions/{branch_info['id']}/message", {"text": "branch next"})
        wait_until(lambda: len(srv.requests) == 3, what="the branch turn")
        note = latest_edit_note(srv.requests[2])
        assert "Original user messages: preserved (2/2)" in note
        assert "WARNING:" not in note
        sent = json.dumps(srv.requests[2]["input"], ensure_ascii=False)
        assert "first" in sent and "branch next" in sent
        assert "second" not in sent and "Two." not in sent
        assert {name: (source / name).read_bytes() for name in source_files} == source_files
    finally:
        srv.close()


def test_image_strip_then_schema_rejection_rolls_back_to_matching_origins(tmp_path):
    png = make_png(2, 3, b"strip-a")
    image_part = {"type": "input_image",
                  "image_url": "data:image/png;base64," + base64.b64encode(png).decode()}
    srv = FakeResponses([
        [say("one")],
        ("error", 422, {"error": {"message": "The image data you provided does not represent a valid image."}}),
        ("error", 422, {"error": {"message": "Failed to deserialize the JSON body into the target type: "
                                            "messages[1].content: missing field `url`"}}),
        [say("recovered")],
        [say("check")],
    ])
    try:
        h = make_session(tmp_path, srv.url)
        agent = Agent(h)
        agent.start()
        assert agent.submit("look", images=[image_part]) == ("replied", "one")
        assert len(meta_json(h)["user_origins"]["digests"]) == 1
        edit_transcript(h, bump_assistant)
        assert agent.submit("after") == ("replied", "recovered")
        assert agent.edited_pending is False
        restored = read_transcript(h)
        assert expected_webp(png) in decoded_image_bytes(image_blocks({"input": restored}, RESPONSES))
        assert len(meta_json(h)["user_origins"]["digests"]) == 2
        assert "rollback_user_origins" not in meta_json(h)
        assert "pending_edit_report" not in meta_json(h)
        assert len(journal_records(h, "image_strip")) == 1
        assert len(journal_records(h, "transcript_revert")) == 1
        kinds = [record["kind"] for record in journal_records(h)]
        assert kinds.index("image_strip") < kinds.index("transcript_revert")
        assert "WARNING:" not in report_text(srv.requests[3])

        edit_transcript(h, bump_assistant)
        agent.load_transcript_if_edited(when="between turns")
        assert agent.run_turn(interactive=True) == ("replied", "check")
    finally:
        srv.close()

    note = latest_edit_note(srv.requests[4])
    assert "Original user messages: preserved (2/2)" in note
    assert "WARNING:" not in note and "missing or changed" not in note


def test_accepted_strip_keeps_rekeyed_origin_digest_for_later_checks(tmp_path):
    png = make_png(2, 3, b"strip-b")
    image_part = {"type": "input_image",
                  "image_url": "data:image/png;base64," + base64.b64encode(png).decode()}
    srv = FakeResponses([
        [say("one")],
        ("error", 422, {"error": {"message": "The image data you provided does not represent a valid image."}}),
        [say("stripped")],
        [say("check")],
    ])
    try:
        h = make_session(tmp_path, srv.url)
        agent = Agent(h)
        agent.start()
        assert agent.submit("look", images=[image_part]) == ("replied", "one")
        edit_transcript(h, bump_assistant)
        assert agent.submit("after") == ("replied", "stripped")
        assert agent.edited_pending is False
        assert image_blocks({"input": read_transcript(h)}, RESPONSES) == []
        assert providers.IMAGE_REMOVED in json.dumps(read_transcript(h), ensure_ascii=False)
        saved = meta_json(h)
        assert saved["transcript_edit_pending"] is False
        assert "rollback_user_origins" not in saved and "pending_edit_report" not in saved
        assert len(saved["user_origins"]["digests"]) == 2
        assert len(journal_records(h, "image_strip")) == 1
        accepted_note = latest_edit_note(srv.requests[2])
        assert "Original user messages: preserved (2/2)" in accepted_note
        assert "WARNING:" not in accepted_note

        edit_transcript(h, bump_assistant)
        agent.load_transcript_if_edited(when="between turns")
        assert agent.run_turn(interactive=True) == ("replied", "check")
    finally:
        srv.close()

    note = latest_edit_note(srv.requests[3])
    assert "Original user messages: preserved (2/2)" in note
    assert "WARNING:" not in note and "missing or changed" not in note
