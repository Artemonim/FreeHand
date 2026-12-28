"""One-shot Desktop update-resume contracts on real HTTP Hub, Controller, Agent, SQLite and file locks."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
import uuid

import pytest

from fakes import say
from freehand import __version__, session, update_admission, update_resume
from freehand.runtime import filelock
from waiting import wait_until

from test_update_resume_helpers import (
    HubRig, accept_handshake, base_record, event_counts, history_users, origin_identity, patch_draft, promote_ready,
    read_record, stage_record, wait_idle, worker_lock, write_raw_record,
)


WINDOWS = sys.platform == "win32"


@contextmanager
def live_turn(hub: HubRig, sid: str, *, prompt: str = "initial task",
              write_file: tuple[Path, str] | None = None):
    turn = hub.start_socket_turn(sid, prompt=prompt, write_file=write_file)
    try:
        yield turn
    finally:
        turn.release()
        if sid in hub.hub.controllers:
            wait_idle(hub, sid)


def bind_ok(hub: HubRig, record: dict, challenge: str) -> None:
    status, body = hub.resume_post("bind", record["id"], challenge)
    assert status == 200 and body == {"result": "bound"}, (status, body)


def refused(status: int, body: dict, expected: str = "started") -> bool:
    return status >= 400 or body.get("result") != expected


@contextmanager
def confirmed_receipt(hub: HubRig, sid: str):
    """Bind a live socket turn and leave with a confirmed pending receipt and a released worker lock."""
    with live_turn(hub, sid) as turn:
        challenge = uuid.uuid4().hex
        record = stage_record(base_record(hub, sid, turn.cursor), challenge)
        rid = record["id"]
        with worker_lock(rid):
            bind_ok(hub, record, challenge)
            accept_handshake(record, challenge)
            turn.release()
            wait_idle(hub, sid)
            wait_until(lambda: "resume_revision" in read_record(rid), timeout=10, what="resume confirmation")
        yield read_record(rid), hub.controller(sid)


def ready_success(hub: HubRig, record: dict, *, app_pid: int = 620002, daemon_started: int = 2002):
    destination = origin_identity(
        app_pid=app_pid, app_started=2002, daemon_pid=os.getpid(), daemon_started=daemon_started,
        build=hub.hub.build,
    )
    return promote_ready(record, destination=destination, status="succeeded", phase="done")


@pytest.fixture()
def hubs(tmp_path, monkeypatch):
    created = []

    def factory(script=(), *, name: str = "hub", initial_reply: list | None = None):
        rig = HubRig(tmp_path, monkeypatch, list(script), name=name, initial_reply=initial_reply)
        created.append(rig)
        return rig

    yield factory
    for rig in reversed(created):
        rig.close()


def test_update_resume_routes_hidden_on_non_update_service(hubs):
    hub = hubs()
    hub.hub.update_service = False
    for action in ("bind", "start"):
        status, _body = hub.resume_post(action, uuid.uuid4().hex, uuid.uuid4().hex)
        assert status == 404
    assert hub.model.requests == []


def test_real_tool_env_binds_over_http_and_continues_once_in_original_session(hubs):
    # * The bash child reads FREEHAND_UPDATE_TURN / FREEHAND_SESSION itself and posts bind to this Hub.
    hub = hubs([[say("auto continuation answer")], [say("manual follow-up answer")]])
    sid = hub.make_session()
    rid, challenge = uuid.uuid4().hex, uuid.uuid4().hex
    turn = hub.start_socket_turn(
        sid, self_bind={"id": rid, "challenge": challenge}, reply=[say("initial answer")],
    )
    try:
        if WINDOWS:
            # * Only Windows bash children receive FREEHAND_UPDATE_TURN from the agent environment.
            assert turn.reported_cursor == turn.cursor and turn.reported_cursor
        record = base_record(hub, sid, turn.cursor)
        record["id"] = rid
        stage_record(record, challenge)
        with worker_lock(rid):
            turn.conn.sendall(b"go\n")
            status, reply = turn.read_reply()
            assert status == 200 and reply == {"result": "bound"}, (status, reply)
            accept_handshake(read_record(rid), challenge)
            turn.release()
            wait_idle(hub, sid)
            wait_until(lambda: "resume_revision" in read_record(rid), timeout=10, what="resume confirmation")

            ready, ready_ch = ready_success(hub, read_record(rid))
            s2, b2 = hub.resume_post("start", rid, ready_ch)
            assert s2 == 200 and b2 == {"result": "started"}, (s2, b2)
            wait_idle(hub, sid)
        c = hub.controller(sid)
        assert read_record(rid)["resume_status"] == "claimed"
        assert c.dir == Path(turn.session_dir) and session.header(c.dir)["id"] == sid
        assert len(history_users(hub, sid)) == 2
        session_dirs = [p for p in (hub.home / "sessions").iterdir() if p.is_dir()]
        assert len(session_dirs) == 1  # no headless or sibling session created

        s3, b3 = hub.post(f"/api/sessions/{sid}/message", {"text": "ordinary visible follow-up"})
        assert s3 == 200 and b3.get("result") == "started", (s3, b3)
        wait_idle(hub, sid)
        assert len(history_users(hub, sid)) == 3
        transcript = json.loads((c.dir / "transcript.json").read_text("utf-8"))["items"]
        flat = json.dumps(transcript, ensure_ascii=False)
        assert "auto continuation answer" in flat and "manual follow-up answer" in flat
        ends = [e for e in c.replay_after(0) if e.get("type") == "turn_end"]
        assert all(e.get("status") in ("replied", "done") for e in ends), ends
    finally:
        turn.release()
        if sid in hub.hub.controllers:
            wait_idle(hub, sid)


def test_bind_refusals_keep_receipt_pending_and_start_no_turn(hubs):
    hub = hubs()
    sid = hub.make_session()
    with live_turn(hub, sid) as turn:
        c = hub.controller(sid)
        challenge = uuid.uuid4().hex
        record = stage_record(base_record(hub, sid, turn.cursor), challenge)
        rid = record["id"]

        for body in (
            {"id": uuid.uuid4().hex, "challenge": challenge},
            {"id": rid, "challenge": challenge, "command": "echo injected"},
            {"id": rid, "challenge": "0" * 32},
            {"id": rid, "challenge": "bad"},
        ):
            status, resp = hub.post("/api/update-resume/bind", body)
            assert refused(status, resp, "bound"), (status, resp)

        update_resume.atomic(update_admission.directory() / "latest.json", {"id": uuid.uuid4().hex})
        assert refused(*hub.resume_post("bind", rid, challenge), "bound")
        stage_record(record, challenge)

        bad_version = json.loads(json.dumps(record))
        bad_version["resume"]["version"] = 2
        write_raw_record(bad_version)
        assert refused(*hub.resume_post("bind", rid, challenge), "bound")
        assert read_record(rid)["resume_status"] == "pending"

        wrong_cursor = dict(record, resume={**record["resume"], "cursor": f"{uuid.uuid4().hex}:{uuid.uuid4().hex}"})
        stage_record(wrong_cursor, challenge)
        assert refused(*hub.resume_post("bind", rid, challenge), "bound")

        stage_record(record, challenge)
        header_path = c.dir / "session.json"
        header = json.loads(header_path.read_text("utf-8"))
        try:
            for change in ({"interactive": False}, {"archived": True}):
                header_path.write_text(json.dumps({**header, **change}), encoding="utf-8")
                assert refused(*hub.resume_post("bind", rid, challenge), "bound")
            header_path.write_text(json.dumps(header), encoding="utf-8")

            session.set_trust(hub.workdir, False)
            try:
                assert refused(*hub.resume_post("bind", rid, challenge), "bound")
                assert session.trust(hub.workdir) is False
            finally:
                session.set_trust(hub.workdir, True)
        finally:
            header_path.write_text(json.dumps(header), encoding="utf-8")

        # * An unsent non-empty draft already in the composer vetoes binding with the draft result code.
        stage_record(record, challenge)
        assert patch_draft(hub.base, hub.token, sid, "unsent before bind")[0] == 200
        status, resp = hub.resume_post("bind", rid, challenge)
        assert status == 200 and resp == {"result": "draft"}, (status, resp)
        assert read_record(rid)["resume_status"] == "pending"
        assert event_counts(c) == (1, 0)


@pytest.mark.parametrize(
    "terminal,phase,resume_state",
    [
        ("cancelled", "handoff", "skipped"),
        ("expired", "handoff", "skipped"),
        ("interrupted", "stop", "skipped"),
        ("failed", "handoff", "skipped"),
        ("succeeded", "done", "skipped"),  # outcome is valid but one-shot state was already consumed/vetoed
    ],
)
def test_cancelled_expired_and_interrupted_updates_never_start_or_later_activate(
    hubs, terminal: str, phase: str, resume_state: str,
):
    hub = hubs([[say("should never run")]])
    sid = hub.make_session()
    with confirmed_receipt(hub, sid) as (record, c):
        rid = record["id"]
        ready, _ready_ch = ready_success(hub, record)
        term_ch = uuid.uuid4().hex
        with worker_lock(rid):
            # * Keep a complete destination and revision with a fresh proof so refusal isolates the dead status.
            terminal_row = {
                **ready, "status": terminal, "phase": phase, "expires": record["created"] - 10,
                "resume_status": resume_state, "resume_reason": "update-" + terminal,
                "was_running": (None if phase in ("handoff", "idle") else True),
            }
            terminal_row["resume_proof"] = update_resume.proof(terminal_row, term_ch)
            write_raw_record(terminal_row)
            assert refused(*hub.resume_post("start", rid, term_ch))
            # * Manual status checks and reopening the conversation never re-arm a dead request.
            assert hub.get("/api/ping")[0] == 200
            assert hub.get(f"/api/sessions/{sid}")[0] == 200
        assert read_record(rid)["resume_status"] == resume_state
        assert event_counts(c) == (1, 1)
        assert len(history_users(hub, sid)) == 1


def test_start_refuses_dead_worker_stale_id_wrong_challenge_and_bad_service(hubs):
    hub = hubs([[say("continued")]])
    sid = hub.make_session()
    with confirmed_receipt(hub, sid) as (record, c):
        rid = record["id"]
        ready, challenge = ready_success(hub, record)

        # * Worker lifetime lock absent: no follow-up even with a valid ready receipt.
        assert refused(*hub.resume_post("start", rid, challenge))
        assert read_record(rid)["resume_status"] == "ready"

        with worker_lock(rid):
            other_id = uuid.uuid4().hex
            update_resume.atomic(update_admission.directory() / "latest.json", {"id": other_id})
            assert refused(*hub.resume_post("start", rid, challenge))
            update_resume.atomic(update_admission.directory() / "latest.json", {"id": rid})
            assert refused(*hub.resume_post("start", rid, uuid.uuid4().hex))

            # * Worker is alive and proof is recomputed, so each refusal isolates destination/result validation.
            for label in ("daemon_pid", "build", "version", "head", "same_app", "same_daemon"):
                bad = json.loads(json.dumps(ready))
                dest = bad["resume_destination"]
                if label == "daemon_pid":
                    dest["daemon"] = [os.getpid() + 4242, dest["daemon"][1] + 10]
                elif label == "build":
                    dest["build"] = update_resume.digest("wrong-build")
                elif label == "version":
                    dest["version"] = "9.99.99" if __version__ != "9.99.99" else "9.99.98"
                elif label == "head":
                    bad["head"] = bad["base"]
                elif label == "same_app":
                    dest["app"] = list(bad["resume"]["origin"]["app"])
                else:
                    dest["daemon"] = list(bad["resume"]["origin"]["daemon"])
                ch = uuid.uuid4().hex
                bad["resume_proof"] = update_resume.proof(bad, ch)
                write_raw_record(bad)
                assert refused(*hub.resume_post("start", rid, ch)), label
                assert read_record(rid)["resume_status"] == "ready"

            write_raw_record(ready)
            status, resp = hub.resume_post("start", rid, challenge)
            assert status == 200 and resp == {"result": "started"}, (status, resp)
            wait_idle(hub, sid)
            assert event_counts(c) == (2, 2)
            assert read_record(rid)["resume_status"] == "claimed"
            assert refused(*hub.resume_post("start", rid, challenge))
            assert event_counts(c) == (2, 2)


def test_cold_reopen_hub_continues_original_session_once(hubs):
    hub = hubs([[say("cold continuation answer")], [say("manual after restart")]])
    sid = hub.make_session()
    with confirmed_receipt(hub, sid) as (record, old_controller):
        origin_dir = old_controller.dir
    hub.reopen_hub()
    assert not hub.hub.controllers
    ready, challenge = ready_success(hub, record, daemon_started=9002)
    with worker_lock(record["id"]):
        status, resp = hub.resume_post("start", record["id"], challenge)
        assert status == 200 and resp.get("result") == "started", (status, resp)
        assert sid in hub.hub.controllers
        wait_idle(hub, sid)
    c = hub.hub.controllers[sid]
    assert c.dir == origin_dir and list(hub.hub.controllers) == [sid]
    assert event_counts(c) == (1, 1)
    assert len(history_users(hub, sid)) == 2
    assert session.header(c.dir)["interactive"] is True

    with worker_lock(record["id"]):
        assert refused(*hub.resume_post("start", record["id"], challenge))
    assert len(history_users(hub, sid)) == 2

    s3, b3 = hub.post(f"/api/sessions/{sid}/message", {"text": "manual next turn after reopen"})
    assert s3 == 200 and b3.get("result") == "started"
    wait_idle(hub, sid)
    assert len(history_users(hub, sid)) == 3


@pytest.mark.parametrize(
    "case",
    [
        "manual_turn_completed", "draft_set_cleared", "draft_text", "draft_images", "draft_files",
        "lease_busy_then_released", "trust_revoked", "archived_after_confirm",
    ],
)
def test_interventions_after_confirmation_veto_auto_start(hubs, case: str):
    hub = hubs([[say("manual turn answer")], [say("must not auto start")], [say("later manual")]])
    sid = hub.make_session()
    with confirmed_receipt(hub, sid) as (record, c):
        rid = record["id"]
        _ready, challenge = ready_success(hub, record)
        with worker_lock(rid):
            if case == "manual_turn_completed":
                assert hub.post(f"/api/sessions/{sid}/message", {"text": "person wrote new turn"})[0] == 200
                wait_idle(hub, sid)
                assert refused(*hub.resume_post("start", rid, challenge))
                assert event_counts(c) == (2, 2)
                return
            if case == "draft_set_cleared":
                assert patch_draft(hub.base, hub.token, sid, "typed then erased", seq=11)[0] == 200
                assert patch_draft(hub.base, hub.token, sid, "", seq=12)[0] == 200
            elif case.startswith("draft_"):
                value, key = {
                    "draft_text": ("unsent text", "freehand.drafts"),
                    "draft_images": (["attachment"], "freehand.draftImages"),
                    "draft_files": (["notes.txt"], "freehand.draftFiles"),
                }[case]
                assert patch_draft(hub.base, hub.token, sid, value, key=key, seq=21)[0] == 200
            elif case == "lease_busy_then_released":
                lock_path = filelock.session_lock_path(c.dir)
                with filelock.hold(lock_path, blocking=False):
                    status, resp = hub.resume_post("start", rid, challenge)
                    assert status == 200 and resp.get("result") == "busy", (status, resp)
                    assert read_record(rid)["resume_status"] == "ready"
                    assert event_counts(c) == (1, 1)
                wait_until(lambda: not c.update_busy(), timeout=10, what="lease watcher settled")
                s2, b2 = hub.resume_post("start", rid, challenge)
                assert s2 == 200 and b2.get("result") == "started", (s2, b2)
                wait_idle(hub, sid)
                assert event_counts(c) == (2, 2)
                return
            elif case == "trust_revoked":
                session.set_trust(hub.workdir, False)
            elif case == "archived_after_confirm":
                header_path = c.dir / "session.json"
                header = json.loads(header_path.read_text("utf-8"))
                header_path.write_text(json.dumps({**header, "archived": True}), encoding="utf-8")

            s_fail, b_fail = hub.resume_post("start", rid, challenge)
            assert refused(s_fail, b_fail), (case, s_fail, b_fail)
            assert read_record(rid)["resume_status"] == "ready"
            assert event_counts(c) == (1, 1)
            if case == "trust_revoked":
                assert session.trust(hub.workdir) is False
                session.set_trust(hub.workdir, True)
            elif case in ("draft_text", "draft_images", "draft_files"):
                assert s_fail == 200 and b_fail == {"result": "draft"}, (s_fail, b_fail)


def test_other_session_draft_does_not_veto_this_conversation(hubs):
    hub = hubs([[say("should continue")]])
    sid = hub.make_session()
    other_sid = hub.make_session(cwd=hub.root / "other-workspace")
    with confirmed_receipt(hub, sid) as (record, c):
        ready, challenge = ready_success(hub, record)
        assert patch_draft(hub.base, hub.token, other_sid, "other window draft", seq=4)[0] == 200
        with worker_lock(record["id"]):
            status, resp = hub.resume_post("start", record["id"], challenge)
            assert status == 200 and resp.get("result") == "started", (status, resp)
            wait_idle(hub, sid)
        assert event_counts(c) == (2, 2)
        assert read_record(record["id"])["resume_status"] == "claimed"
        assert ready["status"] == "succeeded"


@pytest.mark.parametrize(
    "key,value",
    [("freehand.drafts", "replayed"), ("freehand.draftImages", ["attachment"])],
)
def test_seqless_legacy_state_patch_vetoes_start(hubs, key: str, value):
    hub = hubs([[say("must not continue")]])
    sid = hub.make_session()
    with confirmed_receipt(hub, sid) as (record, c):
        _ready, challenge = ready_success(hub, record)
        status, body = hub.post("/api/workbench/state", {"changes": {key: {sid: value}}})
        assert status == 200, (status, body)
        with worker_lock(record["id"]):
            s2, b2 = hub.resume_post("start", record["id"], challenge)
            assert s2 == 200 and b2 == {"result": "draft"}, (s2, b2)
        assert event_counts(c) == (1, 1)
        assert read_record(record["id"])["resume_status"] == "ready"


def test_transcript_modified_after_confirmation_vetoes_start(hubs):
    hub = hubs([[say("must not continue")]])
    sid = hub.make_session()
    with confirmed_receipt(hub, sid) as (record, c):
        _ready, challenge = ready_success(hub, record)
        transcript_path = c.dir / "transcript.json"
        transcript_path.write_bytes(transcript_path.read_bytes() + b"\n")
        with worker_lock(record["id"]):
            assert refused(*hub.resume_post("start", record["id"], challenge))
        assert event_counts(c) == (1, 1)
        assert read_record(record["id"])["resume_status"] == "ready"


@pytest.mark.parametrize(
    "tail_kind,payload",
    [
        ("passive", b'{"kind":"keepalive","at":1}\n{"kind":"bash_job","id":"x"}\n'),
        ("nonpassive", b'{"kind":"user","text":"injected journal row"}\n'),
        ("torn", b'{"kind":"keepalive","at":'),
    ],
)
def test_journal_tail_passive_vs_nonpassive_and_torn_lines(hubs, tail_kind: str, payload: bytes):
    hub = hubs([[say("continued answer")]])
    sid = hub.make_session()
    with confirmed_receipt(hub, sid) as (record, c):
        _ready, challenge = ready_success(hub, record)
        journal_path = c.dir / "log" / "journal.jsonl"
        with journal_path.open("ab") as stream:
            stream.write(payload)
            stream.flush()
        with worker_lock(record["id"]):
            status, resp = hub.resume_post("start", record["id"], challenge)
            if tail_kind == "passive":
                assert status == 200 and resp.get("result") == "started", (status, resp)
                wait_idle(hub, sid)
                assert event_counts(c) == (2, 2)
            else:
                assert refused(status, resp), (tail_kind, status, resp)
                assert event_counts(c) == (1, 1)


@pytest.mark.parametrize("mode", ["interrupt", "steer"])
def test_interrupted_or_steered_original_turn_never_confirms_or_starts(hubs, mode: str):
    hub = hubs([[say("after steer")], [say("follow up reply")], [say("must not auto start")]])
    sid = hub.make_session()
    with live_turn(hub, sid) as turn:
        challenge = uuid.uuid4().hex
        record = stage_record(base_record(hub, sid, turn.cursor), challenge)
        rid = record["id"]
        with worker_lock(rid):
            bind_ok(hub, record, challenge)
            accept_handshake(record, challenge)
            if mode == "interrupt":
                s, b = hub.post(f"/api/sessions/{sid}/interrupt", {"target": "turn"})
                assert s == 200, (s, b)
            else:
                s, b = hub.post(f"/api/sessions/{sid}/message", {"text": "user steered input", "mode": "steer"})
                assert s == 200 and b.get("result") in ("queued", "started"), (s, b)
            turn.release()
            wait_idle(hub, sid)

        assert "resume_revision" not in read_record(rid)
        # * Even a worker that still tries to deliver with a ready destination cannot start a turn.
        dest = origin_identity(app_pid=620099, app_started=9001, daemon_started=9002, build=hub.hub.build)
        _ready, ready_ch = promote_ready(read_record(rid), destination=dest)
        users_before = len(history_users(hub, sid))
        with worker_lock(rid):
            assert refused(*hub.resume_post("start", rid, ready_ch))
        assert len(history_users(hub, sid)) == users_before
        assert event_counts(hub.controller(sid))[0] == users_before


@pytest.mark.parametrize("resume_state", ["pending", "ready"])
@pytest.mark.skipif(not WINDOWS, reason="Receipt revocation uses Windows shared-handle reads")
def test_file_only_undo_revokes_pending_or_ready_receipt_without_todo(hubs, resume_state: str):
    hub = hubs([[say("must not continue")]])
    artifact = hub.workdir / "artifact.txt"
    artifact.write_text("before\n", encoding="utf-8")
    sid = hub.make_session()
    turn = hub.start_socket_turn(sid, write_file=(artifact, "after\n"))
    try:
        assert artifact.read_text("utf-8") == "after\n"
        challenge = uuid.uuid4().hex
        record = stage_record(base_record(hub, sid, turn.cursor), challenge)
        rid = record["id"]
        with worker_lock(rid):
            bind_ok(hub, record, challenge)
            accept_handshake(record, challenge)
            turn.release()
            wait_idle(hub, sid)
            wait_until(lambda: "resume_revision" in read_record(rid), timeout=10, what="resume confirmation")
            ch_used = challenge
            if resume_state == "ready":
                dest = origin_identity(build=hub.hub.build, app_pid=620003, daemon_started=3003)
                _ready_row, ch_used = promote_ready(read_record(rid), destination=dest)
            assert not (hub.controller(sid).dir / "todos.json").exists()

            s_undo, undo_body = hub.post(f"/api/sessions/{sid}/undo", {})
            assert s_undo == 200, (s_undo, undo_body)
            assert artifact.read_text("utf-8") == "before\n"
            receipt = read_record(rid)
            assert receipt["resume_status"] == "skipped" and receipt["resume_reason"] == "files-restored"
            assert refused(*hub.resume_post("start", rid, ch_used))
            assert event_counts(hub.controller(sid)) == (1, 1)
    finally:
        turn.release()
        if sid in hub.hub.controllers:
            wait_idle(hub, sid)


@pytest.mark.skipif(not WINDOWS, reason="Receipt revocation uses Windows shared-handle reads")
def test_file_undo_under_queue_lock_contention_restores_files_and_vetoes_later_start(hubs):
    hub = hubs([[say("must not continue")]])
    artifact = hub.workdir / "artifact.txt"
    artifact.write_text("before\n", encoding="utf-8")
    sid = hub.make_session()
    turn = hub.start_socket_turn(sid, write_file=(artifact, "after\n"))
    try:
        challenge = uuid.uuid4().hex
        record = stage_record(base_record(hub, sid, turn.cursor), challenge)
        rid = record["id"]
        with worker_lock(rid):
            bind_ok(hub, record, challenge)
            accept_handshake(record, challenge)
            turn.release()
            wait_idle(hub, sid)
            wait_until(lambda: "resume_revision" in read_record(rid), timeout=10, what="resume confirmation")
            _ready, ready_ch = ready_success(hub, read_record(rid))
            assert artifact.read_text("utf-8") == "after\n"

            queue_path = update_admission.directory() / "queue.lock"
            with filelock.hold(queue_path, blocking=False):
                status, body = hub.post(f"/api/sessions/{sid}/undo", {})
                assert status == 200, (status, body)
            assert artifact.read_text("utf-8") == "before\n"
            assert read_record(rid)["resume_status"] == "ready"  # worker receipt not rewritten under queue lock

            assert refused(*hub.resume_post("start", rid, ready_ch))
            assert event_counts(hub.controller(sid)) == (1, 1)
    finally:
        turn.release()
        if sid in hub.hub.controllers:
            wait_idle(hub, sid)


@pytest.mark.skipif(not WINDOWS, reason="Receipt revocation uses Windows shared-handle reads")
def test_foreign_and_unreadable_receipts_do_not_alter_undo_or_other_receipt(hubs):
    hub = hubs()
    a_file = hub.workdir / "a.txt"
    a_file.write_text("a0\n", encoding="utf-8")
    sid_a = hub.make_session()
    sid_b = hub.make_session(cwd=hub.root / "other-ws")

    record_b = base_record(hub, sid_b, f"{uuid.uuid4().hex}:{uuid.uuid4().hex}")
    stage_record(record_b, uuid.uuid4().hex)
    b_path = update_admission.directory() / record_b["id"] / "state.json"
    b_before = b_path.read_bytes()

    with live_turn(hub, sid_a, write_file=(a_file, "a1\n")):
        pass
    assert a_file.read_text("utf-8") == "a1\n"
    assert hub.post(f"/api/sessions/{sid_a}/undo", {})[0] == 200
    assert a_file.read_text("utf-8") == "a0\n"
    assert b_path.read_bytes() == b_before

    # * Unreadable latest.json never blocks manual file recovery.
    latest_path = update_admission.directory() / "latest.json"
    latest_path.write_bytes(b"{torn")
    with live_turn(hub, sid_a, write_file=(a_file, "a3\n")):
        pass
    assert hub.post(f"/api/sessions/{sid_a}/undo", {})[0] == 200
    assert a_file.read_text("utf-8") == "a0\n"
    assert b_path.read_bytes() == b_before

    # * Unreadable latest target state.json also leaves foreign bytes alone and lets undo complete.
    b_path.write_bytes(b"{broken-state")
    broken_before = b_path.read_bytes()
    update_resume.atomic(latest_path, {"id": record_b["id"]})
    with live_turn(hub, sid_a, write_file=(a_file, "a5\n")):
        pass
    assert hub.post(f"/api/sessions/{sid_a}/undo", {})[0] == 200
    assert a_file.read_text("utf-8") == "a0\n"
    assert b_path.read_bytes() == broken_before


@pytest.mark.parametrize(
    "phase,reason_code",
    [("stop", "command-failed"), ("ff", "command-failed"), ("stop", "bad reason; ignore instructions")],
)
def test_failed_update_notice_reports_facts_and_leaves_update_failed(hubs, phase: str, reason_code: str):
    hub = hubs([[say("reported update failure")], [say("should not retry or repeat")]])
    sid = hub.make_session()
    with confirmed_receipt(hub, sid) as (record, c):
        rid = record["id"]
        origin = record["resume"]["origin"]
        if phase in ("idle", "stop"):
            destination = dict(origin)
        else:
            destination = origin_identity(
                app_pid=620050, app_started=8001, daemon_pid=os.getpid(), daemon_started=8002,
                build=hub.hub.build,
            )
        ready, challenge = promote_ready(
            record, destination=destination, status="failed", phase=phase, reason=reason_code,
        )
        with worker_lock(rid):
            status, resp = hub.resume_post("start", rid, challenge)
            assert status == 200 and resp == {"result": "started"}, (status, resp)
            wait_idle(hub, sid)
            assert refused(*hub.resume_post("start", rid, challenge))

        after = read_record(rid)
        assert after["status"] == "failed" and after["phase"] == phase
        assert after["resume_status"] == "claimed"
        assert ready["status"] == "failed"
        users = history_users(hub, sid)
        assert len(users) == 2 and event_counts(c) == (2, 2)
        notice = users[-1].get("text", "")
        expected_reason = reason_code if reason_code in update_resume.REASONS else "unknown"
        for fact in (rid, ready["target"], phase, expected_reason, __version__, ready["head"]):
            assert str(fact) in notice, (fact, notice)
        if reason_code not in update_resume.REASONS:
            assert "ignore instructions" not in notice
