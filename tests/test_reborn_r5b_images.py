"""R.5b images: WebP storage and serving, resolution limits, manual edits and standalone fallback."""
from __future__ import annotations

import base64
import io
import json
import os
import random
import subprocess
import sys
import urllib.error

import pytest
from PIL import Image

from edit_helpers import (decoded_image_bytes, expected_webp, image_blocks, image_data_url, journal_records,
                          make_png, read_transcript, user_item, write_transcript)
from fakes import FakeResponses, call, make_session, say, transcript
from fake_providers import FakeChat
from freehand import session
from freehand.runtime import imagetool
from freehand.runtime.agent import SessionConfigError
from r5b_helpers import (CHAT, RESPONSES, checkpoint_receipt, last_tool_result, read_meta, reply,
                         request_items, send, start_agent, start_web, tool_call)
from r5b_history_helpers import replay_items, sha256_bytes, stored_webp_files, submit_history
from test_server import Client


def _provider_server(provider, script):
    return FakeResponses(script) if provider == RESPONSES else FakeChat(script)


def _upload(png):
    return [{"name": "pic.png", "data": base64.b64encode(png).decode()}]


def _image_size(data):
    with Image.open(io.BytesIO(data)) as image:
        return image.size


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_webp_upload_view_and_serving_contract(tmp_path, provider):
    """Uploads and viewed images become fresh WebP files served and sent as the identical bytes."""
    png = make_png(4, 5, b"upload")
    repeated = make_png(2, 3, b"viewed")
    srv = _provider_server(provider, [])
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, provider, srv)
        work = client.hub.cwd
        (work / "pic.png").write_bytes(repeated)
        for label, text in (("one", "upload one"), ("two", "upload two")):
            srv.script.append(lambda body, text=text: reply(provider, text))
            send(client, sid, seen, text, images=_upload(png))
        files = stored_webp_files(root)
        assert [path.name for path in files] == ["0001.webp", "0002.webp"]
        assert all(path.read_bytes() == expected_webp(png) for path in files)
        assert decoded_image_bytes(image_blocks(srv.requests[-1], provider)) == [
            expected_webp(png), expected_webp(png)]

        def view_call(body):
            return tool_call(provider, "view_image", 1, path="pic.png")

        def view_done(body):
            return reply(provider, "viewed")
        srv.script.extend([view_call, view_done])
        send(client, sid, seen, "view it")
        files = stored_webp_files(root)
        assert [path.name for path in files] == ["0001.webp", "0002.webp", "0003.webp"]
        assert files[2].read_bytes() == expected_webp(repeated)
        assert expected_webp(repeated) in decoded_image_bytes(image_blocks(srv.requests[-1], provider))
        result = next(record for record in journal_records(root, "tool_result")
                      if record.get("tool") == "view_image" and record.get("ok") is True)
        ref, = result["attachments"]
        assert ref["path"] == "images/0003.webp" and ref["msg_id"] == result["msg_id"]
        assert ref["width"] == 2 and ref["height"] == 3
        assert ref["sha256"] == r5b_sha(expected_webp(repeated))

        headers, body = client.raw(f"/api/sessions/{sid}/images/0001.webp")
        assert headers["Content-Type"] == "image/webp" and body == expected_webp(png)
        headers, body = client.raw(f"/api/sessions/{sid}/images/0003.webp")
        assert body == expected_webp(repeated)

        root.joinpath("images", "0001.webp").write_bytes(expected_webp(make_png(3, 3, b"other")))
        with pytest.raises(urllib.error.HTTPError) as changed:
            client.raw(f"/api/sessions/{sid}/images/0001.webp")
        assert changed.value.code == 404
        headers, body = client.raw(f"/api/sessions/{sid}/images/0002.webp")
        assert body == expected_webp(png)
        root.joinpath("images", "0002.webp").unlink()
        with pytest.raises(urllib.error.HTTPError) as missing:
            client.raw(f"/api/sessions/{sid}/images/0002.webp")
        assert missing.value.code == 404
    finally:
        if client is not None:
            client.close()
        srv.close()


def r5b_sha(data):
    import hashlib
    return hashlib.sha256(data).hexdigest()


