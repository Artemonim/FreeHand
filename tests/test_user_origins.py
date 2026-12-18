"""Original-user tracking across providers, wrappers, switching, legacy state and view_image."""
from __future__ import annotations

import copy
import json

import pytest

from edit_helpers import (decoded_image_bytes, edit_transcript, expected_edit_estimate, image_data_url,
                          image_blocks, journal_records, make_png, read_transcript, request_notes, user_item)
from fake_providers import FakeAnthropic, FakeChat, text
from fakes import FakeResponses, call, make_session, meta, say
from freehand.runtime import compaction, copilot as runtime_copilot, providers
from freehand.runtime.agent import Agent

RESPONSES, ANTHROPIC, CHAT, COPILOT = (
    providers.RESPONSES, providers.ANTHROPIC, providers.CHAT, providers.COPILOT)


def anthropic_session(tmp_path, url, monkeypatch, **config):
    monkeypatch.setenv("FH_ANTHROPIC_KEY", "test-key")
    return make_session(tmp_path, url, provider="anthropic", model="claude-opus-5-5",
                        api_key_env="FH_ANTHROPIC_KEY", **config)


def report_text(request, provider):
    return "\n".join(request_notes(request, provider))


def user_texts(items):
    out = []
    for item in items:
        if item.get("type") == "message" and item.get("role") == "user":
            out.append("".join(part.get("text", "") for part in item.get("content", [])
                               if isinstance(part, dict) and part.get("type") in ("input_text", "text", "output_text")))
        elif item.get("role") == "user" and isinstance(item.get("content"), str):
            out.append(item["content"])
    return out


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


def test_duplicate_originals_are_tracked_by_multiplicity_without_auto_restore(tmp_path):
    srv = FakeResponses([[say("one")], [say("two")], [say("three")], [say("four")]])
    try:
        h = make_session(tmp_path, srv.url)
        agent = Agent(h)
        agent.start()
        assert agent.submit("same") == ("replied", "one")
        assert agent.submit("same") == ("replied", "two")
        origins = meta(h)["user_origins"]
        assert origins["version"] == 1 and origins["complete"] is True
        assert len(origins["digests"]) == 2 and origins["digests"][0] == origins["digests"][1]

        def remove_one(items):
            for index, item in enumerate(items):
                if (item.get("role") == "user" and item.get("type") == "message"
                        and user_texts([item]) == ["same"]):
                    del items[index]
                    return
            raise AssertionError("no matching user message")

        edit_transcript(h, remove_one)
        agent.load_transcript_if_edited(when="between turns")
        assert agent.run_turn(interactive=True) == ("replied", "three")
        report = report_text(srv.requests[2], RESPONSES)
        assert "WARNING: 1 of 2 tracked original user messages are missing or changed" in report
        assert "Original user messages: preserved" not in report
        assert user_texts(read_transcript(h)).count("same") == 1
        assert len(meta(h)["user_origins"]["digests"]) == 2
        first_edit = journal_records(h, "transcript_edit")[-1]
        assert (first_edit["original_users_tracked"], first_edit["original_users_present"],
                first_edit["original_users_missing"]) == (2, 1, 1)

        edit_transcript(h, lambda items: [
            item for item in items
            if not (item.get("role") == "user" and user_texts([item]) == ["same"])])
        agent.load_transcript_if_edited(when="between turns")
        assert agent.run_turn(interactive=True) == ("replied", "four")
        report = report_text(srv.requests[3], RESPONSES)
        assert "WARNING: 2 of 2 tracked original user messages are missing or changed" in report
        assert "Original user messages: preserved" not in report
        assert "same" not in user_texts(read_transcript(h))
        assert len(meta(h)["user_origins"]["digests"]) == 2
        second_edit = journal_records(h, "transcript_edit")[-1]
        assert (second_edit["original_users_tracked"], second_edit["original_users_present"],
                second_edit["original_users_missing"]) == (2, 0, 2)
    finally:
        srv.close()


