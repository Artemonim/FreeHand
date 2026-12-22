"""Behavioral contracts for transcript-edit telemetry and original-user preservation."""
from __future__ import annotations

import base64
import copy
import json

import pytest

from edit_helpers import (decoded_image_bytes, edit_transcript, expected_edit_estimate, expected_webp, image_data_url,
                          image_blocks, journal_records, make_png, read_transcript, request_notes, user_item,
                          write_transcript)
from fake_providers import FakeChat
from fakes import FakeResponses, call, make_session, meta, say
from freehand.runtime.agent import Agent
from freehand.runtime import providers

RESPONSES = providers.RESPONSES
CHAT = providers.CHAT


def report_text(request, provider):
    return "\n".join(request_notes(request, provider))


def test_between_turn_edit_reports_counts_added_png_metadata_and_origins(tmp_path):
    srv = FakeResponses([[say("first reply")], [say("second reply")]])
    try:
        h = make_session(tmp_path, srv.url)
        agent = Agent(h)
        agent.start()
        assert agent.submit("first") == ("replied", "first reply")
        baseline = read_transcript(h)
        png = make_png(2, 3, b"first-image")
        after = edit_transcript(h, lambda items: [*items, user_item(RESPONSES, "look", [png])])
        seen = []
        agent.observer = lambda kind, data: seen.append((kind, data))
        assert agent.submit("second") == ("replied", "second reply")
    finally:
        srv.close()

    request = srv.requests[1]
    report = report_text(request, RESPONSES)
    assert f"items {len(baseline)} -> {len(after)}" in report
    assert "images 0 -> 1" in report
    assert "included in this request as an image input" in report
    assert f"PNG 2x3, {len(png)} bytes" in report
    assert "Original user messages: preserved (2/2)" in report
    assert "WARNING:" not in report and "missing or changed" not in report
    assert expected_webp(png) in decoded_image_bytes(image_blocks(request, RESPONSES))

    estimate, chars_before, images_before, chars_after, images_after = expected_edit_estimate(
        1000, baseline, after, RESPONSES)
    assert f"estimated ~{estimate:,} input tokens for edited history" in report
    events = journal_records(h, "transcript_edit")
    assert len(events) == 1
    event = events[0]
    assert event["when"] == "between turns"
    assert (event["items_before"], event["items_after"], event["tail"]) == (len(baseline), len(after), 0)
    assert (event["chars_before"], event["chars_after"]) == (chars_before, chars_after)
    assert (event["images_before"], event["images_after"]) == (images_before, images_after) == (0, 1)
    assert event["tokens_before"] == 1000 and event["tokens_after_est"] == estimate
    assert event["viewed"] is None
    assert event["added_images"] == [{"format": "PNG", "bytes": len(png), "status": "inline", "w": 2, "h": 3}]
    assert (event["original_users_tracked"], event["original_users_present"],
            event["original_users_missing"], event["original_users_complete"]) == (1, 1, 0, True)
    observed = next(data for kind, data in seen if kind == "transcript_edit")
    assert observed["added_images"] == event["added_images"]
    assert observed["tokens_after_est"] == estimate
    saved = meta(h)
    assert saved["transcript_edit_pending"] is False
    assert "rollback_user_origins" not in saved and "pending_edit_report" not in saved


def test_mid_turn_edit_reports_appended_tail_and_its_estimate_excludes_the_tail(tmp_path):
    png = make_png(3, 4, b"mid-turn")

    def fake_bash(args, k):
        items = read_transcript(h)
        items.append(user_item(RESPONSES, "from the tool", [png]))
        write_transcript(h, items)
        return "edited"

    srv = FakeResponses([[call("bash", 1, command="edit")], [say("done")]])
    try:
        h = make_session(tmp_path, srv.url)
        task = (h / "task.md").read_text(encoding="utf-8")
        agent = Agent(h)
        agent.tool_bash = fake_bash
        assert agent.run() == 0
    finally:
        srv.close()

    request = srv.requests[1]
    report = report_text(request, RESPONSES)
    assert "items 1 -> 2" in report and "images 0 -> 1" in report
    assert "Appended 3" in report and "excluded from the estimate" in report
    assert "included in this request as an image input" in report
    assert "Original user messages: preserved (1/1)" in report
    assert "WARNING:" not in report
    assert expected_webp(png) in decoded_image_bytes(image_blocks(request, RESPONSES))

    old = [read_user_message(task)]
    edited = [read_user_message(task), user_item(RESPONSES, "from the tool", [png])]
    estimate, chars_before, _, chars_after, _ = expected_edit_estimate(1000, old, edited, RESPONSES)
    events = journal_records(h, "transcript_edit")
    assert len(events) == 1
    event = events[0]
    assert event["when"] == "mid-turn" and event["tail"] == 3
    assert (event["items_before"], event["items_after"]) == (1, 2)
    assert (event["chars_before"], event["chars_after"]) == (chars_before, chars_after)
    assert (event["images_before"], event["images_after"]) == (0, 1)
    assert event["tokens_before"] == 1000 and event["tokens_after_est"] == estimate
    assert event["added_images"] == [{"format": "PNG", "bytes": len(png), "status": "inline", "w": 3, "h": 4}]
    assert (event["original_users_tracked"], event["original_users_missing"],
            event["original_users_complete"]) == (1, 0, True)
    assert f"estimated ~{estimate:,} input tokens for edited history" in report