def test_new_uploads_continue_legacy_numbering_and_keep_old_slots(tmp_path):
    """Legacy PNG/JPEG files keep their slots and stay served while new uploads start after them."""
    srv = FakeResponses([])
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, RESPONSES, srv)
        legacy_png = make_png(2, 2, b"legacy-png")
        legacy_jpg = b"\xff\xd8\xff\xe0legacy-jpeg-bytes"
        folder = root / "images"
        folder.mkdir(parents=True)
        (folder / "0007.png").write_bytes(legacy_png)
        (folder / "0008.jpg").write_bytes(legacy_jpg)
        (folder / "notes.txt").write_text("ignored", encoding="utf-8")
        new_png = make_png(3, 4, b"new-upload")
        srv.script.append(lambda body: reply(RESPONSES, "uploaded"))
        send(client, sid, seen, "new upload", images=_upload(new_png))
        files = sorted(path.name for path in folder.iterdir())
        assert "0009.webp" in files and "0007.png" in files and "0008.jpg" in files
        assert (folder / "0007.png").read_bytes() == legacy_png
        assert (folder / "0008.jpg").read_bytes() == legacy_jpg
        assert (folder / "0009.webp").read_bytes() == expected_webp(new_png)
        boundaries = [record for record in journal_records(root, "image_storage")]
        assert boundaries and boundaries[0]["last"] == 8
        headers, body = client.raw(f"/api/sessions/{sid}/images/0007.png")
        assert headers["Content-Type"] == "image/png" and body == legacy_png
        headers, body = client.raw(f"/api/sessions/{sid}/images/0008.jpg")
        assert headers["Content-Type"] == "image/jpeg" and body == legacy_jpg
        headers, body = client.raw(f"/api/sessions/{sid}/images/0009.webp")
        assert body == expected_webp(new_png)
        event = next(record for record in journal_records(root, "user") if record.get("kind") == "user")
        ref, = event["attachments"]
        assert ref["path"] == "images/0009.webp" and ref["width"] == 3 and ref["height"] == 4
        assert ref["sha256"] == r5b_sha(expected_webp(new_png))
        assert ref["msg_id"] == event["msg_id"]
        assert json.dumps(event, ensure_ascii=False).find(base64.b64encode(new_png).decode()) == -1
    finally:
        if client is not None:
            client.close()
        srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_default_resolution_and_route_switch_fit_request_only(tmp_path, provider):
    """Default storage keeps resolution; switching to a stricter route fits only the outgoing request."""
    png = make_png(300, 200, b"large-upload")
    srv = _provider_server(provider, [])
    try:
        srv.script.append(lambda body: reply(provider, "first"))
        root, agent = start_agent(tmp_path, provider, srv)
        part = {"type": "input_image", "image_url": image_data_url(png)}
        assert agent.submit("large upload", [part]) == ("replied", "first")
        files = stored_webp_files(root)
        assert len(files) == 1
        stored = files[0].read_bytes()
        assert stored == expected_webp(png) and _image_size(stored) == (300, 200)
        assert decoded_image_bytes(image_blocks(srv.requests[0], provider)) == [stored]
        before = read_meta(root)["user_origins"]["entries"][0]

        agent.switch_api("strict-model", provider, api_base=srv.url, auth="none", api_key_env=None,
                         model_options={"strict-model": {"image_limits": {"max_side": 100}}})
        srv.script.append(lambda body: reply(provider, "strict"))
        assert agent.submit("strict request") == ("replied", "strict")
        fitted = decoded_image_bytes(image_blocks(srv.requests[1], provider))
        assert len(fitted) == 1 and fitted[0] != stored and _image_size(fitted[0]) == (100, 67)
        assert files[0].read_bytes() == stored and stored_webp_files(root) == files
        after = read_meta(root)["user_origins"]["entries"][0]
        assert after["original_digest"] == before["original_digest"]
        assert after["active_digest"] == before["active_digest"]
        assert after["attachments"] == before["attachments"]
    finally:
        srv.close()


