"""Checkpoint compacted-usage accounting through the real Agent, Controller, HTTP API and SSE.

Independent oracle: savings are bounded from the known ASCII volume removed from the wire transcript (about four
characters per token, 1500 tokens per image), never copied from journal fields or implementation formulas.
"""
from __future__ import annotations

import base64
import json
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

from checkpoint_usage_helpers import (append_journal, chat_checkpoint, checkpoint_call, checkpoint_journal_row,
                                      configure_chat, configure_responses, journal, read_items, receipt_payload,
                                      session_id, state_of, text_token_bounds, write_items)
from test_reborn_r5b_images import _noisy_png
from fake_providers import FakeChat
from fakes import FakeResponses, call, say
from freehand import session
from freehand.runtime import providers
from freehand.runtime.agent import Agent
from waiting import wait_until
from test_server import Client

RESPONSES = providers.RESPONSES
CHAT = providers.CHAT


def _client(tmp_path, srv, provider=RESPONSES, **settings) -> Client:
    if provider == CHAT:
        configure_chat(srv.url, **settings)
    else:
        configure_responses(srv.url, **settings)
    client = Client(tmp_path / "project")
    session.set_trust(client.hub.cwd, True)
    return client


def _open(client) -> tuple[str, str, list[dict]]:
    sid = session_id(client)
    seen: list[dict] = []
    client.events(sid, seen)
    return sid, f"/api/sessions/{sid}", seen


def _idle(seen: list[dict]) -> int:
    return sum(event.get("type") == "idle" for event in seen)


def _send(client, at: str, seen: list[dict], text: str, idle: int, timeout: int = 20) -> None:
    status, body = client.request(at + "/message", {"text": text})
    assert status == 200 and body == {"result": "started"}, (status, body)
    wait_until(lambda: _idle(seen) >= idle, timeout=timeout, what=f"turn {idle} to end")


def _folder(sid: str):
    return session.sessions_dir() / sid


def _accepted(state: dict, bounds: tuple[int, int]) -> None:
    low, high = bounds
    assert low <= state["compacted_tokens"] <= high, state
    assert state["compacted_checkpoints"] == 1, state


def test_pending_checkpoint_survives_a_failure_and_counts_once_on_retry_or_next_turn(tmp_path, isolated_home):
    long_reply = "y" * 4000
    srv = FakeResponses([
        [say(long_reply)],
        [checkpoint_call(1)],
        ("error", 403, {"error": {"code": "permission_error", "message": "forbidden"}}),
        [say("recovered after retry")],
        [say("after another turn")],
    ])
    client = _client(tmp_path, srv)
    try:
        sid, at, seen = _open(client)
        _send(client, at, seen, "first", 1)
        assert state_of(client, at)["compacted_tokens"] == 0
        _send(client, at, seen, "second", 2)
        wait_until(lambda: state_of(client, at).get("retry_id"), timeout=10, what="the failed turn")
        pending = state_of(client, at)
        assert pending["compacted_tokens"] == 0 and pending["compacted_checkpoints"] == 0, pending
        assert pending["retry_id"]

        status, retry = client.request(at + "/retry", {"retry_id": pending["retry_id"]})
        assert status == 200 and retry == {"result": "started"}, retry
        wait_until(lambda: _idle(seen) >= 3 and not state_of(client, at)["busy"], timeout=20,
                   what="the retried turn")
        accepted = state_of(client, at)
        _accepted(accepted, text_token_bounds(len(long_reply), low=0.9, high=1.15))
        saved = accepted["compacted_tokens"]

        _send(client, at, seen, "third", 4)
        later = state_of(client, at)
        assert (later["compacted_tokens"], later["compacted_checkpoints"], later["compacted_items"]) == (
            saved, 1, accepted["compacted_items"]), later
        # * A retry and later turns send the compacted history, proving acceptance came from the model request.
        for index in (2, 3, 4):
            sent = json.dumps(srv.requests[index]["input"])
            assert long_reply not in sent and "short summary" in sent
    finally:
        client.close()
        srv.close()