def test_modifying_the_initial_context_message_warns(tmp_path):
    context = "<context>\n<environment>\ncwd: nowhere\n</environment>\n</context>\n\nhello task"
    srv = FakeResponses([[say("one")], [say("two")]])
    try:
        h = make_session(tmp_path, srv.url)
        agent = Agent(h)
        agent.start()
        assert agent.submit(context) == ("replied", "one")

        def edit_context(items):
            for item in items:
                if item.get("role") == "user" and item.get("type") == "message":
                    item["content"][0]["text"] = context.replace("hello task", "changed task")
                    return
            raise AssertionError("no context message")

        edit_transcript(h, edit_context)
        agent.load_transcript_if_edited(when="between turns")
        assert agent.run_turn(interactive=True) == ("replied", "two")
    finally:
        srv.close()
    report = report_text(srv.requests[1], RESPONSES)
    assert "WARNING: 1 of 1 tracked original user messages are missing or changed" in report
    assert "Original user messages: preserved" not in report
    event = journal_records(h, "transcript_edit")[-1]
    assert (event["original_users_tracked"], event["original_users_missing"]) == (1, 1)


def test_fake_user_summary_is_not_registered_or_preserved_as_original(tmp_path):
    summary = compaction.PREFIX + "fake summary of earlier words" + compaction.SUFFIX
    srv = FakeResponses([[say("one")], [say("two")], [say("three")]])
    try:
        h = make_session(tmp_path, srv.url)
        agent = Agent(h)
        agent.start()
        assert agent.submit("real original") == ("replied", "one")

        def replace_with_summary(items):
            for item in items:
                if item.get("role") == "user" and item.get("type") == "message":
                    item["content"] = [{"type": "input_text", "text": summary}]
                    return
            raise AssertionError("no original user item")

        edit_transcript(h, replace_with_summary)
        agent.load_transcript_if_edited(when="between turns")
        assert agent.run_turn(interactive=True) == ("replied", "two")
        report = report_text(srv.requests[1], RESPONSES)
        assert "WARNING: 1 of 1 tracked original user messages are missing or changed" in report
        assert "Original user messages: preserved" not in report
        assert len(meta(h)["user_origins"]["digests"]) == 1

        edit_transcript(h, lambda items: [
            item for item in items
            if not (item.get("role") == "user" and item.get("type") == "message"
                    and user_texts([item]) == [summary])])
        agent.load_transcript_if_edited(when="between turns")
        assert agent.run_turn(interactive=True) == ("replied", "three")
        report = report_text(srv.requests[2], RESPONSES)
        assert "WARNING: 1 of 1 tracked original user messages are missing or changed" in report
        assert "2 of 2" not in report and "Original user messages: preserved" not in report
        assert summary not in json.dumps(srv.requests[2]["input"], ensure_ascii=False)
        assert len(meta(h)["user_origins"]["digests"]) == 1
    finally:
        srv.close()


def test_view_image_message_is_never_registered_as_an_original_user_message(tmp_path):
    png = make_png(2, 3)
    srv = FakeResponses([[call("view_image", 1, path="img.png")], [say("seen")], [say("after")]])
    try:
        h = make_session(tmp_path, srv.url)
        (tmp_path / "work" / "img.png").write_bytes(png)
        agent = Agent(h)
        agent.start()
        assert agent.submit("look") == ("replied", "seen")
        assert len(meta(h)["user_origins"]["digests"]) == 1
        image_messages = [item for item in read_transcript(h) if item.get("role") == "user"
                          and any(part.get("type") == "input_image" for part in item.get("content", [])
                                  if isinstance(part, dict))]
        assert image_messages, "view_image must still add its image message"
        edit_transcript(h, bump_assistant)
        agent.load_transcript_if_edited(when="between turns")
        assert agent.run_turn(interactive=True) == ("replied", "after")
    finally:
        srv.close()
    report = report_text(srv.requests[-1], RESPONSES)
    assert "Original user messages: preserved (1/1)" in report
    assert "WARNING:" not in report
    event = journal_records(h, "transcript_edit")[-1]
    assert event["original_users_tracked"] == 1 and event["original_users_missing"] == 0


