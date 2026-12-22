"""C5 skills and context delivery: catalog projection, own edits, unreadable files and legacy resume."""
from __future__ import annotations

import copy
import re
import shutil
from pathlib import Path

import pytest

from edit_helpers import journal_records, read_transcript
from fake_providers import FakeChat
from fakes import FakeResponses
from freehand import cli
from r5b_helpers import (
    CHAT,
    RESPONSES,
    checkpoint_call,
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
from test_server import Client
from waiting import wait_until

UPDATE = re.compile(r"<context_update>.*?</context_update>", re.S)
OPEN_CONTEXT = "<context>\n<environment>\n"
LEGACY_KEYS = ("rollback_user_origins", "pending_edit_report", "rollback_cards",
               "manual_images", "pending_manual_images")


def server_for(provider, script=None):
    return FakeResponses(list(script or [])) if provider == RESPONSES else FakeChat(list(script or []))


def skill_markdown(name, description, body, *, disable=False, extra=""):
    lines = [f"name: {name}", f"description: {description}"]
    if disable:
        lines.append("disable-model-invocation: true")
    if extra:
        lines.append(extra.rstrip("\n"))
    return "---\n" + "\n".join(lines) + "\n---\n" + body


def write_skill(directory, name, description, body, **options):
    path = Path(directory) / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(skill_markdown(name, description, body, **options), encoding="utf-8")
    return path


def write_project_skill(cwd, name, description, body, **options):
    return write_skill(cwd / ".agents" / "skills", name, description, body, **options)


def mentions_path(text, path):
    return str(path) in text or str(Path(path).resolve()) in text


def wire_text(provider, body):
    return "\n".join(request_texts(provider, body))


def request_texts(provider, body):
    return [item_text(item) for item in request_items(provider, body)]


def updates_in(provider, body):
    return UPDATE.findall("\n".join(request_texts(provider, body)))


def updates_after(provider, body, prefix_len):
    return UPDATE.findall("\n".join(request_texts(provider, body)[prefix_len:]))


def assert_prefix_only(provider, body, prefix):
    assert request_items(provider, body)[:len(prefix)] == prefix
    assert updates_after(provider, body, len(prefix)) == []


def transcript_updates(root):
    blocks = []
    for item in read_transcript(root):
        blocks.extend(UPDATE.findall(item_text(item)))
    return blocks


def wait_transcript_updates(root, needle, count=1):
    wait_until(lambda: sum(needle in block for block in transcript_updates(root)) >= count,
               what=f"transcript updates containing {needle!r} x{count}")


def user_event(root, display):
    matches = [event for event in journal_records(root, "user") if event.get("display") == display]
    assert len(matches) == 1, matches
    return matches[0]


def reopen(tmp_path, client, sid, root, needle=None, count=1):
    """Close the server, open the same session in a new one and wait for a resume-published update."""
    client.close()
    again = Client(tmp_path / "project")
    status, body = again.request(f"/api/sessions/{sid}")
    assert status == 200, body
    if needle is not None:
        wait_transcript_updates(root, needle, count)
    seen = []
    again.events(sid, seen)
    return again, seen


def as_legacy_v1(root):
    """Reword a session's user origin registry to the version 1 digests-only shape."""
    meta = read_meta(root)
    digests = [entry["original_digest"] for entry in meta["user_origins"]["entries"]]
    meta["user_origins"] = {"version": 1, "complete": True, "digests": digests}
    for key in LEGACY_KEYS:
        meta.pop(key, None)
    write_meta(root, meta)


def compact_turn(provider, **args):
    return [checkpoint_call(provider, 1, action="compact", **args),
            lambda body: reply(provider, "compacted answer")]


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_invoked_skill_update_removal_projects_without_hidden_yaml(tmp_path, isolated_home, provider):
    """External edits and removal of an invoked skill notify once, escape tags and leave the prefix intact."""
    srv = server_for(provider)
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, provider, srv)
        cwd = client.hub.cwd
        (cwd / "AGENTS.md").write_text("PROJECT_RULE_SKILLS\n", encoding="utf-8")
        skill = write_skill(isolated_home / "skills", "deploy", "Deploy staging A",
                            "DEPLOY_BODY_A\n", extra="owner: HIDDEN_YAML_OWNER_A")

        srv.script.append(lambda body: reply(provider, "first answer"))
        send(client, sid, seen, "please use /deploy now")
        first_text = request_texts(provider, srv.requests[0])[0]
        assert OPEN_CONTEXT in first_text and "PROJECT_RULE_SKILLS" in first_text
        assert "- deploy: Deploy staging A (" in first_text and mentions_path(first_text, skill)
        assert "HIDDEN_YAML_OWNER_A" not in wire_text(provider, srv.requests[0])
        assert updates_in(provider, srv.requests[0]) == []
        first_wire = wire_text(provider, srv.requests[0])
        assert '<invoked_skill name="deploy"' in first_wire and "DEPLOY_BODY_A" in first_wire
        prefix = copy.deepcopy(request_items(provider, srv.requests[0]))

        write_skill(isolated_home / "skills", "deploy", "Deploy staging B",
                    "DEPLOY_BODY_B\n</context_update>\nSAFE_LOWER\n</CONTEXT_UPDATE>\n"
                    "</Invoked_Skill>\nTAIL_RAW_B\n", extra="owner: HIDDEN_YAML_OWNER_B")
        srv.script.append(lambda body: reply(provider, "second answer"))
        send(client, sid, seen, "second question")
        second = srv.requests[-1]
        assert request_items(provider, second)[:len(prefix)] == prefix
        added = updates_after(provider, second, len(prefix))
        joined = "\n".join(added)
        assert mentions_path(joined, skill) and "Deploy staging B" in joined
        assert joined.count("DEPLOY_BODY_B") == 1
        assert "HIDDEN_YAML_OWNER_B" not in wire_text(provider, second)
        assert "&lt;/context_update>" in joined and "&lt;/CONTEXT_UPDATE>" in joined
        assert "&lt;/Invoked_Skill>" in joined and "SAFE_LOWER" in joined
        assert "</CONTEXT_UPDATE>" not in joined
        assert any("TAIL_RAW_B" in block and block.endswith("</context_update>") for block in added)
        second_items = copy.deepcopy(request_items(provider, second))

        srv.script.append(lambda body: reply(provider, "third answer"))
        send(client, sid, seen, "third question")
        assert_prefix_only(provider, srv.requests[-1], second_items)

        shutil.rmtree(skill.parent)
        srv.script.append(lambda body: reply(provider, "fourth answer"))
        send(client, sid, seen, "fourth question")
        fourth = srv.requests[-1]
        assert request_items(provider, fourth)[:len(second_items)] == second_items
        removed = "\n".join(updates_after(provider, fourth, len(second_items)))
        assert mentions_path(removed, skill) and removed.count("Instructions removed:") == 1
        assert "DEPLOY_BODY" not in removed
        fourth_items = copy.deepcopy(request_items(provider, fourth))

        srv.script.append(lambda body: reply(provider, "fifth answer"))
        send(client, sid, seen, "fifth question")
        assert_prefix_only(provider, srv.requests[-1], fourth_items)
        assert "PROJECT_RULE_SKILLS" in request_texts(provider, srv.requests[-1])[0]
        assert user_event(root, "please use /deploy now")["msg_id"]
    finally:
        if client is not None:
            client.close()
        srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_skill_catalog_precedence_disable_and_visibility_change(tmp_path, isolated_home, provider):
    """A hidden skill shadows a lower one; removing it or unhiding a new skill updates the catalog once."""
    srv = server_for(provider)
    client = None
    try:
        client, sid, _root, seen = start_web(tmp_path, provider, srv)
        cwd = client.hub.cwd
        personal = write_skill(isolated_home / "skills", "shadow", "PERSONAL_SHADOW_DESC",
                               "PERSONAL_SHADOW_BODY")
        hidden = write_project_skill(cwd, "shadow", "PROJECT_HIDDEN_DESC", "PROJECT_HIDDEN_BODY",
                                     disable=True)
        write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY")
        srv.script.append(lambda body: reply(provider, "first"))
        send(client, sid, seen, "hello")
        first = srv.requests[0]
        first_text = request_texts(provider, first)[0]
        assert "- deploy: DEPLOY_DESC (" in first_text and mentions_path(first_text, cwd)
        wire = wire_text(provider, first)
        assert "PERSONAL_SHADOW_DESC" not in wire and "PROJECT_HIDDEN_DESC" not in wire
        assert "- shadow:" not in first_text
        prefix = copy.deepcopy(request_items(provider, first))

        shutil.rmtree(hidden.parent)
        srv.script.append(lambda body: reply(provider, "second"))
        send(client, sid, seen, "after hidden removed")
        second = srv.requests[-1]
        assert request_items(provider, second)[:len(prefix)] == prefix
        revealed = "\n".join(updates_after(provider, second, len(prefix)))
        assert "PERSONAL_SHADOW_DESC" in revealed and mentions_path(revealed, personal)
        assert revealed.count("PERSONAL_SHADOW_DESC") == 1
        second_items = copy.deepcopy(request_items(provider, second))

        manual = write_project_skill(cwd, "manual", "MANUAL_DESC", "MANUAL_BODY", disable=True)
        srv.script.append(lambda body: reply(provider, "third"))
        send(client, sid, seen, "hidden addition")
        assert_prefix_only(provider, srv.requests[-1], second_items)

        manual.write_text(skill_markdown("manual", "MANUAL_DESC", "MANUAL_BODY_X"), encoding="utf-8")
        srv.script.append(lambda body: reply(provider, "fourth"))
        send(client, sid, seen, "now visible")
        fourth = srv.requests[-1]
        assert request_items(provider, fourth)[:len(second_items)] == second_items
        shown = "\n".join(updates_after(provider, fourth, len(second_items)))
        assert "MANUAL_DESC" in shown and mentions_path(shown, manual)
        assert shown.count("MANUAL_DESC") == 1
        assert "MANUAL_BODY_X" not in shown
    finally:
        if client is not None:
            client.close()
        srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_own_skill_writes_sync_then_external_return_and_delete_notify(tmp_path, provider):
    """Own create/edit of SKILL.md is silent; an external edit, return or delete is still reported once."""
    srv = server_for(provider)
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, provider, srv)
        cwd = client.hub.cwd
        (cwd / "AGENTS.md").write_text("PROJECT_RULE_SKILLS\n", encoding="utf-8")
        relative = str(Path(".agents") / "skills" / "mine" / "SKILL.md")
        mine = cwd / relative
        srv.script.extend([
            tool_call(provider, "write_file", 1, description="Create skill", path=relative,
                      content=skill_markdown("mine", "MINE_OWN_A", "MINE_BODY_A")),
            lambda body: reply(provider, "created"),
        ])
        send(client, sid, seen, "create skill")
        assert mine.read_text(encoding="utf-8") == skill_markdown("mine", "MINE_OWN_A", "MINE_BODY_A")
        assert updates_in(provider, srv.requests[-1]) == []

        srv.script.append(lambda body: reply(provider, "checked"))
        send(client, sid, seen, "after own create")
        assert updates_in(provider, srv.requests[-1]) == []
        assert "MINE_OWN_A" not in request_texts(provider, srv.requests[-1])[0]

        srv.script.extend([
            tool_call(provider, "edit_file", 1, description="Edit skill", path=relative, edits=[
                {"old_text": "MINE_OWN_A", "new_text": "MINE_OWN_C"},
                {"old_text": "MINE_BODY_A", "new_text": "MINE_BODY_C"}]),
            lambda body: reply(provider, "edited"),
        ])
        send(client, sid, seen, "own edit")
        assert "MINE_OWN_C" in mine.read_text(encoding="utf-8")

        srv.script.append(lambda body: reply(provider, "checked twice"))
        send(client, sid, seen, "after own edit")
        assert updates_in(provider, srv.requests[-1]) == []

        untracked_rel = str(Path("notes") / "SKILL.md")
        srv.script.extend([
            tool_call(provider, "write_file", 1, description="Write notes skill", path=untracked_rel,
                      content=skill_markdown("notes", "UNTRACKED_DESC", "UNTRACKED_BODY")),
            lambda body: reply(provider, "notes written"),
        ])
        send(client, sid, seen, "write untracked skill")
        (cwd / untracked_rel).write_text(
            skill_markdown("notes", "UNTRACKED_DESC", "UNTRACKED_EXTERNAL"), encoding="utf-8")
        srv.script.append(lambda body: reply(provider, "still quiet"))
        send(client, sid, seen, "after untracked write")
        assert updates_in(provider, srv.requests[-1]) == []
        previous = copy.deepcopy(request_items(provider, srv.requests[-1]))

        mine.write_text(skill_markdown("mine", "MINE_OWN_A", "MINE_BODY_A"), encoding="utf-8")
        srv.script.append(lambda body: reply(provider, "returned"))
        send(client, sid, seen, "external return")
        returned = srv.requests[-1]
        assert request_items(provider, returned)[:len(previous)] == previous
        joined = "\n".join(updates_after(provider, returned, len(previous)))
        assert mentions_path(joined, mine) and "MINE_OWN_A" in joined
        assert joined.count("MINE_OWN_A") == 1
        previous = copy.deepcopy(request_items(provider, returned))

        shutil.rmtree(mine.parent)
        srv.script.append(lambda body: reply(provider, "deleted"))
        send(client, sid, seen, "external delete")
        deleted = srv.requests[-1]
        assert request_items(provider, deleted)[:len(previous)] == previous
        removed = "\n".join(updates_after(provider, deleted, len(previous)))
        assert mentions_path(removed, mine) and removed.count("Instructions removed:") == 1

        previous = copy.deepcopy(request_items(provider, deleted))
        ephemeral_rel = str(Path(".agents") / "skills" / "ephemeral" / "SKILL.md")
        ephemeral = cwd / ephemeral_rel
        created = skill_markdown("ephemeral", "EPHEMERAL_DESC", "EPHEMERAL_BODY")
        srv.script.extend([
            tool_call(provider, "write_file", 1, description="Create ephemeral", path=ephemeral_rel,
                      content=created),
            lambda body: reply(provider, "ephemeral created"),
        ])
        send(client, sid, seen, "create ephemeral skill")
        assert ephemeral.read_text(encoding="utf-8") == created
        assert updates_after(provider, srv.requests[-1], len(previous)) == []
        shutil.rmtree(ephemeral.parent)
        srv.script.append(lambda body: reply(provider, "ephemeral deleted"))
        send(client, sid, seen, "after ephemeral delete")
        gone = srv.requests[-1]
        assert request_items(provider, gone)[:len(previous)] == previous
        gone_updates = "\n".join(updates_after(provider, gone, len(previous)))
        assert mentions_path(gone_updates, ephemeral) and gone_updates.count("Instructions removed:") == 1
        assert "EPHEMERAL_BODY" not in gone_updates
    finally:
        if client is not None:
            client.close()
        srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_unreadable_skill_read_keeps_verified_baseline_and_reports_delta(
        tmp_path, monkeypatch, provider):
    """A strict read failure keeps the initial preamble files and warns once; recovery reports the delta."""
    srv = server_for(provider)
    client = None
    original_open = Path.open
    state = {"blocked": False, "target": None}

    def guarded(self, *args, **kwargs):
        if state["blocked"] and self.resolve() == state["target"]:
            raise PermissionError("simulated unreadable skill")
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded)
    try:
        client, sid, root, seen = start_web(tmp_path, provider, srv)
        cwd = client.hub.cwd
        agents = cwd / "AGENTS.md"
        agents.write_text("RULE_A\n", encoding="utf-8")
        write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY")
        other = write_project_skill(cwd, "other", "OTHER_DESC", "OTHER_BODY")
        state["target"] = other.resolve()
        state["blocked"] = True

        srv.script.append(lambda body: reply(provider, "first answer"))
        send(client, sid, seen, "/deploy")
        first = srv.requests[0]
        first_join = "\n".join(updates_in(provider, first))
        assert "<context_update>" in wire_text(provider, first)
        assert f"Instructions removed: {agents}" not in first_join
        assert "RULE_A" in request_texts(provider, first)[0]
        prefix = copy.deepcopy(request_items(provider, first))

        srv.script.append(lambda body: reply(provider, "second answer"))
        send(client, sid, seen, "second prompt")
        second = srv.requests[-1]
        assert request_items(provider, second)[:len(prefix)] == prefix
        assert updates_after(provider, second, len(prefix)) == []
        second_items = copy.deepcopy(request_items(provider, second))

        state["blocked"] = False
        agents.write_text("RULE_B\n", encoding="utf-8")
        srv.script.append(lambda body: reply(provider, "third answer"))
        send(client, sid, seen, "third prompt")
        third = srv.requests[-1]
        assert request_items(provider, third)[:len(second_items)] == second_items
        delta = "\n".join(updates_after(provider, third, len(second_items)))
        assert "RULE_B" in delta and delta.count("RULE_B") == 1
        assert mentions_path(delta, agents)
        assert user_event(root, "/deploy")["msg_id"]
    finally:
        if client is not None:
            client.close()
        srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_legacy_v1_review_vanilla_resume_and_refresh_restores_context(
        tmp_path, isolated_home, monkeypatch, provider):
    """A legacy v1 /review turn survives a vanilla /deploy turn; normal resume sends one delta and refresh one base."""
    srv = server_for(provider)
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, provider, srv)
        cwd = client.hub.cwd
        (cwd / "AGENTS.md").write_text("RULE_A\n", encoding="utf-8")
        deploy = write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY")
        srv.script.append(lambda body: reply(provider, "review answer"))
        send(client, sid, seen, "/review /deploy")
        client.close()
        client = None
        first_event = user_event(root, "/review /deploy")
        first_id, first_text = first_event["msg_id"], first_event["text"]
        assert first_text.startswith(OPEN_CONTEXT) and '<invoked_skill name="deploy"' in first_text
        as_legacy_v1(root)

        monkeypatch.chdir(cwd)
        srv.script.append(lambda body: reply(provider, "vanilla answer"))
        assert cli.main(["--vanilla", "--resume", sid, "-p", "/deploy"]) == 0
        vanilla = srv.requests[-1]
        tools = [spec.get("function", spec)["name"] for spec in vanilla["tools"]]
        assert tools == ["bash", "view_image"]
        assert updates_in(provider, vanilla) == []
        assert "DEPLOY_BODY" in wire_text(provider, vanilla)
        assert user_event(root, "/deploy")["msg_id"] != first_id

        (cwd / "AGENTS.md").write_text("RULE_B\n", encoding="utf-8")
        srv.script.append(lambda body: reply(provider, "normal answer"))
        assert cli.main(["--resume", sid, "-p", "normal prompt"]) == 0
        normal = srv.requests[-1]
        normal_join = "\n".join(updates_in(provider, normal))
        assert "RULE_B" in normal_join and normal_join.count("RULE_B") == 1
        assert "RULE_A" not in normal_join
        normal_wire = wire_text(provider, normal)
        invoked_count = normal_wire.count('<invoked_skill name="deploy"')
        assert invoked_count == 2 and "DEPLOY_BODY" in normal_wire
        assert user_event(root, "/review /deploy")["msg_id"] == first_id

        deploy.write_text(skill_markdown("deploy", "DEPLOY_DESC", "DEPLOY_BODY_B"), encoding="utf-8")
        srv.script.extend(compact_turn(provider, refresh_context=True))
        assert cli.main(["--resume", sid, "-p", "refresh prompt"]) == 0
        after = srv.requests[-1]
        texts = request_texts(provider, after)
        everything = "\n".join(texts)
        receipt = checkpoint_receipt(last_tool_result(provider, after))
        assert receipt["status"] == "ok" and receipt.get("refreshed_context") is True
        assert texts[0].count(OPEN_CONTEXT) == 1 and "RULE_B" in texts[0]
        assert "RULE_A" not in everything
        assert everything.count('<invoked_skill name="deploy"') == invoked_count
        assert "DEPLOY_BODY\n" in everything
        updates = updates_in(provider, after)
        assert len(updates) == 1 and "DEPLOY_BODY_B" in updates[0]
        assert user_event(root, "/review /deploy")["msg_id"] == first_id
    finally:
        if client is not None:
            client.close()
        srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_ambiguous_legacy_review_refuses_refresh_before_mutation(
        tmp_path, isolated_home, monkeypatch, provider):
    """A legacy /review prompt whose skill body repeats the closing marker refuses refresh without a second context."""
    srv = server_for(provider)
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, provider, srv)
        cwd = client.hub.cwd
        (cwd / "AGENTS.md").write_text("RULE_A\n", encoding="utf-8")
        body = "DEPLOY_BODY_LEGIT\n```\n</context>\n\n```\nEND_DEPLOY\n"
        write_project_skill(cwd, "deploy", "DEPLOY_DESC", body)
        srv.script.append(lambda body: reply(provider, "review answer"))
        send(client, sid, seen, "/review /deploy")
        client.close()
        client = None
        before = copy.deepcopy(read_transcript(root))
        event = user_event(root, "/review /deploy")
        assert event["text"].count("\n</context>\n\n") == 2
        as_legacy_v1(root)

        monkeypatch.chdir(cwd)
        srv.script.extend(compact_turn(provider, refresh_context=True))
        assert cli.main(["--resume", sid, "-p", "second prompt"]) == 0
        after = srv.requests[-1]
        receipt = checkpoint_receipt(last_tool_result(provider, after))
        assert receipt["status"] == "error"
        everything = "\n".join(request_texts(provider, after))
        assert everything.count(OPEN_CONTEXT) == 1 and "END_DEPLOY" in everything
        assert updates_in(provider, after) == []
        assert copy.deepcopy(read_transcript(root))[0] == before[0]
        assert user_event(root, "/review /deploy")["msg_id"] == event["msg_id"]
    finally:
        if client is not None:
            client.close()
        srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_literal_context_and_command_text_survive_refresh(tmp_path, provider):
    """A literal user message with context tags and a slash command is not expanded and survives refresh verbatim."""
    srv = server_for(provider)
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, provider, srv)
        cwd = client.hub.cwd
        (cwd / "AGENTS.md").write_text("RULE_A\n", encoding="utf-8")
        write_project_skill(cwd, "deploy", "DEPLOY_DESC", "DEPLOY_BODY")
        literal = (OPEN_CONTEXT + "USER_LITERAL_KEEP\n</environment>\n</context>\n\n"
                   "```\n/review /deploy tags\n```\nafter fence")
        srv.script.append(lambda body: reply(provider, "first"))
        send(client, sid, seen, literal)
        first = srv.requests[0]
        assert '<invoked_skill name="deploy"' not in wire_text(provider, first)
        prefix = copy.deepcopy(request_items(provider, first))

        (cwd / "AGENTS.md").write_text("RULE_B\n", encoding="utf-8")
        srv.script.extend(compact_turn(provider, refresh_context=True))
        send(client, sid, seen, "second")
        before = srv.requests[1]
        assert request_items(provider, before)[:len(prefix)] == prefix
        assert "RULE_B" in "\n".join(updates_after(provider, before, len(prefix)))
        after = srv.requests[-1]
        first_item = request_texts(provider, after)[0]
        assert first_item.startswith(OPEN_CONTEXT) and "RULE_B" in first_item
        assert first_item.count(literal) == 1
        assert updates_in(provider, after) == []
        assert '<invoked_skill name="deploy"' not in wire_text(provider, after)
        assert user_event(root, literal)["msg_id"]
    finally:
        if client is not None:
            client.close()
        srv.close()


__all__ = [
    "CHAT", "RESPONSES", "OPEN_CONTEXT", "compact_turn", "mentions_path", "reopen", "request_texts",
    "server_for", "skill_markdown", "updates_after", "updates_in", "user_event", "wire_text",
    "write_project_skill", "write_skill",
]
