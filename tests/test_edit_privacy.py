"""Harness notes, edit events and persisted metadata must not leak raw user content, images or digests."""
from __future__ import annotations

import base64
import json
import re

from edit_helpers import (edit_transcript, expected_webp, journal_records, make_png, request_notes, user_item,
                          write_transcript)
from fakes import FakeResponses, make_session, say
from freehand import textutil
from freehand.runtime import providers
from freehand.runtime.agent import Agent

RESPONSES = providers.RESPONSES
ALLOWED_IMAGE_META = {"format", "bytes", "status", "w", "h"}


def meta_json(h):
    return json.loads((h / ".state" / "meta.json").read_text(encoding="utf-8"))


def test_harness_events_notes_and_meta_do_not_leak_user_content_images_or_digests(tmp_path):
    marker = "PRIVATE_ORIGINAL_MARKER_9f3e7b_keep_this_out_of_events"
    png_a = make_png(2, 3, b"unique-original-image-bytes-A")
    png_b = make_png(4, 5, b"unique-added-image-bytes-B")
    b64_a = base64.b64encode(png_a).decode()
    sent_a = base64.b64encode(expected_webp(png_a)).decode()
    b64_b = base64.b64encode(png_b).decode()
    image_a = {"type": "input_image", "image_url": "data:image/png;base64," + b64_a}
    srv = FakeResponses([
        [say("seed")],
        [say("after edit")],
        ("error", 422, {"error": {"message": "Failed to deserialize the JSON body into the target type: "
                                            "messages[1].content: missing field `url`"}}),
        [say("recovered")],
        ("error", 422, {"error": {"message": "The image data you provided does not represent a valid image."}}),
        [say("stripped")],
    ])
    observed = []
    try:
        h = make_session(tmp_path, srv.url)
        agent = Agent(h)
        agent.observer = lambda kind, data: observed.append((kind, data))
        agent.start()
        assert agent.submit(marker, images=[image_a]) == ("replied", "seed")
        digests_seen = list(meta_json(h)["user_origins"]["digests"])

        edit_transcript(h, lambda items: [*items, user_item(RESPONSES, "added words", [png_b])])
        agent.load_transcript_if_edited(when="between turns")
        assert agent.run_turn(interactive=True) == ("replied", "after edit")

        edit_transcript(h, lambda items: [
            *items, {"type": "function_call_output", "call_id": "orphan", "output": "invalid edit"}])
        agent.load_transcript_if_edited(when="between turns")
        assert agent.run_turn(interactive=True) == ("replied", "recovered")

        assert agent.run_turn(interactive=True) == ("replied", "stripped")
    finally:
        srv.close()

    saved_meta = meta_json(h)
    origins = saved_meta["user_origins"]
    assert set(origins) == {"version", "complete", "digests", "entries"}
    assert origins["version"] == 2 and origins["complete"] is True
    assert origins["digests"] and all(re.fullmatch("[0-9a-f]{64}", digest) for digest in origins["digests"])
    all_digests = set(digests_seen + origins["digests"])
    meta_text = (h / ".state" / "meta.json").read_text(encoding="utf-8")
    assert marker not in meta_text and b64_a not in meta_text and b64_b not in meta_text and sent_a not in meta_text
    assert marker not in json.dumps(saved_meta, ensure_ascii=False)

    legacy = make_session(tmp_path / "legacy", "http://127.0.0.1:1")
    (legacy / ".state").mkdir(exist_ok=True)
    write_transcript(legacy, [user_item(RESPONSES, marker, None)])
    (legacy / ".state" / "meta.json").write_text(json.dumps({"t0": 0.0, "turn": 0, "status": "idle"}),
                                                 encoding="utf-8")
    legacy_agent = Agent(legacy)
    assert legacy_agent.start() is True

    main_records = [record for record in journal_records(h) if record.get("kind") in (
        "transcript_edit", "transcript_revert", "image_strip")]
    legacy_records = journal_records(legacy, "user_origin_check")
    assert len(legacy_records) == 1
    kinds = {record["kind"] for record in main_records + legacy_records}
    assert {"transcript_edit", "transcript_revert", "image_strip", "user_origin_check"} <= kinds
    forbidden = [marker, b64_a, b64_b, sent_a, b64_a[24:72], b64_b[24:72], sent_a[24:72], *all_digests]
    for record in main_records + legacy_records:
        text = json.dumps(record, ensure_ascii=False)
        assert not any(value in text for value in forbidden), record["kind"]
        if record["kind"] == "transcript_edit":
            for info in record.get("added_images", []):
                assert set(info) <= ALLOWED_IMAGE_META
                assert info["format"] in ("PNG", "unknown")
                assert isinstance(info["status"], str)

    for kind, data in observed:
        if kind not in ("transcript_edit", "transcript_revert", "image_strip", "user_origin_check"):
            continue
        text = json.dumps(data, ensure_ascii=False)
        assert not any(value in text for value in forbidden), kind
        if kind == "transcript_edit":
            for info in data.get("added_images", []):
                assert set(info) <= ALLOWED_IMAGE_META
            note = textutil.edit_note(data)
            assert not any(value in note for value in forbidden)

    notes = [note for request in srv.requests for note in request_notes(request, RESPONSES)]
    joined = "\n".join(notes)
    assert len(notes) >= 3 and "Original user messages" in joined
    assert not any(value in joined for value in forbidden)
