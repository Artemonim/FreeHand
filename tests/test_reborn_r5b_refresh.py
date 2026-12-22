"""C5 refresh_context, drop_skills and rewind projections through real Web delivery and the next request."""
from __future__ import annotations

import copy
import json
import shutil

import pytest

from edit_helpers import read_transcript, write_transcript
from freehand import cli, textutil
from r5b_helpers import (
    CHAT,
    RESPONSES,
    checkpoint_receipt,
    item_text,
    last_tool_result,
    read_meta,
    reply,
    request_items,
    send,
    start_web,
    tool_call,
    write_meta,
)
from test_reborn_r5b_skills import (
    OPEN_CONTEXT,
    as_legacy_v1,
    compact_turn,
    mentions_path,
    reopen,
    request_texts,
    server_for,
    skill_markdown,
    updates_after,
    updates_in,
    user_event,
    wire_text,
    write_project_skill,
)


def _first_item_text(provider, body):
    return request_texts(provider, body)[0]


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
@pytest.mark.parametrize("mode", ["starter", "added"])
def test_drop_without_refresh_keeps_catalog_removal_and_refresh_clears_it(tmp_path, provider, mode):
    """A deleted invoked skill keeps one catalog removal after drop; a later refresh clears it and rebuilds base."""
    srv = server_for(provider)
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, provider, srv)
        cwd = client.hub.cwd
        (cwd / "AGENTS.md").write_text("RULE_A\n", encoding="utf-8")
        skill = None
        if mode == "starter":
            skill = write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY_A")
        srv.script.append(lambda body: reply(provider, "first"))
        send(client, sid, seen, "hello")
        if mode == "added":
            skill = write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY_A")

        srv.script.append(lambda body: reply(provider, "second"))
        send(client, sid, seen, "please /deploy now")
        invoked = srv.requests[-1]
        assert '<invoked_skill name="deploy"' in wire_text(provider, invoked)
        assert "DEPLOY_BODY_A" in wire_text(provider, invoked)
        if mode == "added":
            added = "\n".join(updates_in(provider, invoked))
            assert "DEPLOY_DESC" in added and mentions_path(added, skill)
        uid = user_event(root, "please /deploy now")["msg_id"]

        shutil.rmtree(skill.parent)
        srv.script.append(lambda body: reply(provider, "third"))
        send(client, sid, seen, "after delete")
        deleted = "\n".join(updates_in(provider, srv.requests[-1]))
        assert mentions_path(deleted, skill) and deleted.count("Instructions removed:") == 1

        srv.script.extend(compact_turn(provider, drop_skills=True))
        send(client, sid, seen, "compact drop")
        after = srv.requests[-1]
        receipt = checkpoint_receipt(last_tool_result(provider, after))
        assert receipt["status"] == "ok" and receipt.get("dropped_skills") == 1
        assert '<invoked_skill name="deploy"' not in wire_text(provider, after)
        assert "DEPLOY_BODY_A" not in wire_text(provider, after)
        kept = "\n".join(updates_in(provider, after))
        assert kept.count("Instructions removed:") == 1 and mentions_path(kept, skill)

        srv.script.extend(compact_turn(provider, refresh_context=True))
        send(client, sid, seen, "compact refresh")
        refreshed = srv.requests[-1]
        receipt = checkpoint_receipt(last_tool_result(provider, refreshed))
        assert receipt["status"] == "ok" and receipt.get("refreshed_context") is True
        assert updates_in(provider, refreshed) == []
        assert "RULE_A" in _first_item_text(provider, refreshed)
        assert "- deploy:" not in _first_item_text(provider, refreshed)
        assert user_event(root, "please /deploy now")["msg_id"] == uid
    finally:
        if client is not None:
            client.close()
        srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_identical_removals_on_one_anchor_leave_one_base_correction_after_drop(tmp_path, provider):
    """Delete, restore visible, hide and resume again on the same anchor; drop keeps one current removal notice."""
    srv = server_for(provider)
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, provider, srv)
        cwd = client.hub.cwd
        (cwd / "AGENTS.md").write_text("RULE_A\n", encoding="utf-8")
        skill = write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY_A")
        path = str(skill)
        srv.script.append(lambda body: reply(provider, "one"))
        send(client, sid, seen, "please /deploy now")

        shutil.rmtree(skill.parent)
        srv.script.append(lambda body: reply(provider, "two"))
        send(client, sid, seen, "second prompt")
        removed = "\n".join(updates_in(provider, srv.requests[-1]))
        assert removed.count("Instructions removed:") == 1
        requests_before = len(srv.requests)

        write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY_B")
        client, seen = reopen(tmp_path, client, sid, root, "DEPLOY_BODY_B", 1)
        skill.write_text(skill_markdown("deploy", "DEPLOY_DESC", "DEPLOY_BODY_B", disable=True),
                         encoding="utf-8")
        client, seen = reopen(tmp_path, client, sid, root, f"Instructions removed: {path}", 2)
        assert len(srv.requests) == requests_before

        srv.script.extend(compact_turn(provider, drop_skills=True))
        send(client, sid, seen, "compact drop")
        after = srv.requests[-1]
        receipt = checkpoint_receipt(last_tool_result(provider, after))
        assert receipt["status"] == "ok" and receipt.get("dropped_skills") == 1
        kept = "\n".join(updates_in(provider, after))
        assert kept.count(f"Instructions removed: {path}") == 1
        assert "DEPLOY_BODY_B" not in wire_text(provider, after)
        assert '<invoked_skill name="deploy"' not in wire_text(provider, after)

        srv.script.extend(compact_turn(provider, refresh_context=True))
        send(client, sid, seen, "compact refresh")
        refreshed = srv.requests[-1]
        receipt = checkpoint_receipt(last_tool_result(provider, refreshed))
        assert receipt["status"] == "ok" and receipt.get("refreshed_context") is True
        assert updates_in(provider, refreshed) == []
        assert "Instructions removed" not in wire_text(provider, refreshed)
        assert "RULE_A" in _first_item_text(provider, refreshed)
        assert "- deploy:" not in _first_item_text(provider, refreshed)
    finally:
        if client is not None:
            client.close()
        srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_refresh_keeps_hidden_body_correction_and_return_to_a_drops_it(tmp_path, provider):
    """Refresh without drop keeps the latest needed correction despite catalog removal; returning to A clears it."""
    srv = server_for(provider)
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, provider, srv)
        cwd = client.hub.cwd
        (cwd / "AGENTS.md").write_text("RULE_A\n", encoding="utf-8")
        skill = write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY_A")
        path = str(skill)
        srv.script.append(lambda body: reply(provider, "one"))
        send(client, sid, seen, "please /deploy now")

        shutil.rmtree(skill.parent)
        srv.script.append(lambda body: reply(provider, "two"))
        send(client, sid, seen, "second prompt")
        write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY_B")
        client, seen = reopen(tmp_path, client, sid, root, "DEPLOY_BODY_B", 1)
        skill.write_text(skill_markdown("deploy", "DEPLOY_DESC", "DEPLOY_BODY_B", disable=True),
                         encoding="utf-8")
        client, seen = reopen(tmp_path, client, sid, root, f"Instructions removed: {path}", 2)

        srv.script.extend(compact_turn(provider, refresh_context=True))
        send(client, sid, seen, "third prompt")
        refreshed = srv.requests[-1]
        receipt = checkpoint_receipt(last_tool_result(provider, refreshed))
        assert receipt["status"] == "ok" and receipt.get("refreshed_context") is True
        updates = updates_in(provider, refreshed)
        assert len(updates) == 1 and "DEPLOY_BODY_B" in updates[0] and "DEPLOY_DESC" in updates[0]
        assert "Instructions removed" not in updates[0]
        first_text = _first_item_text(provider, refreshed)
        assert "RULE_A" in first_text and "- deploy:" not in first_text
        assert '<invoked_skill name="deploy"' in wire_text(provider, refreshed)

        srv.script.extend(compact_turn(provider, refresh_context=True))
        send(client, sid, seen, "third repeat")
        repeated = srv.requests[-1]
        receipt = checkpoint_receipt(last_tool_result(provider, repeated))
        assert receipt["status"] == "ok" and receipt.get("refreshed_context") is True
        repeated_updates = updates_in(provider, repeated)
        assert len(repeated_updates) == 1 and "DEPLOY_BODY_B" in repeated_updates[0]
        assert wire_text(provider, repeated).count("DEPLOY_BODY_B") == 1
        assert _first_item_text(provider, repeated).count(OPEN_CONTEXT) == 1
        previous = copy.deepcopy(request_items(provider, repeated))

        skill.write_text(skill_markdown("deploy", "DEPLOY_DESC", "DEPLOY_BODY_A"), encoding="utf-8")
        srv.script.append(lambda body: reply(provider, "four"))
        send(client, sid, seen, "fourth prompt")
        returned = srv.requests[-1]
        assert request_items(provider, returned)[:len(previous)] == previous
        joined = "\n".join(updates_after(provider, returned, len(previous)))
        assert "DEPLOY_BODY_A" in joined and "DEPLOY_DESC" in joined and mentions_path(joined, skill)

        srv.script.extend(compact_turn(provider, refresh_context=True))
        send(client, sid, seen, "fifth prompt")
        final = srv.requests[-1]
        receipt = checkpoint_receipt(last_tool_result(provider, final))
        assert receipt["status"] == "ok" and receipt.get("refreshed_context") is True
        assert updates_in(provider, final) == []
        assert "DEPLOY_BODY_B" not in wire_text(provider, final)
        final_text = _first_item_text(provider, final)
        assert "- deploy: DEPLOY_DESC (" in final_text and final_text.count("DEPLOY_BODY_A") == 1
    finally:
        if client is not None:
            client.close()
        srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_own_write_then_external_restore_and_hide_projects_restored_body(tmp_path, provider):
    """An own write X, external delete, restored visible A and hidden body must project A, then notify A to X."""
    srv = server_for(provider)
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, provider, srv)
        cwd = client.hub.cwd
        (cwd / "AGENTS.md").write_text("RULE_A\n", encoding="utf-8")
        skill = write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY_A")
        relative = str(skill.relative_to(cwd))
        path = str(skill)
        srv.script.extend([
            tool_call(provider, "edit_file", 1, description="Own skill write", path=relative, edits=[
                {"old_text": "DEPLOY_BODY_A", "new_text": "DEPLOY_BODY_X"}]),
            lambda body: reply(provider, "one"),
        ])
        send(client, sid, seen, "please /deploy now")
        assert "DEPLOY_BODY_X" in skill.read_text(encoding="utf-8")

        shutil.rmtree(skill.parent)
        srv.script.append(lambda body: reply(provider, "two"))
        send(client, sid, seen, "second prompt")
        assert "\n".join(updates_in(provider, srv.requests[-1])).count("Instructions removed:") == 1

        write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY_A")
        client, seen = reopen(tmp_path, client, sid, root, "DEPLOY_BODY_A", 1)
        skill.write_text(skill_markdown("deploy", "DEPLOY_DESC", "DEPLOY_BODY_A", disable=True),
                         encoding="utf-8")
        client, seen = reopen(tmp_path, client, sid, root, f"Instructions removed: {path}", 2)

        srv.script.extend(compact_turn(provider, refresh_context=True))
        send(client, sid, seen, "third prompt")
        before_compact = srv.requests[-2]
        after_compact = srv.requests[-1]
        assert "DEPLOY_BODY_A" in "\n".join(updates_in(provider, before_compact))
        receipt = checkpoint_receipt(last_tool_result(provider, after_compact))
        assert receipt["status"] == "ok" and receipt.get("refreshed_context") is True
        assert updates_in(provider, after_compact) == []
        first_text = _first_item_text(provider, after_compact)
        assert "RULE_A" in first_text and "- deploy:" not in first_text
        assert '<invoked_skill name="deploy"' in wire_text(provider, after_compact)
        previous = copy.deepcopy(request_items(provider, after_compact))

        skill.write_text(skill_markdown("deploy", "DEPLOY_DESC", "DEPLOY_BODY_X", disable=True),
                         encoding="utf-8")
        srv.script.append(lambda body: reply(provider, "four"))
        send(client, sid, seen, "fourth prompt")
        hidden_edit = srv.requests[-1]
        assert request_items(provider, hidden_edit)[:len(previous)] == previous
        joined = "\n".join(updates_after(provider, hidden_edit, len(previous)))
        assert "DEPLOY_BODY_X" in joined and "DEPLOY_DESC" in joined
        assert joined.count("DEPLOY_BODY_X") == 1
    finally:
        if client is not None:
            client.close()
        srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_refresh_drops_discarded_correction_and_rewind_notifies_returned_body(tmp_path, provider):
    """After refresh keeps the latest B on its anchor, a rewind before the own B turn still reports external A."""
    srv = server_for(provider)
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, provider, srv)
        cwd = client.hub.cwd
        (cwd / "AGENTS.md").write_text("RULE_A\n", encoding="utf-8")
        skill = write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY_A")
        relative = str(skill.relative_to(cwd))
        srv.script.append(lambda body: reply(provider, "one"))
        send(client, sid, seen, "please /deploy now")
        write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY_B")
        srv.script.append(lambda body: reply(provider, "two"))
        send(client, sid, seen, "second prompt")
        write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY_A")
        srv.script.append(lambda body: reply(provider, "three"))
        send(client, sid, seen, "third prompt")

        srv.script.extend([
            tool_call(provider, "edit_file", 1, description="Own skill write", path=relative, edits=[
                {"old_text": "DEPLOY_BODY_A", "new_text": "DEPLOY_BODY_B"}]),
            lambda body: reply(provider, "four"),
        ])
        send(client, sid, seen, "fourth prompt")
        srv.script.extend(compact_turn(provider, refresh_context=True))
        send(client, sid, seen, "fifth prompt")
        after_compact = srv.requests[-1]
        receipt = checkpoint_receipt(last_tool_result(provider, after_compact))
        assert receipt["status"] == "ok" and receipt.get("refreshed_context") is True
        updates = updates_in(provider, after_compact)
        assert len(updates) == 1 and "DEPLOY_BODY_B" in updates[0]
        assert "DEPLOY_BODY_A" not in updates[0]
        assert "DEPLOY_BODY_A" in _first_item_text(provider, after_compact)

        status, body = client.request(f"/api/sessions/{sid}/rewind", {"n": 3, "what": "conversation"})
        assert status == 200 and body["conversation"] is True and body["text"] == "fourth prompt"
        write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY_A")
        srv.script.append(lambda body: reply(provider, "six"))
        send(client, sid, seen, "after rewind")
        replayed = srv.requests[-1]
        blocks = updates_in(provider, replayed)
        assert sum("DEPLOY_BODY_A" in block for block in blocks) == 1
        assert sum("DEPLOY_BODY_B" in block for block in blocks) == 1
        assert mentions_path("\n".join(blocks), skill)
    finally:
        if client is not None:
            client.close()
        srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_refresh_and_rewind_keep_own_write_baseline_for_next_request(tmp_path, provider):
    """R8: after refresh and rewind n=3 the baseline is the own B write, so external X is reported again."""
    srv = server_for(provider)
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, provider, srv)
        cwd = client.hub.cwd
        (cwd / "AGENTS.md").write_text("RULE_A\n", encoding="utf-8")
        skill = write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY_A")
        relative = str(skill.relative_to(cwd))
        srv.script.extend([
            tool_call(provider, "edit_file", 1, description="Own skill write", path=relative, edits=[
                {"old_text": "DEPLOY_BODY_A", "new_text": "DEPLOY_BODY_X"}]),
            lambda body: reply(provider, "one"),
        ])
        send(client, sid, seen, "please /deploy now")

        write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY_B")
        srv.script.append(lambda body: reply(provider, "two"))
        send(client, sid, seen, "second prompt")
        write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY_C")
        srv.script.extend([
            tool_call(provider, "edit_file", 1, description="Own skill write", path=relative, edits=[
                {"old_text": "DEPLOY_BODY_C", "new_text": "DEPLOY_BODY_B"}]),
            lambda body: reply(provider, "three"),
        ])
        send(client, sid, seen, "third prompt")
        write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY_X")
        srv.script.extend(compact_turn(provider, refresh_context=True, keep_recent_turns=4))
        send(client, sid, seen, "fourth prompt")
        after_compact = srv.requests[-1]
        receipt = checkpoint_receipt(last_tool_result(provider, after_compact))
        assert receipt["status"] == "ok" and receipt.get("refreshed_context") is True
        updates = updates_in(provider, after_compact)
        assert len(updates) == 1 and "DEPLOY_BODY_X" in updates[0]
        assert "DEPLOY_BODY_B" not in updates[0] and "DEPLOY_BODY_C" not in updates[0]
        assert mentions_path(updates[0], skill)

        status, body = client.request(f"/api/sessions/{sid}/rewind", {"n": 3, "what": "conversation"})
        assert status == 200 and body["conversation"] is True and body["text"] == "fourth prompt"
        srv.script.append(lambda body: reply(provider, "five"))
        send(client, sid, seen, "after rewind")
        replayed = srv.requests[-1]
        blocks = updates_in(provider, replayed)
        assert sum("DEPLOY_BODY_X" in block for block in blocks) == 1
        assert "DEPLOY_BODY_X" in "\n".join(blocks)
        assert '<invoked_skill name="deploy"' in wire_text(provider, replayed)
        assert "DEPLOY_BODY_A" in _first_item_text(provider, replayed)
    finally:
        if client is not None:
            client.close()
        srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_refresh_and_drop_together_and_refresh_before_drop_clear_notices(tmp_path, provider):
    """Explicit refresh+drop clears deletion at once; refresh then drop also leaves no removal notice."""
    srv = server_for(provider)
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, provider, srv)
        cwd = client.hub.cwd
        (cwd / "AGENTS.md").write_text("RULE_A\n", encoding="utf-8")
        skill = write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY_A")
        srv.script.append(lambda body: reply(provider, "one"))
        send(client, sid, seen, "please /deploy now")
        shutil.rmtree(skill.parent)
        srv.script.append(lambda body: reply(provider, "two"))
        send(client, sid, seen, "second prompt")
        assert "Instructions removed:" in "\n".join(updates_in(provider, srv.requests[-1]))

        srv.script.extend(compact_turn(provider, refresh_context=True, drop_skills=True))
        send(client, sid, seen, "compact both")
        together = srv.requests[-1]
        receipt = checkpoint_receipt(last_tool_result(provider, together))
        assert receipt["status"] == "ok" and receipt.get("refreshed_context") is True
        assert receipt.get("dropped_skills") == 1
        assert updates_in(provider, together) == []
        assert "Instructions removed" not in wire_text(provider, together)
        assert '<invoked_skill name="deploy"' not in wire_text(provider, together)
        assert "DEPLOY_BODY_A" not in wire_text(provider, together)
        first_text = _first_item_text(provider, together)
        assert "RULE_A" in first_text and "- deploy:" not in first_text

        write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY_B")
        srv.script.append(lambda body: reply(provider, "three"))
        send(client, sid, seen, "please /deploy again")
        invoked = srv.requests[-1]
        assert '<invoked_skill name="deploy"' in wire_text(provider, invoked)
        assert "DEPLOY_BODY_B" in wire_text(provider, invoked)
        shutil.rmtree(skill.parent)
        srv.script.append(lambda body: reply(provider, "four"))
        send(client, sid, seen, "third prompt")
        deleted = "\n".join(updates_in(provider, srv.requests[-1]))
        assert deleted.count("Instructions removed:") == 1 and mentions_path(deleted, skill)

        srv.script.extend(compact_turn(provider, refresh_context=True))
        send(client, sid, seen, "compact refresh")
        refreshed = srv.requests[-1]
        receipt = checkpoint_receipt(last_tool_result(provider, refreshed))
        assert receipt["status"] == "ok" and receipt.get("refreshed_context") is True
        assert '<invoked_skill name="deploy"' in wire_text(provider, refreshed)
        kept = "\n".join(updates_in(provider, refreshed))
        assert kept.count("Instructions removed:") == 1 and mentions_path(kept, skill)

        srv.script.extend(compact_turn(provider, drop_skills=True))
        send(client, sid, seen, "compact drop")
        final = srv.requests[-1]
        receipt = checkpoint_receipt(last_tool_result(provider, final))
        assert receipt["status"] == "ok" and receipt.get("dropped_skills") == 1
        assert updates_in(provider, final) == []
        assert "Instructions removed" not in wire_text(provider, final)
        assert '<invoked_skill name="deploy"' not in wire_text(provider, final)
        assert "DEPLOY_BODY_B" not in wire_text(provider, final)
        first_text = _first_item_text(provider, final)
        assert "RULE_A" in first_text and "- deploy:" not in first_text
    finally:
        if client is not None:
            client.close()
        srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_malformed_legacy_catalog_refuses_refresh_before_mutation(
        tmp_path, isolated_home, monkeypatch, provider):
    """A damaged catalog in a real legacy context refuses refresh without a second context or mutation."""
    srv = server_for(provider)
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, provider, srv)
        cwd = client.hub.cwd
        (cwd / "AGENTS.md").write_text("RULE_A\n", encoding="utf-8")
        write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY")
        srv.script.append(lambda body: reply(provider, "review answer"))
        send(client, sid, seen, "/review /deploy")
        client.close()
        client = None
        event = user_event(root, "/review /deploy")
        original = event["text"]
        corrupted = original.replace("</skills>", "</skillz>")
        assert corrupted != original and "</skillz>" in corrupted

        items = read_transcript(root)
        changed = None
        for item in items:
            if item.get("role") != "user":
                continue
            content = item.get("content")
            if isinstance(content, str) and content == original:
                item["content"] = corrupted
                changed = item
            elif isinstance(content, list):
                for part in content:
                    if (isinstance(part, dict) and part.get("type") in ("text", "input_text")
                            and part.get("text") == original):
                        part["text"] = corrupted
                        changed = item
                        break
            if changed is not None:
                break
        assert changed is not None
        write_transcript(root, items)
        path = root / "log" / "journal.jsonl"
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        for record in records:
            if record.get("kind") == "user" and record.get("msg_id") == event["msg_id"]:
                record["text"] = corrupted
        path.write_text("".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
                        encoding="utf-8")
        meta = read_meta(root)
        entry = next(entry for entry in meta["user_origins"]["entries"]
                     if entry.get("msg_id") == event["msg_id"])
        digest = textutil.user_digest(changed, provider)
        entry["original_digest"] = entry["active_digest"] = digest
        write_meta(root, meta)
        as_legacy_v1(root)

        before = copy.deepcopy(read_transcript(root))
        monkeypatch.chdir(cwd)
        srv.script.extend(compact_turn(provider, refresh_context=True))
        assert cli.main(["--resume", sid, "-p", "second prompt"]) == 0
        after = srv.requests[-1]
        receipt = checkpoint_receipt(last_tool_result(provider, after))
        assert receipt["status"] == "error"
        everything = "\n".join(request_texts(provider, after))
        assert everything.count(OPEN_CONTEXT) == 1 and "</skillz>" in everything
        assert updates_in(provider, after) == []
        assert read_transcript(root)[0] == before[0]
        assert user_event(root, "/review /deploy")["msg_id"] == event["msg_id"]
    finally:
        if client is not None:
            client.close()
        srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_hidden_skill_correction_survives_next_owner_refresh_and_rewind(tmp_path, provider):
    """After B2, owner C and refresh, rewind n=1 still reports the on-disk C body on the next request."""
    srv = server_for(provider)
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, provider, srv)
        cwd = client.hub.cwd
        (cwd / "AGENTS.md").write_text("RULE_A\n", encoding="utf-8")
        skill = write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY_A")
        path = str(skill)
        srv.script.append(lambda body: reply(provider, "one"))
        send(client, sid, seen, "please /deploy now")
        shutil.rmtree(skill.parent)
        srv.script.append(lambda body: reply(provider, "two"))
        send(client, sid, seen, "second prompt")
        assert "Instructions removed:" in "\n".join(updates_in(provider, srv.requests[-1]))

        write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY_B")
        client, seen = reopen(tmp_path, client, sid, root, "DEPLOY_BODY_B", 1)
        skill.write_text(skill_markdown("deploy", "DEPLOY_DESC", "DEPLOY_BODY_B", disable=True),
                         encoding="utf-8")
        client, seen = reopen(tmp_path, client, sid, root, f"Instructions removed: {path}", 2)

        write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY_C")
        srv.script.append(lambda body: reply(provider, "three"))
        send(client, sid, seen, "third prompt")
        owner_c = "\n".join(updates_in(provider, srv.requests[-1]))
        assert "DEPLOY_BODY_C" in owner_c and mentions_path(owner_c, skill)

        srv.script.extend(compact_turn(provider, refresh_context=True))
        send(client, sid, seen, "fourth prompt")
        after_compact = srv.requests[-1]
        receipt = checkpoint_receipt(last_tool_result(provider, after_compact))
        assert receipt["status"] == "ok" and receipt.get("refreshed_context") is True
        updates = updates_in(provider, after_compact)
        assert len(updates) == 1 and "DEPLOY_BODY_C" in updates[0]
        assert "DEPLOY_BODY_B" not in updates[0] and "DEPLOY_BODY_A" not in updates[0]
        assert mentions_path(updates[0], skill)

        status, body = client.request(f"/api/sessions/{sid}/rewind", {"n": 1, "what": "conversation"})
        assert status == 200 and body["conversation"] is True and body["text"] == "second prompt"
        srv.script.append(lambda body: reply(provider, "five"))
        send(client, sid, seen, "after rewind")
        replayed = srv.requests[-1]
        blocks = updates_in(provider, replayed)
        assert len(blocks) == 1 and "DEPLOY_BODY_C" in blocks[0]
        assert "DEPLOY_BODY_B" not in blocks[0] and mentions_path(blocks[0], skill)
        assert '<invoked_skill name="deploy"' in wire_text(provider, replayed)
    finally:
        if client is not None:
            client.close()
        srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_reinvoked_skill_after_drop_uses_current_body_without_duplicates(tmp_path, provider):
    """After drop_skills, invoking the skill again adds its current body once and refresh keeps both invocations."""
    srv = server_for(provider)
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, provider, srv)
        cwd = client.hub.cwd
        (cwd / "AGENTS.md").write_text("RULE_A\n", encoding="utf-8")
        write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY_A")
        srv.script.append(lambda body: reply(provider, "one"))
        send(client, sid, seen, "please /deploy now")
        srv.script.extend(compact_turn(provider, drop_skills=True))
        send(client, sid, seen, "drop skills")
        assert '<invoked_skill name="deploy"' not in wire_text(provider, srv.requests[-1])

        write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY_B")
        srv.script.append(lambda body: reply(provider, "two"))
        send(client, sid, seen, "again /deploy please")
        again = wire_text(provider, srv.requests[-1])
        assert again.count('<invoked_skill name="deploy"') == 1
        assert "DEPLOY_BODY_B" in again and "DEPLOY_BODY_A" not in again
        assert updates_in(provider, srv.requests[-1]) == []

        srv.script.extend(compact_turn(provider, refresh_context=True))
        send(client, sid, seen, "refresh after reinvoke")
        refreshed = srv.requests[-1]
        receipt = checkpoint_receipt(last_tool_result(provider, refreshed))
        assert receipt["status"] == "ok" and receipt.get("refreshed_context") is True
        assert updates_in(provider, refreshed) == []
        full = wire_text(provider, refreshed)
        assert full.count('<invoked_skill name="deploy"') == 1
        assert "DEPLOY_BODY_B" in full and "DEPLOY_BODY_A" not in full
    finally:
        if client is not None:
            client.close()
        srv.close()