def _session_for_provider(root, monkeypatch, provider, script):
    if provider == RESPONSES:
        server = FakeResponses(script)
        return server, make_session(root, server.url)
    if provider == ANTHROPIC:
        server = FakeAnthropic(script)
        return server, anthropic_session(root, server.url, monkeypatch)
    server = FakeChat(script)
    return server, make_session(root, server.url, provider="openai-chat", model="deepseek-v4-pro", auth="none")


def _provider_script(provider, first, second):
    if provider == RESPONSES:
        return [[say(first)], [say(second)]]
    if provider == ANTHROPIC:
        return [[text(first)], [text(second)]]
    return [{"content": first}, {"content": second}]


@pytest.mark.parametrize("case", [
    "responses-inline", "anthropic-base64", "chat-native", "chat-nested", "chat-bare", "chat-output-text",
])
def test_equivalent_provider_and_wrapper_shapes_keep_originals_preserved(tmp_path, monkeypatch, case):
    png = make_png(4, 6, b"wrapper")
    provider = {
        "responses-inline": RESPONSES,
        "anthropic-base64": ANTHROPIC,
        "chat-native": CHAT,
        "chat-nested": CHAT,
        "chat-bare": CHAT,
        "chat-output-text": CHAT,
    }[case]
    srv, h = _session_for_provider(tmp_path, monkeypatch, provider, _provider_script(provider, "one", "two"))
    try:
        agent = Agent(h)
        agent.start()
        if case == "chat-output-text":
            assert agent.submit("hello") == ("replied", "one")

            def rewrite(items):
                for index, item in enumerate(items):
                    if item.get("role") == "user" and isinstance(item.get("content"), str):
                        items[index] = {"role": "user", "content": [{"type": "output_text", "text": "hello"}]}
                        return
                raise AssertionError("no string user message")
        else:
            image_part = {"type": "input_image", "image_url": image_data_url(png)}
            assert agent.submit("look", images=[image_part]) == ("replied", "one")

            def rewrite(items):
                if case in ("chat-nested", "chat-bare"):
                    for item in items:
                        if item.get("role") != "user" or not isinstance(item.get("content"), list):
                            continue
                        for index, block in enumerate(item["content"]):
                            if isinstance(block, dict) and block.get("type") == "image_url":
                                wrapper = block["image_url"]
                                url = wrapper.get("url") if isinstance(wrapper, dict) else wrapper
                                if case == "chat-nested":
                                    block = {"type": "image_url", "image_url": {
                                        "type": "image_url", "image_url": {"url": url}}}
                                else:
                                    block = {"type": "image_url", "image_url": url}
                                item["content"][index] = block
                                return
                    raise AssertionError("no image block")
                bump_assistant(items)

        edited = edit_transcript(h, rewrite)
        agent.load_transcript_if_edited(when="between turns")
        assert agent.run_turn(interactive=True) == ("replied", "two")
    finally:
        srv.close()

    request = srv.requests[1]
    report = report_text(request, provider)
    assert "Original user messages: preserved (1/1)" in report
    assert "WARNING:" not in report and "missing or changed" not in report
    if case == "chat-output-text":
        assert "hello" in json.dumps(request["messages"])
    else:
        assert png in decoded_image_bytes(image_blocks(request, provider))
    event = journal_records(h, "transcript_edit")[0]
    assert event["added_images"] == [] and event["chars_after"] > 0
    assert (event["original_users_tracked"], event["original_users_present"],
            event["original_users_missing"], event["original_users_complete"]) == (1, 1, 0, True)
    assert event["items_after"] == len(edited)


