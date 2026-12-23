"""R.5b journal recovery: confirmed final records without LF, Web handoff and next real turns."""
from __future__ import annotations

import base64
import builtins
import json
import os
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import pytest

from edit_helpers import (decoded_image_bytes, expected_webp, journal_records, make_png, read_transcript,
                          user_item, write_transcript)
from fakes import FakeResponses, make_session, say
from r5b_helpers import RESPONSES, item_text, request_items, send, start_web
from freehand.runtime.agent import Agent
from test_server import Client
from waiting import wait_until


@contextmanager
def _partial_journal_write(journal, kind, mode="complete"):
    """Fail a real journal append after writing a chosen final record without its LF."""
    real_open = builtins.open
    target = Path(journal).resolve()
    state = {"armed": True}
    failed = []

    class _Partial:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._inner.close()
            return False

        def tell(self):
            return self._inner.tell()

        def write(self, text):
            if state["armed"] and text.endswith("\n"):
                raw = text[:-1]
                try:
                    event = json.loads(raw)
                except ValueError:
                    event = None
                if isinstance(event, dict) and event.get("kind") == kind:
                    state["armed"] = False
                    if mode == "truncated":
                        raw = raw[: max(1, len(raw) // 2)]
                    elif mode == "foreign":
                        event = {**event, "foreign": True}
                        raw = json.dumps(event, ensure_ascii=False)
                    self._inner.write(raw)
                    self._inner.flush()
                    failed.append(event)
                    raise OSError("simulated journal write failure before LF")
            return self._inner.write(text)

    def patched(file, mode="r", *args, **kwargs):
        stream = real_open(file, mode, *args, **kwargs)
        if state["armed"] and isinstance(file, (str, os.PathLike)) and "a" in mode and "b" not in mode:
            try:
                matches = Path(file).resolve() == target
            except OSError:
                matches = False
            if matches:
                return _Partial(stream)
        return stream

    builtins.open = patched
    try:
        yield failed
    finally:
        builtins.open = real_open


def _mux_hello(client, sid, event_cursor, jobs_cursor):
    status, body = client.request("/api/events/ticket", {
        "sessions": {sid: {"event_cursor": event_cursor, "jobs_cursor": jobs_cursor}}})
    assert status == 200, body
    url = client.base + "/api/events?" + urllib.parse.urlencode({"ticket": body["ticket"]})
    with urllib.request.urlopen(url, timeout=10) as response:
        lines = []
        while True:
            raw = response.readline()
            if not raw:
                break
            line = raw.decode("utf-8").rstrip("\r\n")
            if not line:
                if lines:
                    break
                continue
            lines.append(line)
    data = [line[6:] for line in lines if line.startswith("data: ")]
    assert len(data) == 1, lines
    return json.loads(data[0])


def _files(root):
    names = ("transcript.json", ".state/meta.json", ".state/transcript.last_good.json", "messages.json",
             "checkpoints.json")
    return {name: (root / name).read_bytes() if (root / name).is_file() else None for name in names}


def test_rewind_commit_without_final_lf_is_published_and_next_append_works(tmp_path):
    """A complete rewind record written before an OSError and LF is committed; the next append stays valid."""
    srv = FakeResponses([[say("first answer")], [say("second answer")], [say("third answer")]])
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, RESPONSES, srv)
        send(client, sid, seen, "first question")
        send(client, sid, seen, "second question")
        journal = root / "log" / "journal.jsonl"
        with _partial_journal_write(journal, "rewind") as failed:
            status, body = client.request(f"/api/sessions/{sid}/rewind", {"n": 1, "what": "conversation"})
        assert len(failed) == 1
        assert status == 200 and body["conversation"] is True and body["text"] == "second question"
        raw = journal.read_bytes()
        assert not raw.endswith(b"\n")
        marker = json.loads(raw.rsplit(b"\n", 1)[-1])
        assert marker["kind"] == "rewind" and marker["users"] == 1
        items = read_transcript(root)
        users = [item_text(item) for item in items if item.get("role") == "user"]
        assert any(text.endswith("first question") for text in users)
        assert not any("second question" in text for text in users)
        assert not any(item.get("role") == "assistant" and item_text(item) == "second answer" for item in items)
        send(client, sid, seen, "third question")
        parsed = journal_records(root)
        rewind_rows = [row for row in parsed if row.get("kind") == "rewind"]
        assert len(rewind_rows) == 1 and rewind_rows[0]["users"] == 1
        assert journal.read_bytes().endswith(b"\n")
        wire = json.dumps(request_items(RESPONSES, srv.requests[-1]), ensure_ascii=False)
        assert "third question" in wire and "first question" in wire and "first answer" in wire
        assert "second question" not in wire and "second answer" not in wire
    finally:
        if client is not None:
            client.close()
        srv.close()


@pytest.mark.parametrize("mode", ["truncated", "foreign"])
def test_rewind_rejects_unconfirmed_final_journal_tail(tmp_path, mode):
    """A truncated or foreign final record without LF is uncertain: rewind refuses and restores files."""
    srv = FakeResponses([[say("first answer")], [say("second answer")]])
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, RESPONSES, srv)
        send(client, sid, seen, "first question")
        send(client, sid, seen, "second question")
        journal = root / "log" / "journal.jsonl"
        before = _files(root)
        journal_before = journal.read_bytes()
        with _partial_journal_write(journal, "rewind", mode) as failed:
            status, body = client.request(f"/api/sessions/{sid}/rewind", {"n": 1, "what": "conversation"})
        assert len(failed) == 1
        assert status == 409 and body.get("code") == "refused", (status, body)
        assert _files(root) == before
        assert journal.read_bytes().startswith(journal_before)
        assert not journal.read_bytes().endswith(b"\n")
        items = read_transcript(root)
        assert any(item.get("role") == "user" and "second question" in item_text(item) for item in items)
    finally:
        if client is not None:
            client.close()
        srv.close()