def read_user_message(value):
    return {"type": "message", "role": "user", "content": [{"type": "input_text", "text": value}]}


@pytest.mark.parametrize("cold", [False, True], ids=["mid-turn", "cold-start"])
def test_chat_content_to_parts_edit_is_omitted_and_warns(tmp_path, cold):
    png = make_png(2, 3, b"parts-image")
    parts_item = {"role": "user", "parts": [
        {"type": "text", "text": "original ask"},
        {"type": "image_url", "image_url": {"url": image_data_url(png)}}]}

    def replace_first(items):
        items[0] = copy.deepcopy(parts_item)

    first = {"content": "ok"} if cold else {"tool_calls": [("bash", {"command": "edit"})]}
    srv = FakeChat([first, {"content": "after"}])
    try:
        h = make_session(tmp_path, srv.url, provider=CHAT, auth="none")
        agent = Agent(h)
        agent.start()
        if cold:
            assert agent.submit("original ask") == ("replied", "ok")
            baseline = read_transcript(h)
            edited = edit_transcript(h, replace_first)
            agent = Agent(h)
            assert agent.start() is True
            status, reply = agent.run_turn(interactive=True)
        else:
            baseline = None

            def edit_tool(args, k):
                edit_transcript(h, replace_first)
                return "ok"

            agent.tool_bash = edit_tool
            assert agent.submit("original ask") == ("replied", "after")
            status, reply = "replied", "after"
        assert (status, reply) == ("replied", "after")
    finally:
        srv.close()

    request = srv.requests[-1]
    report = report_text(request, CHAT)
    assert "WARNING: 1 of 1 tracked original user messages are missing or changed" in report
    assert "Original user messages: preserved" not in report
    assert "included in this request as an image input" not in report
    assert "images 0 -> 0" in report
    assert image_blocks(request, CHAT) == []
    assert "original ask" not in json.dumps(request["messages"])

    events = journal_records(h, "transcript_edit")
    assert len(events) == 1
    event = events[0]
    edited = [parts_item] if baseline is None else edited
    old = [user_item(CHAT, "original ask")] if baseline is None else baseline
    estimate, chars_before, _, chars_after, _ = expected_edit_estimate(1000, old, edited, CHAT)
    assert (event["chars_before"], event["chars_after"]) == (chars_before, chars_after)
    assert (event["images_before"], event["images_after"]) == (0, 0)
    assert event["tokens_before"] == 1000 and event["tokens_after_est"] == estimate
    assert event["added_images"] == []
    if baseline is None:
        assert (event["when"], event["items_before"], event["items_after"], event["tail"]) == (
            "mid-turn", 1, 1, 2)
    else:
        assert (event["when"], event["items_before"], event["items_after"], event["tail"]) == (
            "between turns", len(baseline), len(edited), 0)
    assert (event["original_users_tracked"], event["original_users_present"],
            event["original_users_missing"], event["original_users_complete"]) == (1, 0, 1, True)