@pytest.mark.parametrize("source,dest", [
    (RESPONSES, ANTHROPIC), (ANTHROPIC, RESPONSES), (RESPONSES, CHAT), (CHAT, RESPONSES),
], ids=["responses-to-anthropic", "anthropic-to-responses", "responses-to-chat", "chat-to-responses"])
def test_switch_api_reuses_registry_and_inline_image_bytes_stay_preserved(
        tmp_path, monkeypatch, source, dest):
    monkeypatch.setenv("FH_ANTHROPIC_KEY", "test-key")
    png = make_png(2, 4, b"switch")
    source_srv, h = _session_for_provider(
        tmp_path / "source", monkeypatch, source, _provider_script(source, "one", "two")[:1])
    dest_srv, _ = _session_for_provider(
        tmp_path / "dest", monkeypatch, dest, _provider_script(dest, "two", "two")[:1])
    try:
        agent = Agent(h)
        agent.start()
        image_part = {"type": "input_image", "image_url": image_data_url(png)}
        assert agent.submit("look", images=[image_part]) == ("replied", "one")
        before = copy.deepcopy(agent.meta["user_origins"])
        assert len(before["digests"]) == 1 and before["complete"] is True
        settings = {"api_base": dest_srv.url, "api_key_env": None, "auth": "none"}
        if dest == ANTHROPIC:
            settings = {"api_base": dest_srv.url, "api_key_env": "FH_ANTHROPIC_KEY", "auth": "api_key"}
        agent.switch_api("test-model", dest, **settings)
        assert agent.provider.name == dest
        assert agent.meta["user_origins"] == before
        edit_transcript(h, bump_assistant)
        assert agent.submit("after switch") == ("replied", "two")
    finally:
        source_srv.close()
        dest_srv.close()

    request = dest_srv.requests[0]
    report = report_text(request, dest)
    assert "Original user messages: preserved (2/2)" in report
    assert "WARNING:" not in report and "missing or changed" not in report
    assert png in decoded_image_bytes(image_blocks(request, dest))


@pytest.mark.parametrize("remote", ["https://example.invalid/pic.png", "/tmp/local-pic.png"],
                         ids=["remote-url", "local-path"])
def test_switch_api_warns_when_a_non_inline_image_cannot_be_carried(tmp_path, monkeypatch, remote):
    chat_script = [{"content": "one"}]
    source_srv = FakeChat(chat_script)
    dest_srv = FakeAnthropic([[text("two")]])
    try:
        h = make_session(tmp_path, source_srv.url, provider="openai-chat", model="deepseek-v4-pro",
                         auth="none")
        agent = Agent(h)
        agent.start()
        assert agent.submit("look", images=[{"type": "input_image", "image_url": remote}]) == ("replied", "one")
        before = copy.deepcopy(agent.meta["user_origins"])
        monkeypatch.setenv("FH_ANTHROPIC_KEY", "test-key")
        agent.switch_api("claude-opus-5-5", ANTHROPIC, api_base=dest_srv.url,
                         api_key_env="FH_ANTHROPIC_KEY", auth="api_key")
        assert agent.meta["user_origins"] == before
        edit_transcript(h, bump_assistant)
        assert agent.submit("after switch") == ("replied", "two")
    finally:
        source_srv.close()
        dest_srv.close()

    request = dest_srv.requests[0]
    report = report_text(request, ANTHROPIC)
    assert "WARNING: 1 of 2 tracked original user messages are missing or changed" in report
    assert "Original user messages: preserved" not in report
    assert image_blocks(request, ANTHROPIC) == []
    assert remote not in json.dumps(request["messages"])
    event = journal_records(h, "transcript_edit")[0]
    assert (event["original_users_tracked"], event["original_users_present"],
            event["original_users_missing"], event["original_users_complete"]) == (1, 0, 1, True)
    assert event["added_images"] == []


@pytest.mark.parametrize("source,dest,text,has_image", [
    (RESPONSES, ANTHROPIC, "text only", False),
    (ANTHROPIC, RESPONSES, "", True),
    (CHAT, RESPONSES, "", True),
    (RESPONSES, CHAT, "text only", False),
], ids=["responses-text-to-anthropic", "anthropic-image-to-responses", "chat-image-to-responses",
        "responses-text-to-chat"])