def test_rejected_checkpoint_and_rewind_before_acceptance_are_not_counted(tmp_path, isolated_home):
    long_reply = "z" * 4000
    srv = FakeResponses([
        [say(long_reply)],
        [checkpoint_call(1)],
        ("error", 400, {"error": {"code": "invalid_request_error", "message": "Invalid input format."}}),
        [say("after rollback")],
        [checkpoint_call(2)],
        ("error", 403, {"error": {"code": "permission_error", "message": "forbidden"}}),
        [say("after rewind")],
    ])
    client = _client(tmp_path, srv)
    try:
        sid, at, seen = _open(client)
        _send(client, at, seen, "first", 1)
        _send(client, at, seen, "second", 2)
        state = state_of(client, at)
        assert state["compacted_tokens"] == 0 and state["compacted_checkpoints"] == 0, state
        assert long_reply in json.dumps(srv.requests[3]["input"])
        assert long_reply in json.dumps(read_items(_folder(sid)), ensure_ascii=False)

        # * A non-rollback error keeps the checkpoint pending until acceptance; a rewind discards it unused.
        _send(client, at, seen, "third", 3)
        wait_until(lambda: state_of(client, at).get("retry_id"), timeout=10, what="the failed checkpoint turn")
        rewind = client.request(at + "/rewind", {"n": 2, "what": "conversation"})
        assert rewind[0] == 200, rewind
        after_rewind = state_of(client, at)
        assert after_rewind["compacted_tokens"] == 0 and after_rewind["compacted_checkpoints"] == 0
        _send(client, at, seen, "fourth", 4)
        final = state_of(client, at)
        assert final["compacted_tokens"] == 0 and final["compacted_checkpoints"] == 0, final
    finally:
        client.close()
        srv.close()


def test_late_rewind_does_not_subtract_accepted_checkpoint_savings(tmp_path, isolated_home):
    long_reply = "w" * 4000
    srv = FakeResponses([
        [say(long_reply)],
        [checkpoint_call(1)],
        [say("accepted checkpoint")],
        [say("after late rewind")],
    ])
    client = _client(tmp_path, srv)
    try:
        sid, at, seen = _open(client)
        _send(client, at, seen, "first", 1)
        _send(client, at, seen, "second", 2)
        accepted = state_of(client, at)
        _accepted(accepted, text_token_bounds(len(long_reply), low=0.9, high=1.15))
        saved = accepted["compacted_tokens"]

        status, body = client.request(at + "/rewind", {"n": 1, "what": "conversation"})
        assert status == 200, body
        assert state_of(client, at)["compacted_tokens"] == saved
        _send(client, at, seen, "again", 3)
        later = state_of(client, at)
        assert later["compacted_tokens"] == saved and later["compacted_checkpoints"] == 1, later
        assert long_reply not in json.dumps(srv.requests[3]["input"])
    finally:
        client.close()
        srv.close()


def test_incomplete_model_reply_accepts_pending_checkpoint(tmp_path, isolated_home):
    long_reply = "i" * 4000
    srv = FakeChat([
        {"content": long_reply},
        chat_checkpoint(),
        {"content": "half a reply", "finish_reason": "length"},
        {"content": "whole answer"},
    ])
    client = _client(tmp_path, srv, CHAT)
    try:
        sid, at, seen = _open(client)
        _send(client, at, seen, "first", 1)
        _send(client, at, seen, "second", 2)
        state = state_of(client, at)
        _accepted(state, text_token_bounds(len(long_reply), low=0.9, high=1.15))
        statuses = [row.get("status") for row in journal(_folder(sid), "model_call")]
        assert "incomplete" in statuses, statuses
        assert long_reply not in json.dumps(srv.requests[2]["messages"])
        _send(client, at, seen, "third", 3)
        assert state_of(client, at)["compacted_tokens"] == state["compacted_tokens"]
    finally:
        client.close()
        srv.close()