@pytest.mark.parametrize("provider,config,expected", [
    (RESPONSES, {"image_limits": {"max_side": 120}, "request_extra": {"model": "override-model"},
                 "model_options": {"override-model": {"image_limits": {"max_side": 64}}}}, 120),
    (CHAT, {"image_limits": {"max_side": 120}, "request_extra": {"model": "override-model"},
            "model_options": {"override-model": {"image_limits": {"max_side": 64}}}}, 64),
    (CHAT, {"model_options": {"fake-chat-model": {"image_limits": {"max_side": 120}}}}, 120),
    (RESPONSES, {"request_extra": {"model": "override-model"},
                 "model_options": {"override-model": {"image_limits": {"max_side": 64}}}}, 300),
], ids=["responses-ignores-extra", "chat-uses-extra-and-session", "chat-model-options",
        "responses-model-options-ignored"])
def test_image_limit_settings_choose_the_destination_model(tmp_path, provider, config, expected):
    """Session, model_options and Chat request_extra limits apply only to the model actually requested."""
    png = make_png(300, 200, b"limit-upload")
    srv = _provider_server(provider, [])
    try:
        srv.script.append(lambda body: reply(provider, "stored"))
        root, agent = start_agent(tmp_path, provider, srv, **config)
        part = {"type": "input_image", "image_url": image_data_url(png)}
        assert agent.submit("send", [part]) == ("replied", "stored")
        stored = stored_webp_files(root)[0].read_bytes()
        width, height = _image_size(stored)
        if expected == 300:
            assert (width, height) == (300, 200)
        else:
            assert max(width, height) == expected and abs(width / height - 1.5) <= 0.02
        assert decoded_image_bytes(image_blocks(srv.requests[0], provider)) == [stored]
        event = next(record for record in journal_records(root, "user") if record.get("kind") == "user")
        ref, = event["attachments"]
        assert (ref["width"], ref["height"]) == (width, height)
        assert ref["sha256"] == sha256_bytes(stored)
    finally:
        srv.close()