def test_switch_api_text_only_and_image_only_payloads_stay_preserved(
        tmp_path, monkeypatch, source, dest, text, has_image):
    monkeypatch.setenv("FH_ANTHROPIC_KEY", "test-key")
    png = make_png(2, 4, b"payload")
    source_srv, h = _session_for_provider(
        tmp_path / "source", monkeypatch, source, _provider_script(source, "one", "one")[:1])
    dest_srv, _ = _session_for_provider(
        tmp_path / "dest", monkeypatch, dest, _provider_script(dest, "two", "two")[:1])
    try:
        agent = Agent(h)
        agent.start()
        images = [{"type": "input_image", "image_url": image_data_url(png)}] if has_image else None
        assert agent.submit(text, images=images) == ("replied", "one")
        before = copy.deepcopy(agent.meta["user_origins"])
        settings = {"api_base": dest_srv.url, "api_key_env": None, "auth": "none"}
        if dest == ANTHROPIC:
            settings = {"api_base": dest_srv.url, "api_key_env": "FH_ANTHROPIC_KEY", "auth": "api_key"}
        agent.switch_api("test-model", dest, **settings)
        assert agent.meta["user_origins"] == before
        edit_transcript(h, bump_assistant)
        assert agent.submit("after switch") == ("replied", "two")
    finally:
        source_srv.close()
        dest_srv.close()

    request = dest_srv.requests[0]
    report = report_text(request, dest)
    assert "Original user messages: preserved (2/2)" in report
    assert "WARNING:" not in report and "missing or changed" not in report
    if has_image:
        assert png in decoded_image_bytes(image_blocks(request, dest))
    else:
        assert "text only" in json.dumps(request)


def test_switch_api_copilot_inline_image_keeps_origin_preserved(tmp_path, monkeypatch):
    png = make_png(3, 4, b"copilot-switch")
    sent = []

    class Bridge:
        def request(self, operation, data, **kwargs):
            sent.append(copy.deepcopy(data))
            return {"output": {"role": "assistant", "content": "ok"},
                    "usage": {"input_tokens": 100, "output_tokens": 5}, "status": "completed"}

        def close(self):
            pass

    monkeypatch.setattr(runtime_copilot, "Bridge", Bridge)
    dest_srv = FakeResponses([[say("two")]])
    try:
        h = make_session(tmp_path / "source", providers.Copilot.api_base, provider="copilot", model="test")
        agent = Agent(h)
        agent.start()
        image_part = {"type": "input_image", "image_url": image_data_url(png)}
        assert agent.submit("look", images=[image_part]) == ("replied", "ok")
        before = copy.deepcopy(agent.meta["user_origins"])
        agent.switch_api("fake", RESPONSES, api_base=dest_srv.url, api_key_env=None, auth="none")
        assert agent.provider.name == RESPONSES
        assert agent.meta["user_origins"] == before
        edit_transcript(h, bump_assistant)
        assert agent.submit("after switch") == ("replied", "two")
    finally:
        dest_srv.close()

    request = dest_srv.requests[0]
    report = report_text(request, RESPONSES)
    assert "Original user messages: preserved (2/2)" in report
    assert "WARNING:" not in report and "missing or changed" not in report
    assert png in decoded_image_bytes(image_blocks(request, RESPONSES))