def test_responses_excluded_reasoning_user_item_is_absent_and_warns(tmp_path):
    large_png = make_png(1400, 954, b"X" * 50_000)
    excluded = {"type": "reasoning", "role": "user", "content": [
        {"type": "input_text", "text": "changed original"},
        {"type": "input_image", "image_url": image_data_url(large_png)}]}
    srv = FakeResponses([[say("one")], [say("two")]])
    try:
        h = make_session(tmp_path, srv.url)
        agent = Agent(h)
        agent.start()
        assert agent.submit("original") == ("replied", "one")
        baseline = read_transcript(h)

        def replace(items):
            for index, item in enumerate(items):
                if item.get("role") == "user" and item.get("type") == "message":
                    items[index] = copy.deepcopy(excluded)
                    return
            raise AssertionError("no original user item")

        edited = edit_transcript(h, replace)
        agent.load_transcript_if_edited(when="between turns")
        assert agent.run_turn(interactive=True) == ("replied", "two")
    finally:
        srv.close()

    request = srv.requests[1]
    report = report_text(request, RESPONSES)
    assert "WARNING: 1 of 1 tracked original user messages are missing or changed" in report
    assert "Original user messages: preserved" not in report
    assert "included in this request as an image input" not in report
    assert "images 0 -> 0" in report
    assert not any(item.get("type") == "reasoning" and item.get("role") == "user"
                   for item in request["input"])
    assert image_blocks(request, RESPONSES) == []
    assert "changed original" not in json.dumps(request["input"])

    estimate, chars_before, _, chars_after, _ = expected_edit_estimate(1000, baseline, edited, RESPONSES)
    event = journal_records(h, "transcript_edit")[0]
    assert (event["chars_before"], event["chars_after"]) == (chars_before, chars_after)
    assert (event["images_before"], event["images_after"]) == (0, 0)
    assert event["tokens_before"] == 1000 and event["tokens_after_est"] == estimate
    assert event["added_images"] == []
    assert (event["items_before"], event["items_after"], event["tail"]) == (len(baseline), len(edited), 0)
    assert (event["original_users_tracked"], event["original_users_present"],
            event["original_users_missing"], event["original_users_complete"]) == (1, 0, 1, True)


def _excluded_edit_run(tmp_path, label, remove_excluded):
    large_png = make_png(1400, 954, b"Z" * 120_000)
    excluded = {"type": "reasoning", "role": "user", "content": [
        {"type": "input_text", "text": "old excluded text"},
        {"type": "input_image", "image_url": image_data_url(large_png)}]}
    srv = FakeResponses([[say("one")], [say("after")]])
    try:
        h = make_session(tmp_path / label, srv.url)
        agent = Agent(h)
        agent.start()
        assert agent.submit("original") == ("replied", "one")
        agent.items.append(copy.deepcopy(excluded))
        agent.save_transcript()
        agent.save_meta()
        baseline = read_transcript(h)

        if remove_excluded:
            after = edit_transcript(h, lambda items: [
                item for item in items
                if not (item.get("type") == "reasoning" and item.get("role") == "user")])
        else:
            def touch_excluded(items):
                for item in items:
                    if item.get("type") == "reasoning" and item.get("role") == "user":
                        item["content"][0]["text"] = "new excluded text"
                        return
                raise AssertionError("excluded item missing")

            after = edit_transcript(h, touch_excluded)
        seen = []
        agent.observer = lambda kind, data: seen.append((kind, data))
        agent.load_transcript_if_edited(when="between turns")
        assert agent.run_turn(interactive=True) == ("replied", "after")
    finally:
        srv.close()
    request = srv.requests[1]
    event = journal_records(h, "transcript_edit")[0]
    observed = next(data for kind, data in seen if kind == "transcript_edit")
    return baseline, after, large_png, event, observed, request


def test_f12_excluded_message_image_does_not_inflate_size_estimate_or_notes(tmp_path):
    baseline_a, after_a, large_png, event_a, observed_a, request_a = _excluded_edit_run(
        tmp_path, "leave", False)
    baseline_b, after_b, _, event_b, observed_b, request_b = _excluded_edit_run(
        tmp_path, "delete", True)
    assert len(baseline_a) == len(baseline_b) and len(after_a) != len(after_b)

    expected = expected_edit_estimate(1000, baseline_a, after_a, RESPONSES)
    assert expected == expected_edit_estimate(1000, baseline_b, after_b, RESPONSES)
    estimate, chars_before, images_before, chars_after, images_after = expected
    assert (images_before, images_after) == (0, 0) and estimate == 1000
    assert chars_after == chars_before and chars_after < len(image_data_url(large_png))

    from freehand import textutil
    reports = []
    for event, observed, request in (
            (event_a, observed_a, request_a), (event_b, observed_b, request_b)):
        assert event["chars_before"] == chars_before and event["chars_after"] == chars_after
        assert (event["images_before"], event["images_after"]) == (0, 0)
        assert event["tokens_after_est"] == estimate == 1000
        assert event["items_before"] == len(baseline_a)
        assert event["added_images"] == []
        assert (observed["before"], observed["after"]) == (
            event["items_before"], event["items_after"])
        assert observed["tokens_after_est"] == event["tokens_after_est"]
        note = report_text(request, RESPONSES)
        reports.append(note)
        assert f"estimated ~{estimate:,} input tokens for edited history" in note
        assert f"items {event['items_before']} -> {event['items_after']}" in note
        assert "Original user messages: preserved (1/1)" in note
        assert "WARNING:" not in note
        base64_marker = base64.b64encode(large_png).decode()[80:200]
        assert base64_marker not in note and base64_marker not in json.dumps(event)
        assert base64_marker not in textutil.edit_note(event) and "1.0K" in textutil.edit_note(event)
    assert event_a["items_after"] == len(after_a) == len(baseline_a)
    assert event_b["items_after"] == len(after_b) == len(baseline_b) - 1
    assert event_a["items_after"] != event_b["items_after"]
    assert textutil.edit_note(event_a) == textutil.edit_note(event_b)
    assert "WARNING:" not in reports[1] and "old excluded text" not in reports[0]