def test_chat_checkpoint_estimate_ignores_reasoning_filtered_from_the_wire(tmp_path, isolated_home):
    long_reply = "c" * 4000
    reasoning = "R" * 30_000
    srv = FakeChat([
        {"content": long_reply, "reasoning": reasoning},
        chat_checkpoint(),
        {"content": "after chat checkpoint"},
    ])
    client = _client(tmp_path, srv, CHAT)
    try:
        sid, at, seen = _open(client)
        _send(client, at, seen, "first", 1)
        folder = _folder(sid)
        stored = json.dumps(read_items(folder), ensure_ascii=False)
        assert reasoning in stored and long_reply in stored
        _send(client, at, seen, "second", 2)
        state = state_of(client, at)
        _accepted(state, text_token_bounds(len(long_reply), low=0.9, high=1.15))
        assert state["compacted_tokens"] < len(reasoning) // 4
        assert reasoning not in json.dumps(srv.requests[1]["messages"])
        assert reasoning not in json.dumps(srv.requests[2]["messages"])
        row = checkpoint_journal_row(folder)
        payload = receipt_payload(row)
        assert payload["status"] == "ok" and payload["compacted_items"] >= 1
        assert state["compacted_items"] == payload["compacted_items"]
        assert set(payload) == {"status", "compacted_items", "blocks"} and payload["blocks"] == []
        assert reasoning not in json.dumps(row, ensure_ascii=False)
        assert len(json.dumps(row, ensure_ascii=False)) < 1000
    finally:
        client.close()
        srv.close()


def test_responses_checkpoint_estimate_ignores_unsent_ids_and_images_and_receipt_is_small(tmp_path, isolated_home):
    long_reply = "q" * 4000
    huge_id = "huge-id-" + "i" * 20_000
    image_data = _noisy_png(240, 180, b"checkpoint")
    reply_item = {**say(long_reply), "id": huge_id}
    srv = FakeResponses([
        [call("view_image", 1, path="pic.png")],
        [reply_item],
        [checkpoint_call(1)],
        [say("accepted with filtered image")],
    ])
    client = _client(tmp_path, srv)
    try:
        (client.hub.cwd / "pic.png").write_bytes(image_data)
        sid, at, seen = _open(client)
        _send(client, at, seen, "look at the picture", 1)
        folder = _folder(sid)
        stored = json.dumps(read_items(folder), ensure_ascii=False)
        assert huge_id in stored and "data:image/webp;base64" in stored
        # * What actually goes on the Responses wire never includes the unsent API item id.
        assert huge_id not in json.dumps(srv.requests[1]["input"])

        _send(client, at, seen, "compact the picture history", 2)
        # * The full pre-checkpoint request carries the reply and image while still filtering the unsent id.
        pre_checkpoint = json.dumps(srv.requests[2]["input"], ensure_ascii=False)
        assert long_reply in pre_checkpoint and "data:image/webp;base64" in pre_checkpoint
        assert huge_id not in pre_checkpoint
        state = state_of(client, at)
        expected_low = 1500 + int(len(long_reply) * 0.85 / 4)
        expected_high = 1500 + int(len(long_reply) * 1.25 / 4) + 400
        _accepted(state, (expected_low, expected_high))
        assert state["compacted_tokens"] < len(image_data) // 4
        assert state["compacted_tokens"] < len(huge_id) // 4
        after = json.dumps(srv.requests[3]["input"])
        assert huge_id not in after and "data:image/webp;base64" not in after and long_reply not in after

        row = checkpoint_journal_row(folder)
        payload = receipt_payload(row)
        assert payload["status"] == "ok" and payload["compacted_items"] >= 1
        assert state["compacted_items"] == payload["compacted_items"]
        assert set(payload) == {"status", "compacted_items", "blocks", "updated_images"}
        assert payload["blocks"] == [] and payload["updated_images"] == 1
        row_text = json.dumps(row, ensure_ascii=False)
        assert huge_id not in row_text and "data:image" not in row_text
        assert len(row_text) < 1200
    finally:
        client.close()
        srv.close()