def test_copilot_inline_images_are_preserved_and_remote_path_edits_are_unconfirmed(tmp_path, monkeypatch):
    png_a, png_b = make_png(2, 3, b"cpa"), make_png(3, 5, b"cpb")
    sent = []

    class Bridge:
        def request(self, operation, data, **kwargs):
            sent.append(copy.deepcopy(data))
            return {"output": {"role": "assistant", "content": "ok"},
                    "usage": {"input_tokens": 100, "output_tokens": 5}, "status": "completed"}

        def close(self):
            pass

    monkeypatch.setattr(runtime_copilot, "Bridge", Bridge)
    h = make_session(tmp_path, providers.Copilot.api_base, provider="copilot", model="test")
    try:
        agent = Agent(h)
        agent.start()
        image_part = {"type": "input_image", "image_url": image_data_url(png_a)}
        assert agent.submit("look", images=[image_part]) == ("replied", "ok")
        assert len(meta(h)["user_origins"]["digests"]) == 1
        edit_transcript(h, lambda items: [*items, user_item(COPILOT, "more", [png_b])])
        assert agent.submit("after one") == ("replied", "ok")
        first_report = "\n".join(request_notes({"items": sent[1]["items"]}, COPILOT))
        assert "Original user messages: preserved (2/2)" in first_report
        assert "WARNING:" not in first_report
        assert f"PNG 3x5, {len(png_b)} bytes" in first_report
        assert first_report.count("included in this request as an image input") == 1
        assert png_a in decoded_image_bytes(image_blocks({"items": sent[1]["items"]}, COPILOT))
        assert png_b in decoded_image_bytes(image_blocks({"items": sent[1]["items"]}, COPILOT))

        remote_items = [
            {"role": "user", "content": [
                {"type": "text", "text": "remote"},
                {"type": "image_url", "image_url": {"url": "https://example.invalid/pic.png"}}]},
            {"role": "user", "content": [
                {"type": "text", "text": "path"},
                {"type": "image_url", "image_url": {"url": "/tmp/local-pic.png"}}]},
        ]
        edit_transcript(h, lambda items: [*items, *copy.deepcopy(remote_items)])
        assert agent.submit("after two") == ("replied", "ok")
    finally:
        pass

    notes = request_notes({"items": sent[2]["items"]}, COPILOT)
    latest = notes[-1]
    assert "Original user messages: preserved (3/3)" in latest
    assert "included in this request as an image input" not in latest
    assert latest.count("Added image:") == 2 and "unconfirmed" in latest
    event = journal_records(h, "transcript_edit")[-1]
    assert [(item["status"], item["format"], item["bytes"]) for item in event["added_images"]] == [
        ("unconfirmed", "unknown", None), ("unconfirmed", "unknown", None)]


def _legacy_session(tmp_path, script):
    srv = FakeResponses(script)
    try:
        h = make_session(tmp_path, srv.url)
        agent = Agent(h)
        agent.start()
        assert agent.submit("old untracked message") == ("replied", "seed")
        path = h / ".state" / "meta.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data.pop("user_origins", None)
        path.write_text(json.dumps(data), encoding="utf-8")
    except BaseException:
        srv.close()
        raise
    return srv, h


def test_cold_legacy_state_is_unverified_without_backfill_and_tracks_new_messages(tmp_path):
    srv, h = _legacy_session(tmp_path, [[say("seed")], [say("legacy reply")], [say("after delete")]])
    try:
        agent = Agent(h)
        assert agent.start() is True
        assert agent.meta["user_origins"] == {"version": 1, "complete": False, "digests": []}
        checks = journal_records(h, "user_origin_check")
        assert len(checks) == 1
        assert checks[0]["original_users_complete"] is False
        assert checks[0]["original_users_tracked"] == 0 and checks[0]["original_users_missing"] == 0
        assert agent.submit("new message") == ("replied", "legacy reply")
        report = report_text(srv.requests[1], RESPONSES)
        assert "WARNING: original user messages: unverified (legacy history)" in report
        assert "Original user messages: preserved (1/1)" in report
        assert "preserved (0/0)" not in report and "preserved (2/2)" not in report
        saved = meta(h)["user_origins"]
        assert saved["complete"] is False and len(saved["digests"]) == 1

        def remove_new(items):
            for index, item in enumerate(items):
                if (item.get("role") == "user" and item.get("type") == "message"
                        and user_texts([item]) == ["new message"]):
                    del items[index]
                    return
            raise AssertionError("no new message")

        edit_transcript(h, remove_new)
        agent.load_transcript_if_edited(when="between turns")
        assert agent.run_turn(interactive=True) == ("replied", "after delete")
        notes = request_notes(srv.requests[2], RESPONSES)
        latest = notes[-1]
        assert "WARNING: original user messages: unverified (legacy history)" in latest
        assert "WARNING: 1 of 1 tracked original user messages are missing or changed" in latest
        assert "Original user messages: preserved" not in latest
        assert len(meta(h)["user_origins"]["digests"]) == 1
    finally:
        srv.close()