def test_submit_with_image_after_complete_user_json_without_lf(tmp_path):
    """A complete user attachment record written before an OSError and LF is accepted; the image stays."""
    png = make_png(2, 3, b"r5b-recovery")
    encoded = base64.b64encode(png).decode("ascii")
    srv = FakeResponses([[say("image reply")]])
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, RESPONSES, srv)
        journal = root / "log" / "journal.jsonl"
        with _partial_journal_write(journal, "user") as failed:
            send(client, sid, seen, "picture request", images=[{"name": "pic.png", "data": encoded}])
        assert len(failed) == 1
        wire = json.dumps(srv.requests[0], ensure_ascii=False)
        assert "picture request" in wire and "data:image/webp;base64," in wire
        items = read_transcript(root)
        user = next(item for item in items if item.get("role") == "user" and "picture request" in item_text(item))
        assert decoded_image_bytes(user["content"]) == [expected_webp(png)]
        events = [row for row in journal_records(root, "user") if row.get("display") == "picture request"]
        assert len(events) == 1 and events[0]["attachments"]
        stored = root / events[0]["attachments"][0]["path"]
        assert stored.is_file() and stored.read_bytes() == expected_webp(png)
        assert journal.read_bytes().endswith(b"\n")
    finally:
        if client is not None:
            client.close()
        srv.close()


def test_submit_with_image_rejects_truncated_user_json_without_lf(tmp_path):
    """A truncated attachment record without LF is uncertain: no model call, files kept for recovery."""
    png = make_png(2, 3, b"r5b-truncated")
    encoded = base64.b64encode(png).decode("ascii")
    srv = FakeResponses([[say("never sent")]])
    client = None
    try:
        client, sid, root, seen = start_web(tmp_path, RESPONSES, srv)
        journal = root / "log" / "journal.jsonl"
        with _partial_journal_write(journal, "user", "truncated") as failed:
            send(client, sid, seen, "truncated request", images=[{"name": "pic.png", "data": encoded}])
        assert len(failed) == 1
        assert srv.requests == []
        assert len(list((root / "images").glob("*.webp"))) == 1
        returned = [event for event in seen if event.get("type") == "returned"]
        assert len(returned) == 1 and returned[0]["texts"] == ["truncated request"]
        transcript = root / "transcript.json"
        if transcript.is_file():
            assert "truncated request" not in transcript.read_text(encoding="utf-8")
    finally:
        if client is not None:
            client.close()
        srv.close()