def test_zero_removed_item_image_compaction_counts_after_acceptance(tmp_path, isolated_home):
    """A real compact that only rewrites an old image to a link must still be counted from its proven reduction."""
    srv = FakeResponses([
        ("error", 403, {"error": {"code": "permission_error", "message": "forbidden"}}),
        [call("checkpoint", 1, action="compact", keep_recent_turns=1)],
        [say("after image compact")],
    ])
    client = _client(tmp_path, srv, status_line=False)
    png = _noisy_png(80, 80, b"f2-image")
    try:
        sid, at, seen = _open(client)
        upload = [{"name": "pic.png", "data": base64.b64encode(png).decode()}]
        status, body = client.request(at + "/message", {"text": "image question", "images": upload})
        assert status == 200 and body == {"result": "started"}, (status, body)
        wait_until(lambda: _idle(seen) >= 1 and not state_of(client, at)["busy"],
                   timeout=20, what="the failed image turn")
        _send(client, at, seen, "second question", 2)
        wait_until(lambda: _idle(seen) >= 2 and state_of(client, at)["model_calls"] == 2
                   and not state_of(client, at)["busy"], timeout=20, what="the image compact acceptance")
        folder = _folder(sid)
        row = checkpoint_journal_row(folder)
        payload = receipt_payload(row)
        assert payload["status"] == "ok" and payload["compacted_items"] == 0
        assert payload["blocks"] == [] and payload["updated_images"] == 1, payload
        assert row["tokens_before"] > row["tokens_after_est"], row
        state = state_of(client, at)
        assert state["compacted_checkpoints"] == 1, state
        assert state["compacted_items"] == 0, state
        assert 1000 <= state["compacted_tokens"] <= 1600, state
    finally:
        client.close()
        srv.close()


@contextmanager
def _pending_after_stop(tmp_path, long_reply: str, tail: list):
    received, release = threading.Event(), threading.Event()

    def held(_body):
        received.set()
        assert release.wait(20)
        return [say("never accepted")]

    srv = FakeResponses([[say(long_reply)], [checkpoint_call(1)], held, *tail])
    client = None
    try:
        client = _client(tmp_path, srv)
        sid, at, seen = _open(client)
        _send(client, at, seen, "first", 1)
        status, body = client.request(at + "/message", {"text": "second"})
        assert status == 200 and body == {"result": "started"}, body
        assert received.wait(15), "the follow-up model request did not arrive"
        assert client.request(at + "/interrupt", {})[0] == 200
        wait_until(lambda: _idle(seen) >= 2 and not state_of(client, at)["busy"], timeout=15,
                   what="the stopped turn")
        release.set()
        yield srv, client, sid, at, seen
    finally:
        release.set()
        if client is not None:
            client.close()
        srv.close()


def test_pending_checkpoint_survives_shared_shell_and_neutral_rewrite(tmp_path, isolated_home):
    long_reply = "s" * 4000
    with _pending_after_stop(tmp_path, long_reply, [[say("after shell and rewrite")]]) as (srv, client, sid,
                                                                                             at, seen):
        folder = _folder(sid)
        assert state_of(client, at)["compacted_tokens"] == 0
        marker = "shared-context-" + "O" * 4000
        status, shell = client.request(at + "/shell", {"command": f"echo {marker}"})
        assert status == 200 and shell.get("shared") is True, shell
        assert marker in shell.get("output", "")
        assert marker in json.dumps(read_items(folder), ensure_ascii=False)

        items = read_items(folder)
        # * Reformatting changes whitespace only, so the pending checkpoint must still match the draft.
        write_items(folder, items, indent=2)
        assert read_items(folder) == items

        _send(client, at, seen, "continue after the shell command", 3)
        state = state_of(client, at)
        _accepted(state, text_token_bounds(len(long_reply), low=0.9, high=1.15))
        sent = json.dumps(srv.requests[3]["input"], ensure_ascii=False)
        assert marker in sent and "short summary" in sent and long_reply not in sent


def test_pending_checkpoint_partial_restore_lowers_savings(tmp_path, isolated_home):
    long_reply = "p" * 8000
    partial = "restored-" + "R" * 2999
    with _pending_after_stop(tmp_path, long_reply, [[say("after partial restore")]]) as (srv, client, sid,
                                                                                          at, seen):
        folder = _folder(sid)
        assert state_of(client, at)["compacted_tokens"] == 0
        items = read_items(folder)
        items.append({"type": "message", "role": "assistant", "id": "restored_partial",
                      "content": [{"type": "output_text", "text": partial, "annotations": []}]})
        write_items(folder, items)
        _send(client, at, seen, "continue after restoring part of the data", 3)
        state = state_of(client, at)
        # * Restoring part of the removed text lowers the net saving below the original cut.
        _accepted(state, (900, 1700))
        sent = json.dumps(srv.requests[3]["input"], ensure_ascii=False)
        assert partial in sent and long_reply not in sent and "short summary" in sent