def _noisy_png(width, height, seed):
    data = random.Random(seed).randbytes(width * height * 3)
    buffer = io.BytesIO()
    Image.frombytes("RGB", (width, height), data).save(buffer, "PNG")
    return buffer.getvalue()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_webp_max_bytes_downsizes_uploaded_and_sent_image(tmp_path, provider):
    """A byte-only destination limit shrinks both the stored WebP and the bytes sent to that route."""
    png = _noisy_png(160, 120, b"r5b-max-bytes")
    reference = len(expected_webp(png))
    limit = max(2, reference // 2)
    srv = _provider_server(provider, [])
    try:
        srv.script.append(lambda body: reply(provider, "stored"))
        root, agent = start_agent(tmp_path, provider, srv, image_limits={"max_bytes": limit})
        part = {"type": "input_image", "image_url": image_data_url(png)}
        assert agent.submit("send bytes", [part]) == ("replied", "stored")
        stored = stored_webp_files(root)[0].read_bytes()
        assert len(stored) <= limit < reference
        width, height = _image_size(stored)
        assert width < 160 and height < 120
        assert decoded_image_bytes(image_blocks(srv.requests[0], provider)) == [stored]
        event = next(record for record in journal_records(root, "user") if record.get("kind") == "user")
        ref, = event["attachments"]
        assert (ref["width"], ref["height"]) == (width, height)
        assert ref["sha256"] == sha256_bytes(stored)
        assert ref["path"] == "images/0001.webp"
    finally:
        srv.close()


def test_connection_image_limits_apply_to_new_web_session(tmp_path):
    """An image_limits value saved on the active connection applies when the session uses that route."""
    srv = FakeResponses([])
    client = None
    try:
        session.write_settings({
            "connections_version": 1, "active_connection": "main",
            "connections": {"main": {"name": "Main", "config": {
                "provider": RESPONSES, "api_base": srv.url, "model": "fake-model", "auth": "none",
                "api_key_env": None, "image_limits": {"max_side": 120}}}},
        })
        client = Client(tmp_path / "project")
        session.set_trust(client.hub.cwd, True)
        status, made = client.request("/api/sessions", {})
        assert status == 200, made
        sid = made["id"]
        root = session.sessions_dir() / sid
        seen = []
        client.events(sid, seen)
        srv.script.append(lambda body: reply(RESPONSES, "stored"))
        png = make_png(300, 200, b"connection-limit")
        send(client, sid, seen, "connection upload", images=_upload(png))
        stored = stored_webp_files(root)[0].read_bytes()
        width, height = _image_size(stored)
        assert max(width, height) == 120 and abs(width / height - 1.5) <= 0.02
    finally:
        if client is not None:
            client.close()
        srv.close()


def test_openrouter_claude_caps_and_limit_validation():
    """Documented Claude destination caps are selected by Chat model and host, never by the Web upload limit."""
    base = {"provider": CHAT, "api_base": "https://openrouter.ai/api/v1", "model": "anthropic/claude-sonnet-5"}
    assert imagetool.limits(base, 1) == {"max_side": 8000, "max_bytes": 7_500_000}
    assert imagetool.limits(base, 21) == {"max_side": 3000, "max_bytes": 7_500_000}
    tighter = {**base, "image_limits": {"max_side": 2000, "max_bytes": 5_000_000}}
    assert imagetool.limits(tighter, 21) == {"max_side": 2000, "max_bytes": 5_000_000}
    assert imagetool.limits({**base, "model": "openai/gpt-5"}, 1) == {}
    assert imagetool.limits({**base, "api_base": "https://example.invalid/v1"}, 1) == {}
    assert imagetool.limits({"provider": CHAT, "model": "fake"}) == {}
    with pytest.raises(ValueError):
        imagetool.validate_limits({"max_side": 0})
    with pytest.raises(ValueError):
        imagetool.validate_limits({"max_bytes": 1.5})
    with pytest.raises(ValueError):
        imagetool.validate_limits({"other": 1})


def test_standalone_runtime_without_pillow_sends_original_bytes(tmp_path, monkeypatch):
    """Standalone Harbor mode has no Pillow: it sends source bytes without creating attachment anchors."""
    png = make_png(7, 5, b"standalone")
    work = tmp_path / "work"
    work.mkdir(parents=True)
    (work / "pic.png").write_bytes(png)
    srv = FakeResponses([[call("view_image", 1, path="pic.png")], [say("seen")]])
    try:
        h = make_session(tmp_path, srv.url)
        result = subprocess.run(
            [sys.executable, "-I", "-S", str(h / "src" / "agent.py")], cwd=h,
            env={**os.environ, "FREEHAND_SESSION": str(h)}, capture_output=True, text=True, timeout=120)
        assert result.returncode == 0, result.stderr
        items = transcript(h)
        urls = [part.get("image_url") for item in items if item.get("role") == "user"
                for part in item.get("content", []) if isinstance(part, dict) and part.get("type") == "input_image"]
        assert urls == [image_data_url(png)]
        sent = srv.requests[1]["input"]
        sent_urls = [part.get("image_url") for item in sent if item.get("role") == "user"
                     for part in item.get("content", []) if isinstance(part, dict)
                     and part.get("type") == "input_image"]
        assert sent_urls == [urls[0]]
        record, = [row for row in journal_records(h, "tool_result")
                   if row.get("tool") == "view_image" and row.get("ok") is True]
        assert "attachments" not in record and "caption" not in record
        assert record["format"] == "PNG" and record["bytes"] == len(png)
        assert not [row for row in journal_records(h) if row.get("kind") == "image_storage"]
        assert not stored_webp_files(h)
    finally:
        srv.close()


def _manual_images(root):
    return journal_records(root, "manual_image")


def _user_image_urls(item):
    urls = []
    content = item.get("content")
    if not isinstance(content, list):
        return urls
    for part in content:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "input_image":
            urls.append(part.get("image_url"))
        elif part.get("type") == "image_url":
            raw = part.get("image_url")
            urls.append(raw.get("url") if isinstance(raw, dict) else raw)
    return urls


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
@pytest.mark.parametrize("mode", ["cold", "write_file"])
def test_manual_edit_webp_binding_and_history_after_acceptance(tmp_path, provider, mode):
    """A new inline edit image is stored as WebP with a manual ID, visible only after model acceptance."""
    old_png = make_png(2, 3, b"old-human")
    new_png = make_png(4, 5, b"manual-new")
    srv = _provider_server(provider, [])
    try:
        srv.script.append(lambda body: reply(provider, "seed reply"))
        root, agent = start_agent(tmp_path, provider, srv)
        old_part = {"type": "input_image", "image_url": image_data_url(old_png)}
        assert agent.submit("seed question", [old_part]) == ("replied", "seed reply")
        before_entry = read_meta(root)["user_origins"]["entries"][0]
        old_file = stored_webp_files(root)[0]
        old_bytes = old_file.read_bytes()
        state = {}
        if mode == "cold":
            items = read_transcript(root)
            items.append(user_item(provider, "manual request", [new_png]))
            write_transcript(root, items)
            assert agent.load_transcript_if_edited(when="between turns") is True
            manual_id = _manual_images(root)[0]["msg_id"]

            def read_manual(body):
                return tool_call(provider, "session_history", 1, msg_id=manual_id)

            def finish(body):
                state["payload"] = json.loads(last_tool_result(provider, body))
                state["replay"] = replay_items(provider, body, manual_id)
                return reply(provider, "second reply")

            srv.script.extend([read_manual, finish])
            assert agent.submit("second question") == ("replied", "second reply")
        else:
            def write_edit(body):
                items = read_transcript(root)
                items.append(user_item(provider, "manual request", [new_png]))
                return tool_call(provider, "write_file", 1, description="Add manual image",
                                 path=str(root / "transcript.json"),
                                 content=json.dumps({"items": items}, ensure_ascii=False))

            def read_manual(body):
                state["manual_id"] = _manual_images(root)[0]["msg_id"]
                return tool_call(provider, "session_history", 2, msg_id=state["manual_id"])

            def finish(body):
                state["payload"] = json.loads(last_tool_result(provider, body))
                state["replay"] = replay_items(provider, body, state["manual_id"])
                return reply(provider, "second reply")

            srv.script.extend([write_edit, read_manual, finish])
            assert agent.submit("second question") == ("replied", "second reply")
            manual_id = state["manual_id"]

        events = _manual_images(root)
        assert len(events) == 1 and events[0]["msg_id"] == manual_id
        ref, = events[0]["attachments"]
        assert ref["msg_id"] == manual_id and ref["path"] == "images/0002.webp"
        assert (ref["width"], ref["height"]) == (4, 5)
        assert ref["sha256"] == sha256_bytes(expected_webp(new_png))
        files = stored_webp_files(root)
        assert [path.name for path in files] == ["0001.webp", "0002.webp"]
        assert files[0].read_bytes() == old_bytes
        assert files[1].read_bytes() == expected_webp(new_png)
        payload = state["payload"]
        assert payload["status"] == "ok" and len(payload["messages"]) == 1
        row = payload["messages"][0]
        assert row["kind"] == "manual_image" and row["msg_id"] == manual_id
        assert f"[image msg_id={manual_id} images/0002.webp 4x5]" in row["text"]
        assert len(state["replay"]) == 1 and state["replay"][0][1] == [expected_webp(new_png)]
        items = read_transcript(root)
        seed = next(item for item in items if item.get("role") == "user" and item.get("content") and
                    "seed question" in json.dumps(item.get("content"), ensure_ascii=False))
        assert decoded_image_bytes(seed["content"]) == [expected_webp(old_png)]
        edited = next(item for item in items if item.get("role") == "user"
                      and "manual request" in json.dumps(item.get("content"), ensure_ascii=False))
        assert decoded_image_bytes(edited["content"]) == [expected_webp(new_png)]
        edited_text = json.dumps(edited["content"], ensure_ascii=False)
        assert image_data_url(new_png) not in edited_text and image_data_url(old_png) not in edited_text
        meta_text = (root / ".state" / "meta.json").read_text(encoding="utf-8")
        meta = read_meta(root)
        entries = meta["user_origins"]["entries"]
        assert len(entries) == 2
        assert entries[0]["msg_id"] == before_entry["msg_id"]
        assert entries[0]["attachments"] == before_entry["attachments"]
        assert all(entry["msg_id"] != manual_id for entry in entries)
        assert meta["manual_images"] == [{"msg_id": manual_id, "sha256": sha256_bytes(expected_webp(new_png)),
                                          "rank": 0}]
        assert "pending_manual_images" not in meta
        assert "manual request" not in meta_text and base64.b64encode(new_png).decode() not in meta_text
        assert "manual request" not in json.dumps(events, ensure_ascii=False)
        assert len(journal_records(root, "user")) == 2
    finally:
        srv.close()


@pytest.mark.parametrize("status,error", [
    (400, {"error": {"message": "invalid request"}}),
    (422, {"error": {"message": "Failed to deserialize the JSON body: messages[1].content: missing field `url`"}}),
])
@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_manual_edit_rejection_rolls_back_and_hides_image(tmp_path, provider, status, error):
    """A provider rejection restores the accepted transcript and keeps the pending manual image unreadable."""
    png = make_png(3, 4, b"rejected-edit")
    srv = _provider_server(provider, [])
    try:
        srv.script.append(lambda body: reply(provider, "seed"))
        root, agent = start_agent(tmp_path, provider, srv)
        assert agent.submit("seed question") == ("replied", "seed")
        items = read_transcript(root)
        items.append(user_item(provider, "REJECTED_MANUAL_TEXT", [png]))
        write_transcript(root, items)
        assert agent.load_transcript_if_edited(when="between turns") is True
        manual_id = _manual_images(root)[0]["msg_id"]
        assert read_meta(root).get("pending_manual_images") == [manual_id]
        srv.script.extend([("error", status, error), lambda body: reply(provider, "recovered")])
        assert agent.submit("trigger rejection") == ("replied", "recovered")
        items = read_transcript(root)
        serialized = json.dumps(items, ensure_ascii=False)
        assert "REJECTED_MANUAL_TEXT" not in serialized and image_data_url(png) not in serialized
        assert "trigger rejection" in serialized
        assert any(record.get("kind") == "transcript_revert" for record in journal_records(root))
        accepted = [record.get("accepted_images") for record in journal_records(root, "model_call")]
        assert all(not record or manual_id not in record for record in accepted)
        meta = read_meta(root)
        assert not meta.get("pending_manual_images")
        assert manual_id not in [entry.get("msg_id") for entry in meta.get("manual_images", [])]
        entries = meta["user_origins"]["entries"]
        assert len(entries) == 2 and all(entry["msg_id"] != manual_id for entry in entries)
        payloads = submit_history(agent, srv, provider,
                                  [{"msg_id": manual_id}, {"query": "REJECTED_MANUAL_TEXT"}])
        assert payloads[0]["status"] == "error"
        assert payloads[1]["status"] == "ok" and payloads[1]["messages"] == []
    finally:
        srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_manual_edit_undecodable_header_stays_native_without_anchor(tmp_path, provider):
    """A damaged image header remains the provider's native input and gets no fictional image ID."""
    broken = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
    srv = _provider_server(provider, [])
    try:
        srv.script.append(lambda body: reply(provider, "seed"))
        root, agent = start_agent(tmp_path, provider, srv)
        assert agent.submit("seed question") == ("replied", "seed")
        items = read_transcript(root)
        items.append(user_item(provider, "broken header", [broken]))
        write_transcript(root, items)
        assert agent.load_transcript_if_edited(when="between turns") is True
        assert not _manual_images(root) and not stored_webp_files(root)
        assert image_data_url(broken) in json.dumps(read_transcript(root), ensure_ascii=False)
        srv.script.append(lambda body: reply(provider, "accepted native"))
        assert agent.submit("continue") == ("replied", "accepted native")
        body_json = json.dumps(request_items(provider, srv.requests[-1]), ensure_ascii=False)
        assert image_data_url(broken) in body_json
    finally:
        srv.close()


def test_manual_edit_safety_limit_rejects_without_raw_fallback(tmp_path):
    """A declared image above the safety pixel limit is refused instead of sent raw."""
    source = bytearray(make_png(2, 3, b"bomb"))
    source[16:20] = (8000).to_bytes(4, "big")
    source[20:24] = (8000).to_bytes(4, "big")
    bomb = bytes(source)
    srv = FakeResponses([])
    try:
        srv.script.append(lambda body: reply(RESPONSES, "seed"))
        root, agent = start_agent(tmp_path, RESPONSES, srv)
        assert agent.submit("seed question") == ("replied", "seed")
        items = read_transcript(root)
        items.append(user_item(RESPONSES, "bomb image", [bomb]))
        write_transcript(root, items)
        with pytest.raises(SessionConfigError):
            agent.load_transcript_if_edited(when="between turns")
        assert not _manual_images(root) and not stored_webp_files(root)
        assert not read_meta(root).get("pending_manual_images")
    finally:
        srv.close()


def test_web_upload_rejects_bomb_image_and_four_megabyte_limit(tmp_path):
    """The Web upload boundary keeps its 4 MB limit and rejects unsafe headers before any session input."""
    source = bytearray(make_png(2, 3, b"bomb"))
    source[16:20] = (8000).to_bytes(4, "big")
    source[20:24] = (8000).to_bytes(4, "big")
    srv = FakeResponses([])
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, RESPONSES, srv)
        status, body = client.request(f"/api/sessions/{sid}/message",
                                      {"text": "bomb", "images": _upload(bytes(source))})
        assert status == 400 and "error" in body
        huge = b"\x89PNG\r\n\x1a\n" + b"\x00" * (4_000_001 - 8)
        status, body = client.request(f"/api/sessions/{sid}/message",
                                      {"text": "huge", "images": _upload(huge)})
        assert status == 413 and "error" in body
        assert srv.requests == [] and not _manual_images(root) and not stored_webp_files(root)
        assert not [record for record in journal_records(root) if record.get("kind") in ("user", "image_storage")]
    finally:
        if client is not None:
            client.close()
        srv.close()


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_external_and_local_mixed_keep_order_through_compact(tmp_path, provider):
    """An external reference stays verbatim in order beside local attachment links during compact."""
    url = "https://example.invalid/remote.png"
    png = make_png(3, 4, b"mixed")
    srv = _provider_server(provider, [])
    try:
        srv.script.append(lambda body: reply(provider, "mixed answer"))
        root, agent = start_agent(tmp_path, provider, srv)
        images = [{"type": "input_image", "image_url": url},
                  {"type": "input_image", "image_url": image_data_url(png)}]
        assert agent.submit("mixed message", images) == ("replied", "mixed answer")
        event = next(record for record in journal_records(root, "user") if record.get("kind") == "user")
        assert event["images"] == 2 and event["external_images"] == 1
        assert len(event["attachments"]) == 1 and url not in json.dumps(event, ensure_ascii=False)
        assert url not in (root / ".state" / "meta.json").read_text(encoding="utf-8")
        item = next(entry for entry in read_transcript(root) if entry.get("role") == "user")
        local_url = "data:image/webp;base64," + base64.b64encode(expected_webp(png)).decode()
        assert _user_image_urls(item) == [url, local_url]

        state = {}

        def compact_call(body):
            return tool_call(provider, "checkpoint", 2, action="compact", keep_recent_turns=0)

        def compact_done(body):
            state["receipt"] = checkpoint_receipt(last_tool_result(provider, body))
            state["body"] = body
            return reply(provider, "compacted")

        srv.script.extend([compact_call, compact_done])
        assert agent.submit("compact it") == ("replied", "compacted")
        assert state["receipt"]["status"] == "ok"
        items = read_transcript(root)
        mixed = next(entry for entry in items if entry.get("role") == "user"
                     and "mixed message" in json.dumps(entry.get("content"), ensure_ascii=False))
        serialized = json.dumps(mixed, ensure_ascii=False)
        reference = f"[image msg_id={event['msg_id']} images/0001.webp 3x4]"
        assert url in serialized and reference in serialized and local_url not in serialized
        assert serialized.index(url) < serialized.index(reference)
        assert decoded_image_bytes(mixed["content"]) == []
        assert url not in (root / ".state" / "meta.json").read_text(encoding="utf-8")
        request_text = json.dumps(request_items(provider, state["body"]), ensure_ascii=False)
        assert url in request_text and reference in request_text and local_url not in request_text
    finally:
        srv.close()