def test_cold_legacy_state_with_no_tracked_messages_never_reports_preserved_zero(tmp_path):
    srv, h = _legacy_session(tmp_path, [[say("seed")], [say("legacy reply")]])
    try:
        agent = Agent(h)
        assert agent.start() is True
        assert agent.run_turn(interactive=True) == ("replied", "legacy reply")
    finally:
        srv.close()
    report = report_text(srv.requests[1], RESPONSES)
    assert "WARNING: original user messages: unverified (legacy history)" in report
    assert "preserved (0/0)" not in report and "Original user messages: preserved" not in report
    assert "missing or changed" not in report


def test_cold_legacy_edited_deletion_stays_unverified_without_preserved_zero(tmp_path):
    srv, h = _legacy_session(tmp_path, [[say("seed")], [say("after")]])
    try:
        def remove_old(items):
            items[:] = [item for item in items
                        if not (item.get("role") == "user" and item.get("type") == "message"
                                and user_texts([item]) == ["old untracked message"])]

        edit_transcript(h, remove_old)
        agent = Agent(h)
        assert agent.start() is True
        assert agent.edited_pending is True
        assert agent.run_turn(interactive=True) == ("replied", "after")
    finally:
        srv.close()
    notes = request_notes(srv.requests[1], RESPONSES)
    latest = notes[-1]
    assert "unverified (legacy history)" in latest and "WARNING:" in latest
    assert "preserved (0/0)" not in latest and "Original user messages: preserved" not in latest
    assert "old untracked message" not in json.dumps(srv.requests[1]["input"])
    assert "old untracked message" not in json.dumps(read_transcript(h))


def test_cold_load_uses_configured_provider_for_anthropic_image_sendability(tmp_path, monkeypatch):
    png_a, png_b = make_png(2, 3, b"cold-a"), make_png(5, 4, b"cold-b")
    srv = FakeAnthropic([[text("ok")], [text("after")]])
    try:
        h = anthropic_session(tmp_path, srv.url, monkeypatch)
        agent = Agent(h)
        agent.start()
        assert agent.submit("look", images=[{"type": "input_image", "image_url": image_data_url(png_a)}]) == (
            "replied", "ok")
        baseline = read_transcript(h)
        assert "transcript_provider" not in meta(h)
        edited = edit_transcript(h, lambda items: [*items, user_item(ANTHROPIC, "more", [png_b])])
        agent = Agent(h)
        assert agent.start() is True
        assert agent.edited_pending is True
        assert agent.run_turn(interactive=True) == ("replied", "after")
    finally:
        srv.close()

    request = srv.requests[1]
    report = report_text(request, ANTHROPIC)
    assert "Original user messages: preserved (1/1)" in report
    assert "WARNING:" not in report and "missing or changed" not in report
    assert f"PNG 5x4, {len(png_b)} bytes" in report
    assert "included in this request as an image input" in report
    sent = decoded_image_bytes(image_blocks(request, ANTHROPIC))
    assert png_a in sent and png_b in sent
    estimate, chars_before, _, chars_after, _ = expected_edit_estimate(1000, baseline, edited, ANTHROPIC)
    event = journal_records(h, "transcript_edit")[0]
    assert (event["when"], event["tail"], event["items_before"], event["items_after"]) == (
        "between turns", 0, len(baseline), len(edited))
    assert (event["chars_before"], event["chars_after"]) == (chars_before, chars_after)
    assert (event["images_before"], event["images_after"]) == (1, 2)
    assert event["tokens_before"] == 1000 and event["tokens_after_est"] == estimate
    assert event["added_images"] == [{"format": "PNG", "bytes": len(png_b), "status": "inline", "w": 5, "h": 4}]
    assert (event["original_users_tracked"], event["original_users_present"],
            event["original_users_missing"], event["original_users_complete"]) == (1, 1, 0, True)