def test_pending_checkpoint_full_last_good_restore_zeroes_savings_and_sends_old_history(tmp_path, isolated_home):
    long_reply = "f" * 4000
    with _pending_after_stop(tmp_path, long_reply, [[say("after full restore")]]) as (srv, client, sid,
                                                                                       at, seen):
        folder = _folder(sid)
        assert state_of(client, at)["compacted_tokens"] == 0
        last_good = json.loads((folder / ".state" / "transcript.last_good.json").read_text(encoding="utf-8"))
        assert any(long_reply in json.dumps(item, ensure_ascii=False) for item in last_good["items"])
        write_items(folder, last_good["items"])
        _send(client, at, seen, "continue with the full history", 3)
        state = state_of(client, at)
        assert state["compacted_tokens"] == 0, state
        assert state["compacted_checkpoints"] == 0 and state["compacted_items"] == 0, state
        assert state["compacted_unestimated_checkpoints"] == 0 and state["compacted_unestimated_items"] == 0, state
        sent = json.dumps(srv.requests[3]["input"], ensure_ascii=False)
        assert long_reply in sent and "continue with the full history" in sent
        assert any(long_reply in json.dumps(item, ensure_ascii=False) for item in read_items(folder))


def test_branch_at_latest_pending_counts_its_first_edit_and_ignores_the_source_rollback(tmp_path, isolated_home):
    long_reply = "b" * 8000
    partial = "branch-" + "B" * 2999
    with _pending_after_stop(tmp_path, long_reply, [[say("branch accepted")]]) as (srv, client, sid, at, seen):
        source_folder = _folder(sid)
        assert state_of(client, at)["compacted_tokens"] == 0
        status, made = client.request(at + "/branch", {"n": 1})
        assert status == 200 and made.get("id") and made["id"] != sid, made
        branch_at = f"/api/sessions/{made['id']}"
        branch_state = state_of(client, branch_at)
        assert branch_state["compacted_tokens"] == 0

        folder = _folder(made["id"])
        items = read_items(folder)
        items.append({"type": "message", "role": "assistant", "id": "branch_partial",
                      "content": [{"type": "output_text", "text": partial, "annotations": []}]})
        write_items(folder, items)
        status, body = client.request(branch_at + "/message", {"text": "branch follow-up"})
        assert status == 200 and body == {"result": "started"}, body
        wait_until(lambda: state_of(client, branch_at)["model_calls"] >= 1
                   and not state_of(client, branch_at)["busy"], timeout=20, what="the branch turn")
        accepted = state_of(client, branch_at)
        _accepted(accepted, (1000, 1800))
        sent = json.dumps(srv.requests[3]["input"], ensure_ascii=False)
        assert partial in sent and long_reply not in sent and "short summary" in sent
        assert journal(folder, "fork")
        assert state_of(client, at)["compacted_tokens"] == 0
        assert partial not in json.dumps(read_items(source_folder), ensure_ascii=False)


def _replay(base: str, token: str, sid: str, last_id: int, timeout: int = 10) -> list[dict]:
    request = urllib.request.Request(
        f"{base}/api/sessions/{sid}/events",
        headers={"Authorization": f"Bearer {token}", "Last-Event-ID": str(last_id)})
    got: list[dict] = []
    with urllib.request.urlopen(request, timeout=timeout) as response:
        for raw in response:
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("data:"):
                event = json.loads(line[5:].strip())
                got.append(event)
                if event.get("type") == "external" and event.get("done"):
                    break
    return got