def test_two_controller_rewind_handoff_without_final_lf(tmp_path):
    """A completed rewind record without LF reaches the second controller once and restores fresh context."""
    srv = FakeResponses([[say("first answer")], [say("after answer")]])
    client_a = client_b = None
    try:
        client_a, sid, root, seen = start_web(tmp_path, RESPONSES, srv)
        send(client_a, sid, seen, "first question")
        status, before = client_a.request(f"/api/sessions/{sid}")
        assert status == 200 and before["history"]
        event_before, jobs_before = before["event_cursor"], before["jobs_cursor"]
        client_b = Client(tmp_path / "second")
        assert client_b.request(f"/api/sessions/{sid}")[0] == 200
        journal = root / "log" / "journal.jsonl"
        with _partial_journal_write(journal, "rewind") as failed:
            status, body = client_b.request(f"/api/sessions/{sid}/rewind", {"n": 0, "what": "conversation"})
        assert len(failed) == 1
        assert status == 200 and body["conversation"] is True, (status, body)
        wait_until(lambda: client_a.request(f"/api/sessions/{sid}")[1].get("history") == [],
                   20.0, "the second controller to take up the rewind")
        status, after = client_a.request(f"/api/sessions/{sid}")
        assert status == 200 and after["history"] == []
        assert after["jobs_cursor"] == jobs_before + 1
        hello = _mux_hello(client_a, sid, event_before, jobs_before)
        assert hello["session_id"] == sid and hello["events_resync"] is True and hello["jobs_resync"] is True
        assert hello["events_resumed"] is False and hello["jobs_resumed"] is False
        send(client_a, sid, seen, "after rewind")
        status, final = client_a.request(f"/api/sessions/{sid}")
        assert status == 200 and final["jobs_cursor"] == jobs_before + 1
        wire = json.dumps(request_items(RESPONSES, srv.requests[-1]), ensure_ascii=False)
        assert "after rewind" in wire and "<context>" in wire
        assert "first question" not in wire and "first answer" not in wire
        parsed = journal_records(root)
        assert sum(row.get("kind") == "rewind" and row.get("users") == 0 for row in parsed) == 1
        assert sum(row.get("kind") == "user" and row.get("display") == "after rewind" for row in parsed) == 1
    finally:
        if client_a is not None:
            client_a.close()
        if client_b is not None:
            client_b.close()
        srv.close()


@pytest.mark.parametrize("repair", [False, True], ids=["still-broken", "transient-valid"])
def test_cold_invalid_pending_draft_reverts_only_when_lease_holder_confirms(tmp_path, repair):
    """A passive reader keeps a cold invalid pending draft unconfirmed until its lease holder rechecks."""
    srv = FakeResponses([[say("seed answer")],
                         ("error", 403, {"error": {"code": "permission_error", "message": "forbidden"}})])
    try:
        h = make_session(tmp_path, srv.url, status_line=False)
        owner = Agent(h)
        owner.log_to_stderr = False
        owner.start()
        try:
            assert owner.submit("seed question") == ("replied", "seed answer")
            accepted = read_transcript(h)
            write_transcript(h, [*accepted, user_item(RESPONSES, "pending edit")])
            assert owner.submit("next question")[0] == "error"
        finally:
            owner.cancel()
        assert json.loads((h / ".state" / "meta.json").read_text(encoding="utf-8"))["transcript_edit_pending"] is True
        assert journal_records(h, "transcript_revert") == []
        last_good_items = json.loads((h / ".state" / "transcript.last_good.json").read_text(
            encoding="utf-8"))["items"]
        draft_bytes = (h / "transcript.json").read_bytes()
        (h / "transcript.json").write_text("{broken", encoding="utf-8")
        with owner.submission():
            passive = Agent(h)
            passive.log_to_stderr = False
            passive.start()
            assert journal_records(h, "transcript_revert") == []
            assert passive.items == last_good_items
            if repair:
                (h / "transcript.json").write_bytes(draft_bytes)
        with passive.submission():
            pass
        reverts = journal_records(h, "transcript_revert")
        if repair:
            assert reverts == []
            assert passive.edited_pending is True
            assert "pending edit" in json.dumps(passive.items, ensure_ascii=False)
        else:
            assert len(reverts) == 1 and reverts[0].get("reason") == "invalid_transcript"
            assert passive.edited_pending is False
            assert passive.items == last_good_items
    finally:
        srv.close()