@pytest.mark.parametrize("cold", [False, True], ids=["mid-turn", "cold-start"])
def test_chat_sendable_image_with_empty_text_block_is_confirmed(tmp_path, cold):
    png_a, png_b = make_png(2, 3, b"A"), make_png(4, 5, b"B")
    empty_image = {"role": "user", "content": [
        {"type": "text", "text": ""},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                      "data": base64.b64encode(png_b).decode()}}]}
    image_a_part = {"type": "input_image", "image_url": image_data_url(png_a)}
    first = {"content": "keep reply"} if cold else {"tool_calls": [("bash", {"command": "edit"})]}
    srv = FakeChat([first, {"content": "done"}])
    try:
        h = make_session(tmp_path, srv.url, provider=CHAT, auth="none")
        agent = Agent(h)
        agent.start()
        if cold:
            assert agent.submit("keep", images=[image_a_part]) == ("replied", "keep reply")
            baseline = read_transcript(h)
            edited = edit_transcript(h, lambda items: [*items, copy.deepcopy(empty_image)])
            agent = Agent(h)
            assert agent.start() is True
            assert agent.run_turn(interactive=True) == ("replied", "done")
        else:
            def edit_tool(args, k):
                edited = edit_transcript(h, lambda items: [*items, copy.deepcopy(empty_image)])
                return str(len(edited))

            agent.tool_bash = edit_tool
            assert agent.submit("keep", images=[image_a_part]) == ("replied", "done")
            baseline, edited = None, None
    finally:
        srv.close()

    request = srv.requests[-1]
    report = report_text(request, CHAT)
    assert "Original user messages: preserved (1/1)" in report
    assert "WARNING:" not in report and "missing or changed" not in report
    assert report.count("Added image:") == 1
    assert f"PNG 4x5, {len(png_b)} bytes" in report
    assert "included in this request as an image input" in report
    assert "unresolved" not in report and "not included" not in report
    sent_images = decoded_image_bytes(image_blocks(request, CHAT))
    assert expected_webp(png_a) in sent_images and expected_webp(png_b) in sent_images

    event = journal_records(h, "transcript_edit")[0]
    assert event["images_before"] == 1 and event["images_after"] == 2
    assert event["added_images"] == [{"format": "PNG", "bytes": len(png_b), "status": "inline", "w": 4, "h": 5}]
    assert (event["original_users_tracked"], event["original_users_present"],
            event["original_users_missing"], event["original_users_complete"]) == (1, 1, 0, True)
    if cold:
        assert (event["when"], event["items_before"], event["items_after"], event["tail"]) == (
            "between turns", len(baseline), len(edited), 0)
    else:
        assert (event["when"], event["items_before"], event["items_after"], event["tail"]) == (
            "mid-turn", 1, 2, 2)