def test_external_agent_checkpoint_updates_live_sse_replay_and_branch_inheritance(tmp_path, isolated_home):
    long_reply = "e" * 4000
    received, release = threading.Event(), threading.Event()

    def held_accept(_body):
        received.set()
        assert release.wait(20)
        return [say("external accepted")]

    srv = FakeResponses([[say(long_reply)], [checkpoint_call(1)], held_accept])
    client = None
    pool = None
    other = None
    try:
        client = _client(tmp_path, srv)
        pool = ThreadPoolExecutor(max_workers=1)
        sid, at, seen = _open(client)
        _send(client, at, seen, "first", 1)
        cursor = max(event.get("seq", 0) for event in seen)
        folder = _folder(sid)

        other = Agent(folder)
        other.log_to_stderr = False
        other.start()
        running = pool.submit(other.submit, "compact externally")
        assert received.wait(15), "the external writer did not reach its accepted request"
        wait_until(lambda: any(event.get("type") == "external" and event["state"].get("elsewhere")
                               for event in seen), timeout=10, what="the page to notice the external writer")
        release.set()
        # * A failed submit must surface here instead of being hidden in a background thread.
        assert running.result(timeout=20) == ("replied", "external accepted")
        wait_until(lambda: any(event.get("type") == "external" and event.get("done")
                               and event["state"].get("compacted_tokens", 0) > 0 for event in seen),
                   timeout=20, what="live usage after the external writer")
        live = next(event for event in seen if event.get("type") == "external" and event.get("done")
                    and event["state"].get("compacted_tokens", 0) > 0)
        saved = live["state"]["compacted_tokens"]
        assert text_token_bounds(len(long_reply), low=0.9, high=1.15)[0] <= saved <= \
            text_token_bounds(len(long_reply), low=0.9, high=1.15)[1]
        assert live["state"]["compacted_checkpoints"] == 1

        replayed = _replay(client.base, client.hub.token, sid, cursor)
        assert replayed[0]["type"] == "hello" and replayed[0].get("resumed") is True
        assert replayed[0]["state"]["compacted_tokens"] == saved
        assert replayed[0]["state"]["compacted_checkpoints"] == 1
        state_events = [event for event in replayed[1:] if isinstance(event.get("state"), dict)]
        assert state_events, "replay carried no conversation state events"
        for event in state_events:
            assert event["state"]["compacted_tokens"] == saved, event
            assert event["state"]["compacted_checkpoints"] == 1, event

        status, branch = client.request(at + "/branch", {"n": 1})
        assert status == 200 and branch.get("id"), branch
        branch_state = state_of(client, f"/api/sessions/{branch['id']}")
        assert branch_state["compacted_tokens"] == saved and branch_state["compacted_checkpoints"] == 1
    finally:
        # * Release the held model response before waiting so a failure cannot leave the worker blocked.
        release.set()
        if other is not None:
            other.cancel()
        if pool is not None:
            pool.shutdown(wait=True)
        if client is not None:
            client.close()
        srv.close()


def test_legacy_zero_removal_r5b_changes_are_counted_as_unestimated_checkpoints(tmp_path, isolated_home):
    """Old R.5b receipts without sizes still prove an operation when they name explicit changed fields."""
    srv = FakeResponses([])
    configure_responses(srv.url)
    client = Client(tmp_path / "project")
    session.set_trust(client.hub.cwd, True)
    try:
        sid = session_id(client)
        folder = _folder(sid)
        rows = []
        for field in ("updated_images", "folded_users", "dropped_skills"):
            rows.append({"kind": "tool_result", "tool": "checkpoint", "call_id": f"legacy_{field}",
                         "ok": True, "status": "ok", "compacted_items": 0, field: 1,
                         "summary": "[harness] checkpoint {\"status\": \"ok\", \"compacted_items\": 0}"})
        rows.extend([
            {"kind": "tool_result", "tool": "checkpoint", "call_id": "legacy_noop",
             "ok": True, "status": "ok", "compacted_items": 0},
            {"kind": "model_call", "status": "completed", "input_tokens": 100, "output_tokens": 10},
        ])
        append_journal(folder, rows)
        status, body = client.request(f"/api/sessions/{sid}")
        assert status == 200, body
        state = body["state"]
        assert state["compacted_checkpoints"] == 3, state
        assert state["compacted_unestimated_checkpoints"] == 3, state
        assert state["compacted_items"] == 0 and state["compacted_unestimated_items"] == 0, state
        assert state["compacted_tokens"] == 0, state
    finally:
        client.close()
        srv.close()