@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
@pytest.mark.parametrize("corrupt", ["flag", "digest"])
def test_damaged_catalog_binding_refuses_refresh_before_mutation(
        tmp_path, isolated_home, monkeypatch, capsys, provider, corrupt):
    """A corrupted catalog binding refuses a resumed run with exit 2 and no history rewrite."""
    json_mode = (provider, corrupt) in {(RESPONSES, "digest"), (CHAT, "flag")}
    srv = server_for(provider)
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, provider, srv)
        cwd = client.hub.cwd
        (cwd / "AGENTS.md").write_text("RULE_A\n", encoding="utf-8")
        skill = write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY_A")
        srv.script.append(lambda body: reply(provider, "first"))
        send(client, sid, seen, "hello")
        srv.script.append(lambda body: reply(provider, "second"))
        send(client, sid, seen, "please /deploy now")
        assert '<invoked_skill name="deploy"' in wire_text(provider, srv.requests[-1])

        shutil.rmtree(skill.parent)
        srv.script.append(lambda body: reply(provider, "third"))
        send(client, sid, seen, "after delete")
        deleted = "\n".join(updates_in(provider, srv.requests[-1]))
        assert mentions_path(deleted, skill) and deleted.count("Instructions removed:") == 1
        client.close()
        client = None

        meta = read_meta(root)
        entry = next(entry for entry in meta["user_origins"]["entries"]
                     if entry.get("msg_id") == user_event(root, "after delete")["msg_id"])
        updates = entry.get("context_updates", {})
        binding = next(update for update in updates.values()
                       if isinstance(update, dict) and update.get("catalog") is True)
        assert binding["skill"] and binding["digest"] is None
        if corrupt == "flag":
            binding["catalog"] = False
        else:
            binding["digest"] = "a" * 64
        write_meta(root, meta)

        before = copy.deepcopy(read_transcript(root))
        journal = root / "log" / "journal.jsonl"
        journal_before = journal.read_bytes()
        requests_before = len(srv.requests)
        monkeypatch.chdir(cwd)
        srv.script.extend(compact_turn(provider, refresh_context=True))
        capsys.readouterr()
        argv = ["--resume", sid, "-p", "second prompt"]
        if json_mode:
            argv.append("--json")
        assert cli.main(argv) == 2
        captured = capsys.readouterr()
        assert captured.err.strip() and "Traceback" not in captured.err
        if json_mode:
            events = [json.loads(line) for line in captured.out.splitlines() if line.strip()]
            assert events and events[0]["type"] == "session"
            assert events[0]["schema"] == 1 and events[0]["id"] == sid and events[0]["resumed"] is True
            results = [event for event in events if event.get("type") == "result"]
            assert len(results) == 1 and events[-1] is results[0]
            assert results[0]["status"] == "error"
            assert isinstance(results[0]["summary"], str) and results[0]["summary"].strip()
        else:
            assert captured.out == ""
        assert len(srv.requests) == requests_before
        assert read_transcript(root) == before
        assert journal.read_bytes() == journal_before
        assert read_meta(root)["user_origins"] == meta["user_origins"]
        assert user_event(root, "after delete")["msg_id"] == entry["msg_id"]
        kept = "\n".join(item_text(item) for item in read_transcript(root))
        assert "RULE_A" in kept and mentions_path(kept, skill)
        assert '<invoked_skill name="deploy"' in kept
    finally:
        if client is not None:
            client.close()
        srv.close()