def test_added_images_use_multiset_diff_and_truncate_long_lists(tmp_path):
    pngs = [
        make_png(2, 3, b"A" * 3),
        make_png(4, 5, b"B" * 5),
        make_png(6, 7, b"C" * 7),
        make_png(8, 9, b"D" * 9),
        make_png(10, 11, b"E" * 11),
    ]
    srv = FakeResponses([[say("first")], [say("second")]])
    try:
        h = make_session(tmp_path, srv.url)
        agent = Agent(h)
        agent.start()
        assert agent.submit("first", images=[{"type": "input_image", "image_url": image_data_url(pngs[0])}]) == (
            "replied", "first")
        baseline = read_transcript(h)
        # * The first addition must repeat the delivered bytes so the diff exercises multiplicity.
        repeated = expected_webp(pngs[0])
        more = user_item(RESPONSES, "more", pngs)
        more["content"][1]["image_url"] = "data:image/webp;base64," + base64.b64encode(repeated).decode()
        after = edit_transcript(h, lambda items: [*items, more])
        assert agent.submit("second") == ("replied", "second")
    finally:
        srv.close()

    request = srv.requests[1]
    report = report_text(request, RESPONSES)
    assert "images 1 -> 6" in report
    assert report.count("Added image:") == 4
    assert report.count("included in this request as an image input") == 4
    assert f"WEBP 2x3, {len(repeated)} bytes" in report
    for png, (width, height) in zip(pngs[1:4], [(4, 5), (6, 7), (8, 9)]):
        assert f"PNG {width}x{height}, {len(png)} bytes" in report
    assert "+1 more; total 5 added images." in report
    assert "PNG 10x11" not in report

    expected = [{"format": "WEBP", "bytes": len(repeated), "status": "inline", "w": 2, "h": 3}]
    expected.extend({"format": "PNG", "bytes": len(png), "status": "inline", "w": width, "h": height}
                    for png, (width, height) in zip(pngs[1:], [(4, 5), (6, 7), (8, 9), (10, 11)]))
    event = journal_records(h, "transcript_edit")[0]
    assert event["added_images"] == expected
    assert (event["items_before"], event["items_after"], event["tail"]) == (len(baseline), len(after), 0)
    assert (event["images_before"], event["images_after"]) == (1, 6)
    sent_images = decoded_image_bytes(image_blocks(request, RESPONSES))
    assert sent_images == [repeated, repeated, *map(expected_webp, pngs[1:])]


def test_unresolved_and_excluded_added_images_get_no_inclusion_confirmation(tmp_path):
    png = make_png(2, 3, b"unsupported-shape")
    block = {"type": "message", "role": "user", "content": [
        {"type": "input_text", "text": "unresolved"},
        {"type": "input_image", "image_url": "https://example.invalid/pic.png"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                      "data": base64.b64encode(png).decode()}}]}
    srv = FakeResponses([[say("one")], [say("two")]])
    try:
        h = make_session(tmp_path, srv.url)
        agent = Agent(h)
        agent.start()
        assert agent.submit("first") == ("replied", "one")
        edit_transcript(h, lambda items: [*items, copy.deepcopy(block)])
        assert agent.submit("second") == ("replied", "two")
    finally:
        srv.close()

    report = report_text(srv.requests[1], RESPONSES)
    assert "included in this request as an image input" not in report
    assert report.count("Added image:") == 2
    assert "unconfirmed" in report and "not included" in report
    event = journal_records(h, "transcript_edit")[0]
    assert [(item["status"], item["format"], item["bytes"]) for item in event["added_images"]] == [
        ("unconfirmed", "unknown", None), ("excluded", "unknown", None)]


def test_chat_path_added_image_is_unconfirmed_without_inclusion_claim(tmp_path):
    srv = FakeChat([{"content": "one"}, {"content": "two"}])
    try:
        h = make_session(tmp_path, srv.url, provider=CHAT, auth="none")
        agent = Agent(h)
        agent.start()
        assert agent.submit("first") == ("replied", "one")
        path_item = {"role": "user", "content": [{"type": "text", "text": "path image"},
                                                 {"type": "image_url", "image_url": {"url": "missing-local.png"}}]}
        edit_transcript(h, lambda items: [*items, copy.deepcopy(path_item)])
        assert agent.submit("second") == ("replied", "two")
    finally:
        srv.close()

    request = srv.requests[1]
    report = report_text(request, CHAT)
    assert "included in this request as an image input" not in report
    assert report.count("Added image:") == 1 and "unknown" in report and "unconfirmed" in report
    assert image_blocks(request, CHAT) == [{"type": "image_url", "image_url": {"url": "missing-local.png"}}]
    event = journal_records(h, "transcript_edit")[0]
    assert [(item["status"], item["format"], item["bytes"]) for item in event["added_images"]] == [
        ("unconfirmed", "unknown", None)]


def test_prompt_documents_merge_order_telemetry_origins_and_prev_request(tmp_path):
    h = make_session(tmp_path, "http://127.0.0.1:1")
    agent = Agent(h)
    agent.start()
    prompt = agent.prompt
    lower = prompt.lower()
    assert "after the edited items" in lower
    assert "original user messages" in lower and "digests" in lower and "missing or changed" in lower
    assert "item and image counts" in lower and "added images" in lower
    assert "estimate" in lower and "edited history alone" in lower
    assert "prev request" in lower and "previous completed main request" in lower
    assert "{transcript_path}" not in prompt and "{image_part}" not in prompt
