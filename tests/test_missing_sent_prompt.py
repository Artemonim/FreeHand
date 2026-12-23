"""Missing sent prompt: journal-before-emit, pre-delivery returns, SSE resync and browser recovery."""
from __future__ import annotations

import base64
import contextlib
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from browser_ui import click
from edit_helpers import make_png
from fakes import FakeResponses, say
from freehand import server, session
from freehand.api.events import history
from freehand.runtime import attachments, prompt_cache
from freehand.runtime.agent import Cancelled
from freehand.runtime.keepalive import Policy
import test_web_chat_switch as cs
import test_web_e2e as e2e


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _upload(name: str, data: bytes) -> dict[str, str]:
    return {"name": name, "data": _b64(data)}


def _warm_policy() -> Policy:
    return Policy(options=prompt_cache.KeepAliveOptions.parse({}), profile={}, ttl=300, interval=60.0, latency=1.0)


class _Web:
    def __init__(self, root: Path):
        root.mkdir(parents=True, exist_ok=True)
        self.httpd, self.hub = server.make_server(root, 0)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.fakes: list = []
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def request(self, path: str, body: dict | None = None, headers: dict | None = None, timeout: float = 20.0):
        send = {"Authorization": f"Bearer {self.hub.token}"}
        if body is not None:
            send["Content-Type"] = "application/json"
        send.update(headers or {})
        req = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(),
                                     headers=send, method="GET" if body is None else "POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            return exc.code, json.loads(raw) if raw.startswith(b"{") else {"text": raw.decode("utf-8", "replace")}

    def sse(self, path: str, *, headers: dict | None = None, stop=None, timeout: float = 10.0) -> list[dict]:
        req = urllib.request.Request(
            self.base + path,
            headers={"Authorization": f"Bearer {self.hub.token}", **(headers or {})},
        )
        events: list[dict] = []
        resp = urllib.request.urlopen(req, timeout=timeout)
        try:
            while True:
                raw = resp.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", "replace").strip()
                if line.startswith("data: "):
                    events.append(json.loads(line[6:]))
                if stop is not None and stop(events):
                    break
        finally:
            with contextlib.suppress(OSError, ValueError):
                resp.close()
        return events

    def close(self) -> None:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        finally:
            for fake in self.fakes:
                fake.close()


@pytest.fixture()
def web(tmp_path):
    client = _Web(tmp_path / "web")
    try:
        yield client
    finally:
        client.close()


class _Events:
    """Listener log that also snapshots non-queued user history synchronously when a user event arrives."""

    def __init__(self, controller):
        self.c = controller
        self.cond = threading.Condition()
        self.records: list[tuple[dict, list[dict] | None]] = []
        self.errors: list[str] = []
        self._listener = self._on_event
        controller.listeners.append(self._listener)

    def _on_event(self, ev: dict) -> None:
        with self.cond:
            idx = len(self.records)
            self.records.append((dict(ev), None))
            self.cond.notify_all()
        try:
            users = None
            if ev.get("type") == "user" and not ev.get("queued"):
                users = [u for u in history(self.c.dir) if u["type"] == "user" and not u.get("queued")]
            with self.cond:
                self.records[idx] = (self.records[idx][0], users)
        except Exception as exc:  # noqa: BLE001 - surface listener errors instead of Controller.emit dropping them
            with self.cond:
                self.errors.append(repr(exc))
        finally:
            with self.cond:
                self.cond.notify_all()

    def _check_errors(self) -> None:
        if self.errors:
            raise AssertionError(f"listener errors: {self.errors}")

    def mark(self) -> int:
        with self.cond:
            return len(self.records)

    def events(self, after: int = 0) -> list[dict]:
        with self.cond:
            self._check_errors()
            return [e for e, _ in self.records[after:]]

    def pairs(self, pred=None) -> list[tuple[dict, list[dict] | None]]:
        with self.cond:
            self._check_errors()
            return [(e, s) for e, s in self.records if pred is None or pred(e)]

    def wait(self, pred, *, after: int = 0, timeout: float = 20.0, what: str = "event") -> dict:
        with self.cond:
            ok = self.cond.wait_for(lambda: any(pred(e) for e, _ in self.records[after:]), timeout=timeout)
            self._check_errors()
            if not ok:
                kinds = [e.get("type") for e, _ in self.records[after:]]
                raise AssertionError(f"timed out waiting for {what}; events after mark: {kinds}")
            return next(e for e, _ in self.records[after:] if pred(e))

    def close(self) -> None:
        with self.c.lock:
            if self._listener in self.c.listeners:
                self.c.listeners.remove(self._listener)


def _configure_fake_model(srv: FakeResponses, root: Path) -> None:
    session.save_setting("api_base", srv.url)
    session.save_setting("model", "fake")
    session.save_setting("auth", "none")
    session.set_trust(root, True)


def _make_session(web: _Web) -> tuple[str, object]:
    session.set_trust(web.hub.cwd, True)
    status, made = web.request("/api/sessions", {})
    assert status == 200, (status, made)
    sid = made["id"]
    return sid, web.hub.controller(sid)


def test_user_events_follow_journal_and_initial_metadata_order(web, monkeypatch):
    png_a, png_b = make_png(4, 3, tag=b"p1-a"), make_png(5, 3, tag=b"p1-b")
    png_c = make_png(6, 3, tag=b"p2")
    entered1, release1 = threading.Event(), threading.Event()

    def first_reply(_body):
        entered1.set()
        release1.wait(20)
        return [say("reply zero")]

    srv = FakeResponses([first_reply, [say("reply one")], [say("reply two")]])
    web.fakes.append(srv)
    _configure_fake_model(srv, web.hub.cwd)
    sid, c = _make_session(web)
    monkeypatch.setattr(c.agent, "keepalive_policy", lambda: _warm_policy())
    assert c.fresh is True
    events = _Events(c)
    try:
        status, body = web.request(f"/api/sessions/{sid}/message", {
            "text": "first prompt", "images": [_upload("one.png", png_a), _upload("two.png", png_b)]})
        assert status == 200 and body == {"result": "started"}, (status, body)
        assert entered1.wait(10), "first model request never started"
        events.wait(lambda e: e["type"] == "user", timeout=10.0, what="initial user event before model reply")

        status, q1 = web.request(f"/api/sessions/{sid}/message", {
            "text": "second prompt", "mode": "queue", "images": [_upload("three.png", png_c)]})
        assert status == 200 and q1 == {"result": "queued"}, (status, q1)
        status, q2 = web.request(f"/api/sessions/{sid}/message", {
            "text": "third prompt", "mode": "queue"})
        assert status == 200 and q2 == {"result": "queued"}, (status, q2)

        release1.set()
        events.wait(lambda e: e["type"] == "idle" and isinstance(e.get("state"), dict) and not e["state"]["busy"],
                    timeout=30, what="final idle after deferred follow-ups")
        c.worker.join(timeout=10)
        assert not c.worker.is_alive()

        all_evs = events.events()
        all_users = [e for e in all_evs if e["type"] == "user"]
        pairs = events.pairs(lambda e: e["type"] == "user")
        assert len(all_users) == 3 and len(pairs) == 3
        assert all(snap is not None for _, snap in pairs), "no queued user event expected"

        hist = history(c.dir)
        hist_users = [h for h in hist if h["type"] == "user" and not h.get("queued")]
        assert len(hist_users) == 3
        for idx, (ev, snap) in enumerate(pairs):
            assert ev["n"] == idx
            assert snap is not None and len(snap) == idx + 1, "journal user row must exist before user event"
            assert [u["n"] for u in snap] == list(range(idx + 1))
            assert snap[-1]["n"] == ev["n"] and snap[-1]["text"] == ev["text"]
            assert snap[-1]["images"] == ev["images"]

        assert [e["text"] for e, _ in pairs] == ["first prompt", "second prompt", "third prompt"]
        first, second, third = [e for e, _ in pairs]
        assert first["images"] == 2 and len(first.get("pictures") or []) == 2
        assert first["pictures"][0] != first["pictures"][1]
        assert first["pictures"] == hist_users[0]["pictures"]
        assert all((c.dir / "images" / name).is_file() for name in first["pictures"])

        assert second["images"] == 1 and len(second.get("pictures") or []) == 1
        assert second["pictures"] == hist_users[1]["pictures"]
        assert second["pictures"][0] not in first["pictures"]
        assert second.get("queue_id")

        assert third["images"] == 0 and "pictures" not in third and not third.get("pics")

        types = [e["type"] for e in all_evs]
        ui = next(i for i, e in enumerate(all_evs) if e["type"] == "user" and e["text"] == "first prompt")
        assert types[ui + 1] == "usage" and types[ui + 2] == "keepalive", types[ui:ui + 4]
        assert ui < types.index("model_call")
        assert len(c.messages()) == 3
    finally:
        release1.set()
        events.close()


@pytest.mark.parametrize("fault", ["load_images_delivery_error", "load_text_oserror", "refresh_oserror"])
def test_pre_delivery_failure_returns_draft_images_and_restores_fresh(web, monkeypatch, fault):
    png_a, png_b, png_q = make_png(4, 3, tag=b"fa"), make_png(5, 3, tag=b"fb"), make_png(6, 3, tag=b"fq")
    active_images = {
        "load_images_delivery_error": [("active-a.png", png_a), ("active-b.png", png_b)],
        "load_text_oserror": [],
        "refresh_oserror": [("active-a.png", png_a)],
    }[fault]
    srv = FakeResponses([[say("recovered reply")]])
    web.fakes.append(srv)
    _configure_fake_model(srv, web.hub.cwd)
    sid, c = _make_session(web)
    assert c.fresh is True
    before_messages = c.messages()
    before_item_count = len(c.agent.items)

    entered, release = threading.Event(), threading.Event()
    fired = {"value": False}

    def gate_then_raise():
        entered.set()
        if not release.wait(20):
            raise RuntimeError("test gate timed out")
        raise OSError(f"simulated pre-delivery failure: {fault}")

    orig_load = c.agent.load_transcript_if_edited
    orig_refresh = c.agent._refresh_optional_tools

    def fake_load(*args, **kwargs):
        if not fired["value"] and threading.current_thread() is not threading.main_thread():
            fired["value"] = True
            gate_then_raise()
        return orig_load(*args, **kwargs)

    def fake_refresh(*, only=None):
        if only is None and not fired["value"] and threading.current_thread() is not threading.main_thread():
            fired["value"] = True
            gate_then_raise()
        return orig_refresh(only=only)

    if fault.startswith("load_"):
        monkeypatch.setattr(c.agent, "load_transcript_if_edited", fake_load)
    else:
        monkeypatch.setattr(c.agent, "_refresh_optional_tools", fake_refresh)

    active_text = f"active unsent {fault}"
    sib_q_text = f"sibling queue {fault}"
    sib_s_text = f"sibling steer {fault}"
    events = _Events(c)
    try:
        status, body = web.request(f"/api/sessions/{sid}/message", {
            "text": active_text, "images": [_upload(n, d) for n, d in active_images]})
        assert status == 200 and body == {"result": "started"}, (status, body)
        assert entered.wait(10), "pre-delivery gate was not reached on worker thread"
        assert fired["value"] is True and c.busy is True
        assert len(events.pairs(lambda e: e["type"] == "user")) == 0, "no optimistic user before delivery"

        status, q1 = web.request(f"/api/sessions/{sid}/message", {
            "text": sib_q_text, "mode": "queue", "images": [_upload("sib-q.png", png_q)]})
        assert status == 200 and q1 == {"result": "queued"}, (status, q1)
        status, q2 = web.request(f"/api/sessions/{sid}/message", {
            "text": sib_s_text, "mode": "steer"})
        assert status == 200 and q2 == {"result": "queued"}, (status, q2)

        release.set()
        events.wait(lambda e: e["type"] == "idle", timeout=20, what="idle after pre-delivery failure")
        worker = c.worker
        worker.join(timeout=10)
        assert not worker.is_alive()

        evs = events.events()
        assert [e for e in evs if e["type"] == "user"] == []
        turn_ends = [e for e in evs if e["type"] == "turn_end"]
        assert len(turn_ends) == 1, turn_ends
        te = turn_ends[0]
        assert te["status"] == "error"
        assert te["not_sent"] == [active_text] and te["give_back"] == [active_text]
        got_images = {item["name"]: base64.b64decode(item["data"]) for item in te.get("returned_images") or []}
        assert got_images == dict(active_images)
        assert len(te.get("returned_images") or []) == len(active_images)

        returned = [e for e in evs if e["type"] == "returned"]
        restore_texts = [t for e in turn_ends for t in e.get("give_back", [])]
        restore_texts += [t for e in returned for t in e.get("texts", [])]
        expected_texts = [active_text, sib_q_text, sib_s_text]
        assert sorted(restore_texts) == sorted(expected_texts), restore_texts

        sibling_imgs = {item["name"]: base64.b64decode(item["data"])
                        for e in returned for item in e.get("images", [])}
        assert sibling_imgs.get("sib-q.png") == png_q

        assert c.messages() == before_messages
        assert c._snapshot_error is None
        assert c.fresh is True
        assert len(c.agent.items) == before_item_count
        assert c.state()["queued"] == [] and c.state()["queued_messages"] == []
        assert srv.requests == []
        assert [e for e in evs if e["type"] == "assistant"] == []

        # * The failed send must leave the session fresh so the next real first prompt still receives <context>.
        monkeypatch.setattr(c.agent, "load_transcript_if_edited", orig_load)
        monkeypatch.setattr(c.agent, "_refresh_optional_tools", orig_refresh)
        mark = events.mark()
        next_text = f"next good {fault}"
        status, sent = web.request(f"/api/sessions/{sid}/message", {"text": next_text})
        assert status == 200 and sent == {"result": "started"}, (status, sent)
        events.wait(lambda e: e["type"] == "turn_end" and e.get("status") == "replied", after=mark,
                    timeout=20, what="recovered turn_end replied")
        events.wait(lambda e: e["type"] == "idle", after=mark, timeout=20, what="recovered idle")
        c.worker.join(timeout=10)
        assert not c.worker.is_alive()

        new_users = [e for e in events.events(after=mark) if e["type"] == "user"]
        assert len(new_users) == 1 and new_users[0]["n"] == 0 and new_users[0]["text"] == next_text
        assert len(srv.requests) == 1, srv.requests
        dumped = json.dumps(srv.requests[0]["input"], ensure_ascii=False)
        assert "<context>" in dumped and next_text in dumped
        assert active_text not in dumped
        assert c.messages()[-1]["text"] == next_text and len(c.messages()) == len(before_messages) + 1
        assert c.fresh is False
    finally:
        release.set()
        events.close()


def test_pre_delivery_cancel_merges_siblings_and_discards_late_checkpoint(web, monkeypatch):
    png_a, png_q = make_png(4, 3, tag=b"ca"), make_png(5, 3, tag=b"cq")
    srv = FakeResponses([[say("after cancel reply")]])
    web.fakes.append(srv)
    _configure_fake_model(srv, web.hub.cwd)
    sid, c = _make_session(web)
    assert c.fresh is True
    before_messages = c.messages()

    snap_started, release_snap = threading.Event(), threading.Event()
    hook_entered, release_hook = threading.Event(), threading.Event()
    refresh_calls = {"count": 0}

    def fake_checkpoint(_label):
        snap_started.set()
        if not release_snap.wait(20):
            raise RuntimeError("snapshot gate timed out")
        return None

    orig_refresh = c.agent._refresh_optional_tools

    def fake_refresh(*, only=None):
        if only is None and threading.current_thread() is not threading.main_thread():
            refresh_calls["count"] += 1
            hook_entered.set()
            if not release_hook.wait(20):
                raise RuntimeError("hook gate timed out")
            raise Cancelled()
        return orig_refresh(only=only)

    monkeypatch.setattr(c.snaps, "checkpoint", fake_checkpoint)
    monkeypatch.setattr(c.agent, "_refresh_optional_tools", fake_refresh)

    active_text, sib_q_text, sib_s_text = "cancel active text", "cancel sibling q", "cancel sibling s"
    events = _Events(c)
    try:
        status, body = web.request(f"/api/sessions/{sid}/message", {
            "text": active_text, "images": [_upload("active.png", png_a)]})
        assert status == 200 and body == {"result": "started"}, (status, body)
        assert hook_entered.wait(10) and snap_started.wait(10)
        assert c.busy is True

        status, q1 = web.request(f"/api/sessions/{sid}/message", {
            "text": sib_q_text, "mode": "queue", "images": [_upload("sib-q.png", png_q)]})
        assert status == 200 and q1 == {"result": "queued"}, (status, q1)
        status, q2 = web.request(f"/api/sessions/{sid}/message", {
            "text": sib_s_text, "mode": "steer"})
        assert status == 200 and q2 == {"result": "queued"}, (status, q2)

        release_hook.set()
        events.wait(lambda e: e["type"] == "idle", timeout=20, what="idle after pre-delivery cancel")
        worker = c.worker
        worker.join(timeout=10)
        assert not worker.is_alive()
        assert not c._last_snap.is_set(), "snapshot callback must still be blocked while preconditions are checked"

        evs = events.events()
        assert [e for e in evs if e["type"] == "user"] == []
        turn_ends = [e for e in evs if e["type"] == "turn_end"]
        assert len(turn_ends) == 1, turn_ends
        te = turn_ends[0]
        assert te["status"] == "interrupted"
        expected_texts = sorted([active_text, sib_q_text, sib_s_text])
        assert sorted(te.get("give_back", [])) == expected_texts
        assert sorted(te.get("not_sent", [])) == expected_texts
        ret_imgs = te.get("returned_images", [])
        assert len(ret_imgs) == 2
        assert {i["name"]: base64.b64decode(i["data"]) for i in ret_imgs} == {
            "active.png": png_a, "sib-q.png": png_q}

        assert [e for e in evs if e["type"] == "returned"] == [], "siblings already returned on turn_end once"
        assert c.messages() == before_messages
        assert c._snapshot_error is None

        # * Late snapshot completion must observe the discard flag and leave no phantom checkpoint behind.
        release_snap.set()
        assert c._last_snap.wait(timeout=15)
        assert c.messages() == before_messages
        assert c._snapshot_error is None
        assert c.fresh is True

        monkeypatch.setattr(c.agent, "_refresh_optional_tools", orig_refresh)
        mark = events.mark()
        next_text = "after cancel prompt"
        status, sent = web.request(f"/api/sessions/{sid}/message", {"text": next_text})
        assert status == 200 and sent == {"result": "started"}, (status, sent)
        events.wait(lambda e: e["type"] == "turn_end" and e.get("status") == "replied", after=mark,
                    timeout=20, what="post-cancel turn replied")
        events.wait(lambda e: e["type"] == "idle", after=mark, timeout=20, what="post-cancel idle")
        c.worker.join(timeout=10)
        assert not c.worker.is_alive()

        new_users = [e for e in events.events(after=mark) if e["type"] == "user"]
        assert len(new_users) == 1 and new_users[0]["n"] == 0 and new_users[0]["text"] == next_text
        assert len(srv.requests) == 1
        dumped = json.dumps(srv.requests[0]["input"], ensure_ascii=False)
        assert "<context>" in dumped and next_text in dumped and active_text not in dumped
    finally:
        release_hook.set()
        release_snap.set()
        events.close()


def test_uncertain_delivery_keeps_distinct_turn_end_and_retains_checkpoint(web, monkeypatch):
    png_u = make_png(4, 3, tag=b"uncertain")
    srv = FakeResponses([[say("should never run")]])
    web.fakes.append(srv)
    _configure_fake_model(srv, web.hub.cwd)
    sid, c = _make_session(web)
    assert c.fresh is True
    before_messages = c.messages()

    def uncertain_deliver(*args, **kwargs):
        raise attachments.UncertainDelivery("Could not confirm attachment delivery")

    monkeypatch.setattr(c.agent, "_deliver_prompt", uncertain_deliver)
    events = _Events(c)
    try:
        asked = "uncertain prompt"
        status, body = web.request(f"/api/sessions/{sid}/message", {
            "text": asked, "images": [_upload("u.png", png_u)]})
        assert status == 200 and body == {"result": "started"}, (status, body)
        events.wait(lambda e: e["type"] == "idle", timeout=20, what="idle after uncertain delivery")
        c.worker.join(timeout=10)
        assert not c.worker.is_alive()

        evs = events.events()
        assert [e for e in evs if e["type"] == "user"] == []
        turn_ends = [e for e in evs if e["type"] == "turn_end"]
        assert len(turn_ends) == 1 and turn_ends[0]["status"] == "error"
        te = turn_ends[0]
        assert "not_sent" not in te and "give_back" not in te and "returned_images" not in te

        returned = [e for e in evs if e["type"] == "returned"]
        assert len(returned) == 1 and returned[0]["texts"] == [asked]
        imgs = returned[0]["images"]
        assert len(imgs) == 1 and imgs[0]["name"] == "u.png"
        assert base64.b64decode(imgs[0]["data"]) == png_u

        # * Unlike proven absence, an uncertain append keeps its rewind checkpoint and does not re-arm <context>.
        assert len(c.messages()) == len(before_messages) + 1
        assert c.messages()[-1]["text"] == asked
        assert c.fresh is False and c._snapshot_error is None
        assert srv.requests == []
    finally:
        events.close()


def test_sse_jobs_resync_classifies_user_gap_and_last_event_id(web):
    sid, c = _make_session(web)
    events = _Events(c)
    try:
        base_path = f"/api/sessions/{sid}/events"

        status, snap = web.request(f"/api/sessions/{sid}")
        assert status == 200
        job_seq = snap["job_seq"]
        c.emit({"type": "user", "text": "gap direct prompt", "images": 0, "n": 0})
        frames = web.sse(f"{base_path}?jobs_after={job_seq}", stop=lambda found: len(found) >= 1)
        assert len(frames) == 1 and frames[0]["type"] == "hello"
        assert frames[0]["jobs_resync"] is True and frames[0]["resumed"] is False

        status, snap2 = web.request(f"/api/sessions/{sid}")
        assert status == 200
        job_seq2 = snap2["job_seq"]
        c.emit({"type": "user", "text": "gap queued prompt", "queued": True, "queue_id": "q-sse", "images": 0})
        frames2 = web.sse(f"{base_path}?jobs_after={job_seq2}", stop=lambda found: len(found) >= 1)
        assert len(frames2) == 1 and frames2[0]["type"] == "hello"
        assert frames2[0]["jobs_resync"] is False and frames2[0]["resumed"] is False

        before = c.seq
        c.emit({"type": "user", "text": "replay direct prompt", "images": 0, "n": 3})
        emitted = [e for e in events.events() if e.get("text") == "replay direct prompt"]
        assert len(emitted) == 1 and isinstance(emitted[0].get("seq"), int)
        user_seq = emitted[0]["seq"]
        frames3 = web.sse(f"{base_path}?jobs_after=0", headers={"Last-Event-ID": str(before)},
                          stop=lambda found: len(found) >= 2)
        assert len(frames3) >= 2
        hello = frames3[0]
        assert hello["type"] == "hello" and hello["resumed"] is True and hello["jobs_resync"] is False
        assert frames3[1]["type"] == "user" and frames3[1]["seq"] == user_seq
        assert frames3[1]["text"] == "replay direct prompt" and frames3[1]["n"] == 3
    finally:
        events.close()


@pytest.fixture()
def page(chrome_binary):
    p = e2e.CDPPage(chrome_binary)
    try:
        yield p
        assert not p.exceptions, p.exceptions
    finally:
        p.close()


def _api_get(httpd, hub, path: str):
    req = urllib.request.Request(f"http://127.0.0.1:{httpd.server_address[1]}{path}",
                                 headers={"Authorization": f"Bearer {hub.token}"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read())


def _start_open(page, sid: str, key: str) -> None:
    key_js = json.dumps(key)
    sid_js = json.dumps(sid)
    page.eval(f"""(() => {{
      window.__openState = window.__openState || {{}};
      window.__openState[{key_js}] = {{ done: false, ok: null, err: null }};
      openSession({sid_js}, false, null, undefined).then(
        (ok) => {{ window.__openState[{key_js}] = {{ done: true, ok: ok, err: null }}; }},
        (err) => {{ window.__openState[{key_js}] = {{
          done: true, ok: null, err: String((err && err.stack) || err) }}; }});
      return true;
    }})()""")


def _hello(page, index: int, *, state_js: str = "view.state", jobs_resync: bool = False,
           resumed: bool = False, seq: int = 1, returned: list | None = None) -> None:
    ret = f", returned: {json.dumps(returned)}" if returned is not None else ""
    jr = "true" if jobs_resync else "false"
    rs = "true" if resumed else "false"
    page.eval(f"__emit({index}, {{ type: 'hello', state: {state_js}, jobs_resync: {jr}, resumed: {rs}, "
              f"seq: {seq}{ret} }})")


TIMER_HOOK = r"""
(() => {
  const prevSet = window.setTimeout.bind(window);
  const prevClear = window.clearTimeout.bind(window);
  const tracked = new Map();
  let nextId = 9000000;
  window.__track1000 = false;
  window.__helloTimers = { delays: [] };
  window.setTimeout = (fn, ms, ...args) => {
    if (ms === 2500 || (ms === 1000 && window.__track1000)) {
      const id = nextId++;
      tracked.set(id, { ms, fn: () => fn(...args) });
      window.__helloTimers.delays.push(ms);
      return id;
    }
    return prevSet(fn, ms, ...args);
  };
  window.clearTimeout = (id) => {
    if (tracked.delete(id)) return;
    prevClear(id);
  };
  window.__timerCount = (ms) => [...tracked.values()].filter((t) => t.ms === ms).length;
  window.__fireTimers = (ms) => {
    const batch = [...tracked.entries()].filter(([, t]) => t.ms === ms);
    for (const [id] of batch) tracked.delete(id);
    for (const [, t] of batch) t.fn();
    return batch.length;
  };
})();
"""

LATE_FAIL_FETCH = r"""
(() => {
  const prevFetch = window.fetch.bind(window);
  window.__lateFail = { arm: false, path: '', rejects: [] };
  window.fetch = (url, options = {}) => {
    const raw = typeof url === 'string' ? url : String((url && url.url) || url);
    const path = raw.split('?')[0];
    const cfg = window.__lateFail;
    if (cfg.arm && path === cfg.path) {
      cfg.arm = false;
      return new Promise((resolve, reject) => { cfg.rejects.push(reject); });
    }
    return prevFetch(url, options);
  };
})();
"""

LATE_SNAP_FETCH = r"""
(() => {
  const prevFetch = window.fetch.bind(window);
  window.__oldSnap = { arm: false, hold: false, path: '', jsonRead: false, release: null };
  window.__poisonTitle = 'OLD_SNAPSHOT_POISON_TITLE';
  window.__poisonText = 'OLD_SNAPSHOT_ONLY_PROMPT';
  window.fetch = (url, options = {}) => {
    const raw = typeof url === 'string' ? url : String((url && url.url) || url);
    const path = raw.split('?')[0];
    const cfg = window.__oldSnap;
    if (cfg.arm && path === cfg.path) {
      cfg.arm = false;
      const wrap = (response) => new Proxy(response, {
        get(target, prop) {
          if (prop === 'json') {
            return async () => {
              const data = await target.json();
              const out = { ...data,
                state: { ...data.state, title: window.__poisonTitle },
                history: [...data.history, { type: 'user', n: 999, text: window.__poisonText,
                                            images: 0, queued: false, pictures: [] }] };
              cfg.jsonRead = true;
              return out;
            };
          }
          const value = target[prop];
          return typeof value === 'function' ? value.bind(target) : value;
        },
      });
      if (cfg.hold) {
        return new Promise((resolve, reject) => {
          cfg.release = () => prevFetch(url, { ...options, signal: undefined }).then(
            (r) => resolve(wrap(r)), reject);
        });
      }
      return prevFetch(url, options).then(wrap);
    }
    return prevFetch(url, options);
  };
})();
"""


def test_pregreeting_connecting_error_one_bounded_timer_fires(tmp_path, page):
    a = cs._seed(tmp_path, title="Alpha", journal=cs._turns(1, "Alpha"))
    httpd, hub = cs._server(tmp_path)
    try:
        cs._open(page, httpd, hub, init=cs.FAKE_EVENT_SOURCE + TIMER_HOOK)
        _start_open(page, a.name, "open")
        page.wait_for("__streams.length === 1")
        before = page.eval("""(() => {
          const s = __streams[0];
          s.readyState = EventSource.CONNECTING;
          window.__track1000 = true;
          s.onerror();
          s.onerror();
          return { timers: __timerCount(2500), delays: __helloTimers.delays, done: __openState.open.done,
                   reconnecting: view.reconnecting, noticeHidden: document.getElementById('notice').hidden,
                   sessionReadySet: sessionReady !== null, streamReadySet: view.streamReady !== null,
                   streamOpen: !s.closed && view.stream === s };
        })()""")
        assert before == {"timers": 1, "delays": [2500], "done": False, "reconnecting": False,
                          "noticeHidden": True, "sessionReadySet": True, "streamReadySet": True,
                          "streamOpen": True}

        assert page.eval("__fireTimers(2500)") == 1
        page.wait_for("window.__openState.open.done === true")
        after = page.eval("""(() => {
          const notice = document.getElementById('notice');
          return { ok: __openState.open.ok, err: __openState.open.err, reconnecting: view.reconnecting,
                   noticeHidden: notice.hidden, noticeHasText: notice.textContent.trim().length > 0,
                   sessionReady: sessionReady !== null, timers: __timerCount(2500),
                   watchTimers: __timerCount(1000), delays: __helloTimers.delays };
        })()""")
        assert after == {"ok": True, "err": None, "reconnecting": True, "noticeHidden": False,
                         "noticeHasText": True, "sessionReady": False, "timers": 0, "watchTimers": 0,
                         "delays": [2500]}
    finally:
        cs._stop(httpd)


def test_pregreeting_hello_and_session_switch_cancel_bounded_timer(tmp_path, page):
    a = cs._seed(tmp_path, title="Alpha", journal=cs._turns(1, "Alpha"))
    b = cs._seed(tmp_path, title="Beta", journal=cs._turns(1, "Beta"))
    httpd, hub = cs._server(tmp_path)
    try:
        cs._open(page, httpd, hub, init=cs.FAKE_EVENT_SOURCE + TIMER_HOOK)
        _start_open(page, a.name, "a1")
        page.wait_for("__streams.length === 1")
        page.eval("""(() => {
          const s = __streams[0];
          s.readyState = EventSource.CONNECTING;
          s.onerror();
          return true;
        })()""")
        assert page.eval("__timerCount(2500)") == 1
        _hello(page, 0, seq=1)
        page.wait_for("window.__openState.a1.done === true")
        after_hello = page.eval("""(() => ({
          ok: __openState.a1.ok, err: __openState.a1.err, timers: __timerCount(2500),
          reconnecting: view.reconnecting, noticeHidden: document.getElementById('notice').hidden,
          sessionReady: sessionReady !== null, firedLeft: __fireTimers(2500) }))()""")
        assert after_hello == {"ok": True, "err": None, "timers": 0, "reconnecting": False,
                               "noticeHidden": True, "sessionReady": False, "firedLeft": 0}
        assert page.eval("view.reconnecting") is False

        _start_open(page, b.name, "b1")
        page.wait_for("__streams.length === 2")
        page.eval("""(() => {
          const s = __streams[1];
          s.readyState = EventSource.CONNECTING;
          s.onerror();
          return true;
        })()""")
        assert page.eval("__timerCount(2500) === 1 && __openState.b1.done === false") is True
        cs._click_row(page, a.name)
        page.wait_for("__streams.length === 3")
        page.wait_for("window.__openState.b1.done === true")
        after_switch = page.eval("""(() => ({
          bOk: __openState.b1.ok, timers: __timerCount(2500), oldClosed: __streams[1].closed,
          reconnecting: view.reconnecting }))()""")
        assert after_switch == {"bOk": False, "timers": 0, "oldClosed": True, "reconnecting": False}
        _hello(page, 2, seq=2)
        cs._ready(page, a.name)
        assert page.eval("__timerCount(2500)") == 0
    finally:
        cs._stop(httpd)


def test_pregreeting_closed_error_immediate_watch_server_recovery(tmp_path, page):
    a = cs._seed(tmp_path, title="Alpha", journal=cs._turns(1, "Alpha"))
    httpd, hub = cs._server(tmp_path)
    try:
        cs._open(page, httpd, hub, init=cs.FAKE_EVENT_SOURCE + TIMER_HOOK, hash=a.name)
        page.wait_for("__streams.length === 1")
        _start_open(page, a.name, "closedOpen")
        page.wait_for("__streams.length === 2 && view.stream === __streams[1]")
        sync_probe = page.eval("""(() => {
          window.__track1000 = true;
          const s = __streams[1];
          s.readyState = EventSource.CLOSED;
          s.onerror();
          const notice = document.getElementById('notice');
          return { timers2500: __timerCount(2500), timers1000: __timerCount(1000), delays: __helloTimers.delays,
                   reconnecting: view.reconnecting, noticeHidden: notice.hidden,
                   noticeText: notice.textContent.trim().length, sessionReadyNull: sessionReady === null,
                   streamStillCurrent: view.stream === s };
        })()""")
        assert sync_probe["timers2500"] == 0 and sync_probe["delays"] == [1000]
        assert sync_probe["timers1000"] == 1
        assert sync_probe["reconnecting"] is True and sync_probe["noticeHidden"] is False
        assert sync_probe["noticeText"] > 0 and sync_probe["sessionReadyNull"] is True
        assert sync_probe["streamStillCurrent"] is True

        page.wait_for("window.__openState.closedOpen.done === true")
        assert page.eval("__openState.closedOpen.ok") is True
        assert page.eval("__timerCount(1000) === 1 && __timerCount(2500) === 0") is True

        assert page.eval("__fireTimers(1000)") == 1
        page.wait_for("__streams.length === 3 && view.stream === __streams[2]", timeout=15)
        _hello(page, 2, seq=3)
        cs._ready(page, a.name)
        recovered = page.eval("""(() => ({
          reconnecting: view.reconnecting, noticeHidden: document.getElementById('notice').hidden,
          timers1000: __timerCount(1000), timers2500: __timerCount(2500),
          streamUrl: __streams[2].url, session: view.session }))()""")
        assert recovered["reconnecting"] is False and recovered["noticeHidden"] is True
        assert recovered["timers1000"] == 0 and recovered["timers2500"] == 0
        assert recovered["session"] == a.name and f"/api/sessions/{a.name}/events" in recovered["streamUrl"]
    finally:
        cs._stop(httpd)


def test_jobs_resync_snapshot_500_shows_retry_and_blocks_until_retry(tmp_path, page):
    a = cs._seed(tmp_path, title="Alpha", journal=cs._turns(2, "Alpha"))
    httpd, hub = cs._server(tmp_path)
    try:
        cs._open(page, httpd, hub, init=cs.FAKE_EVENT_SOURCE, hash=a.name)
        page.wait_for("__streams.length === 1")
        _hello(page, 0, seq=1)
        cs._ready(page, a.name)

        _start_open(page, a.name, "resync500")
        page.wait_for("__streams.length === 2 && view.stream === __streams[1]")
        page.eval(f"__gateFetch('/api/sessions/{a.name}', 'fail500')")
        _hello(page, 1, jobs_resync=True, resumed=False, seq=2)
        page.wait_for(f"view.failedSession === {json.dumps(a.name)} && view.stream === null"
                      " && window.__openState.resync500.done === true")

        failed = page.eval("""(() => {
          const overlay = document.getElementById('session-loading');
          const button = overlay.querySelector('button');
          const notice = document.getElementById('notice');
          return { ok: __openState.resync500.ok, err: __openState.resync500.err,
                    oldClosed: __streams[1].closed, oldReadyState: __streams[1].readyState,
                    session: view.session, failed: view.failedSession, stream: view.stream,
                    reconnecting: view.reconnecting, loading: view.loadingSession,
                    overlayHidden: overlay.hidden, overlayVisible: overlay.checkVisibility(),
                    hasRetryButton: Boolean(button) && button.type === 'button',
                    mainLoading: document.querySelector('main').classList.contains('loading-session'),
                    logInert: document.getElementById('log').inert,
                    noticeHidden: notice.hidden, noticeHasText: notice.textContent.trim().length > 0 };
        })()""")
        assert failed["ok"] is False and failed["err"] is None
        assert failed["oldClosed"] is True and failed["oldReadyState"] == 2
        assert failed["session"] == a.name and failed["failed"] == a.name and failed["stream"] is None
        assert failed["reconnecting"] is False and failed["loading"] is None
        assert failed["overlayHidden"] is False and failed["overlayVisible"] is True
        assert failed["hasRetryButton"] is True and failed["mainLoading"] is True and failed["logInert"] is True
        assert failed["noticeHidden"] is False and failed["noticeHasText"] is True
        assert page.eval("ensureSession()") is False

        click(page, "#session-loading button")
        page.wait_for("__streams.length === 3 && view.stream === __streams[2]")
        _hello(page, 2, seq=3)
        cs._ready(page, a.name)
        recovered = page.eval("""(() => ({
          session: view.session, failed: view.failedSession,
          overlayHidden: document.getElementById('session-loading').hidden,
          mainLoading: document.querySelector('main').classList.contains('loading-session'),
          logInert: document.getElementById('log').inert, noticeHidden: document.getElementById('notice').hidden,
          newStreamLive: !view.stream.closed, oldStreamClosed: __streams[1].closed }))()""")
        assert recovered == {"session": a.name, "failed": None, "overlayHidden": True, "mainLoading": False,
                             "logInert": False, "noticeHidden": True, "newStreamLive": True, "oldStreamClosed": True}
        assert page.eval("ensureSession()") is True
    finally:
        cs._stop(httpd)


def test_stale_fail_resync_after_switch_preserves_session_stream_and_notice(tmp_path, page):
    a = cs._seed(tmp_path, title="Alpha", journal=cs._turns(1, "Alpha"))
    b = cs._seed(tmp_path, title="Beta", journal=cs._turns(1, "Beta"))
    httpd, hub = cs._server(tmp_path)
    try:
        cs._open(page, httpd, hub, init=cs.FAKE_EVENT_SOURCE + LATE_FAIL_FETCH, hash=a.name)
        page.wait_for("__streams.length === 1")
        _hello(page, 0, seq=1)
        cs._ready(page, a.name)

        _start_open(page, a.name, "aStale")
        page.wait_for("__streams.length === 2 && view.stream === __streams[1]")
        page.eval(f"window.__lateFail.path = '/api/sessions/{a.name}'; window.__lateFail.arm = true; true")
        _hello(page, 1, jobs_resync=True, resumed=False, seq=2)
        page.wait_for("window.__lateFail.rejects.length === 1")

        cs._click_row(page, b.name)
        page.wait_for("__streams.length === 3 && view.stream === __streams[2]")
        _hello(page, 2, seq=30)
        cs._ready(page, b.name)

        notice_before = page.eval("""(() => {
          const s = __streams[2];
          s.readyState = EventSource.OPEN;
          s.onerror();
          return { text: document.getElementById('notice').textContent,
                   hidden: document.getElementById('notice').hidden,
                   reconnecting: view.reconnecting };
        })()""")
        assert notice_before["text"] and notice_before["hidden"] is False and notice_before["reconnecting"] is True

        page.eval("""new Promise((resolve) => {
          window.__lateFail.rejects[0](new Error('late network failure from old session'));
          setTimeout(resolve, 0);
        })""")
        page.wait_for("window.__openState.aStale.done === true")

        after = page.eval("""(() => {
          const notice = document.getElementById('notice');
          return { aOk: __openState.aStale.ok, session: view.session, failed: view.failedSession,
                   loading: view.loadingSession, streamIsNew: view.stream === __streams[2],
                   newStreamOpen: !__streams[2].closed, reconnecting: view.reconnecting,
                   noticeText: notice.textContent, noticeHidden: notice.hidden,
                   overlayHidden: document.getElementById('session-loading').hidden,
                   logInert: document.getElementById('log').inert };
        })()""")
        assert after == {"aOk": False, "session": b.name, "failed": None, "loading": None,
                         "streamIsNew": True, "newStreamOpen": True, "reconnecting": True,
                         "noticeText": notice_before["text"], "noticeHidden": False,
                         "overlayHidden": True, "logInert": False}
    finally:
        cs._stop(httpd)


@pytest.mark.parametrize("phase", ["get", "draw"])
def test_hello_during_pending_resync_resumed_is_dropped_and_waits(tmp_path, page, phase):
    marker = "RESYNC_PENDING_LIVE_MARKER"
    a = cs._seed(tmp_path, title="Alpha", journal=cs._turns(30, "Q", markdown=True))
    httpd, hub = cs._server(tmp_path)
    try:
        cs._open(page, httpd, hub, init=cs.FAKE_EVENT_SOURCE, hash=a.name)
        page.wait_for("__streams.length === 1")
        _hello(page, 0, seq=1)
        cs._ready(page, a.name)

        _start_open(page, a.name, "a")
        page.wait_for("__streams.length === 2 && view.stream === __streams[1]")

        if phase == "get":
            page.eval(f"__gateFetch('/api/sessions/{a.name}', 'hold')")
            _hello(page, 1, jobs_resync=True, resumed=False, seq=10)
            page.wait_for("window.__gates[window.__gates.length - 1].waiting === true")
        else:
            cs._pause_replay(page)
            _hello(page, 1, jobs_resync=True, resumed=False, seq=10)
            page.wait_for("view.replaying === true && __timerGate.queue.length > 0")

        title_before = page.eval("view.state.title")
        you_before = page.eval("document.querySelectorAll('#log .you').length")
        assert 0 < you_before <= 30
        if phase == "draw":
            assert you_before < 30, "replay must be genuinely mid-chunk when the second hello arrives"

        probe = page.eval(f"""(() => {{
          __emit(1, {{ type: 'hello', state: {{ ...view.state, title: 'DROP_ME_TITLE' }},
            jobs_resync: false, resumed: true, seq: 11 }});
          __emit(1, {{ type: 'assistant', text: {json.dumps(marker)}, seq: 999999 }});
          return {{ streams: __streams.length, sameStream: view.stream === __streams[1],
                    streamClosed: __streams[1].closed, openDone: __openState.a.done,
                    openOk: __openState.a.ok, title: view.state.title,
                    markerShown: document.getElementById('log').textContent.includes({json.dumps(marker)}),
                    youCount: document.querySelectorAll('#log .you').length,
                    replaying: view.replaying, sessionReadySet: sessionReady !== null }};
        }})()""")
        assert probe["streams"] == 2 and probe["sameStream"] is True and probe["streamClosed"] is False
        assert probe["openDone"] is False and probe["openOk"] is None and probe["sessionReadySet"] is True
        assert probe["title"] == title_before and probe["title"] != "DROP_ME_TITLE"
        assert probe["markerShown"] is False and probe["youCount"] == you_before

        if phase == "get":
            assert probe["replaying"] is False
            page.eval("window.__gates[window.__gates.length - 1].release()")
        else:
            assert probe["replaying"] is True
            cs._resume_replay(page)

        page.wait_for("window.__openState.a && window.__openState.a.done === true"
                      " && !view.replaying && !view.partialLog", timeout=20)
        cs._ready(page, a.name)
        expected_users = [f"Q {i}" for i in range(1, 31)]
        server_title = _api_get(httpd, hub, f"/api/sessions/{a.name}")["state"]["title"]
        final = page.eval(f"""(() => {{
          const logEl = document.getElementById('log');
          const users = [...logEl.querySelectorAll('.you .text')].map((n) => n.textContent);
          const allYou = [...logEl.querySelectorAll('.you')];
          const lastYou = allYou[allYou.length - 1];
          const markerSays = [...logEl.querySelectorAll('.say')]
            .filter((n) => n.textContent.includes({json.dumps(marker)}));
          const children = [...logEl.children];
          return {{ ok: __openState.a.ok, err: __openState.a.err,
                    streams: __streams.length, sameStream: view.stream === __streams[1],
                    streamClosed: __streams[1].closed,
                    userCount: allYou.length, users, markerCount: markerSays.length,
                    markerAfterLastUser: markerSays.length === 1
                      && children.indexOf(markerSays[0]) > children.lastIndexOf(lastYou),
                    title: view.state.title, domTitle: document.getElementById('title').textContent,
                    replaying: view.replaying, partial: view.partialLog, sessionReady: sessionReady !== null }};
        }})()""")
        assert final["ok"] is True and final["err"] is None
        assert final["streams"] == 2 and final["sameStream"] is True and final["streamClosed"] is False
        assert final["userCount"] == 30 and final["users"] == expected_users
        assert final["markerCount"] == 1 and final["markerAfterLastUser"] is True
        assert final["title"] == server_title and final["title"] != "DROP_ME_TITLE"
        assert final["domTitle"] == server_title
        assert final["replaying"] is False and final["partial"] is False and final["sessionReady"] is False
    finally:
        page.eval("__timerGate.hold = false")
        cs._stop(httpd)


@pytest.mark.parametrize("phase,resumed,jobs_resync", [("get", False, False), ("draw", True, True)])
def test_hello_during_pending_resync_reopen_ignores_stale_and_dedups_drafts(
    tmp_path, page, phase, resumed, jobs_resync,
):
    draft = "DRAFT_RESTORE_TOKEN"
    returned_once = [{"type": "returned", "seq": 500, "texts": [draft], "images": []}]
    a = cs._seed(tmp_path, title="Alpha", journal=cs._turns(30, "Q", markdown=True))
    httpd, hub = cs._server(tmp_path)
    try:
        cs._open(page, httpd, hub, init=cs.FAKE_EVENT_SOURCE + LATE_SNAP_FETCH, hash=a.name)
        page.wait_for("__streams.length === 1")
        _hello(page, 0, seq=1)
        cs._ready(page, a.name)
        page.eval("document.getElementById('input').value = ''")

        _start_open(page, a.name, "first")
        page.wait_for("__streams.length === 2 && view.stream === __streams[1]")

        hold = "true" if phase == "get" else "false"
        page.eval(f"Object.assign(window.__oldSnap, {{ path: '/api/sessions/{a.name}', hold: {hold},"
                  f" jsonRead: false }});"
                  " window.__oldSnap.arm = true; true")
        if phase == "draw":
            cs._pause_replay(page)
        _hello(page, 1, jobs_resync=True, resumed=False, seq=50, returned=returned_once)
        if phase == "get":
            page.wait_for("typeof window.__oldSnap.release === 'function'")
        else:
            page.wait_for("view.replaying === true && __timerGate.queue.length > 0")

        first_restore = page.eval("""(() => ({
          value: document.getElementById('input').value, stored: drafts[view.session] }))()""")
        assert first_restore == {"value": draft, "stored": draft}

        immediate = page.eval(f"""(() => {{
          __emit(1, {{ type: 'assistant', text: 'OLD_PENDING_MARKER', seq: 999999 }});
          __emit(1, {{ type: 'hello', state: view.state, jobs_resync: {json.dumps(jobs_resync)},
            resumed: {json.dumps(resumed)}, seq: 51, returned: {json.dumps(returned_once)} }});
          return {{ oldClosed: __streams[1].closed, oldReadyState: __streams[1].readyState,
                    streamMovedOffOld: view.stream !== __streams[1],
                    inputValue: document.getElementById('input').value }};
        }})()""")
        assert immediate == {"oldClosed": True, "oldReadyState": 2, "streamMovedOffOld": True, "inputValue": draft}

        if phase == "draw":
            cs._resume_replay(page)
        page.wait_for("__streams.length === 3 && view.stream === __streams[2]", timeout=20)
        _hello(page, 2, seq=60, returned=returned_once)
        cs._ready(page, a.name)
        page.wait_for("window.__openState.first.done === true")

        if phase == "get":
            page.eval("(() => { const release = window.__oldSnap.release; window.__oldSnap.release = null;"
                      " release(); return true; })()")
            page.wait_for("window.__oldSnap.jsonRead === true")
        page.eval("new Promise(r => setTimeout(r, 0))")

        expected_users = [f"Q {i}" for i in range(1, 31)]
        server_title = _api_get(httpd, hub, f"/api/sessions/{a.name}")["state"]["title"]
        final = page.eval("""(() => {
          const logEl = document.getElementById('log');
          const users = [...logEl.querySelectorAll('.you .text')].map((n) => n.textContent);
          return { streams: __streams.length, oldClosed: __streams[1].closed,
                   currentIsNew: view.stream === __streams[2], newOpen: !__streams[2].closed,
                   firstOk: __openState.first.ok, firstErr: __openState.first.err,
                   session: view.session, loading: view.loadingSession, failed: view.failedSession,
                   replaying: view.replaying, partial: view.partialLog,
                   userCount: users.length, users,
                   title: view.state.title, poisonTitle: window.__poisonTitle,
                   poisonTextInLog: logEl.textContent.includes(window.__poisonText),
                   oldPendingInLog: logEl.textContent.includes('OLD_PENDING_MARKER'),
                   inputValue: document.getElementById('input').value, storedDraft: drafts[view.session] };
        })()""")
        assert final["streams"] == 3 and final["oldClosed"] is True
        assert final["currentIsNew"] is True and final["newOpen"] is True
        assert final["firstOk"] is False and final["firstErr"] is None
        assert final["session"] == a.name and final["loading"] is None and final["failed"] is None
        assert final["replaying"] is False and final["partial"] is False
        assert final["userCount"] == 30 and final["users"] == expected_users
        assert final["title"] == server_title and final["title"] != final["poisonTitle"]
        assert final["poisonTextInLog"] is False and final["oldPendingInLog"] is False
        assert final["inputValue"] == draft and final["storedDraft"] == draft
    finally:
        page.eval("__timerGate.hold = false")
        cs._stop(httpd)


def test_strict_remove_waiting_by_id_and_returned_sync_without_loss(tmp_path, page):
    a = cs._seed(tmp_path, title="Alpha", journal=cs._turns(1, "Alpha"))
    httpd, hub = cs._server(tmp_path)
    try:
        cs._open(page, httpd, hub, init=cs.FAKE_EVENT_SOURCE, hash=a.name)
        page.wait_for("__streams.length === 1")
        _hello(page, 0, seq=1)
        cs._ready(page, a.name)

        page.eval("""setState({ ...view.state,
          queued: ['same', 'same', 'steer-text'],
          queued_messages: [
            { id: 'q1', text: 'same', mode: 'queue' },
            { id: 'q2', text: 'same', mode: 'queue' },
            { id: 'q3', text: 'steer-text', mode: 'steer' },
          ] })""")

        noop_probe = page.eval("""(() => {
          __emit(0, { type: 'user', n: 10, text: 'same', images: 0, seq: 101 });
          __emit(0, { type: 'user', n: 11, text: 'steer-text', images: 0, seq: 102 });
          __emit(0, { type: 'user', queued: true, text: 'steer-text', images: 0, seq: 103 });
          __emit(0, { type: 'user', queued: true, text: 'same', images: 0, seq: 104 });
          return { ids: view.waiting.map(n => n.dataset.id),
                   domIds: [...document.querySelectorAll('#outbox .note.queued')].map(n => n.dataset.id),
                   stateIds: view.state.queued_messages.map(e => e.id),
                   hidden: document.getElementById('outbox').hidden };
        })()""")
        assert noop_probe == {"ids": ["q1", "q2", "q3"], "domIds": ["q1", "q2", "q3"],
                              "stateIds": ["q1", "q2", "q3"], "hidden": False}

        by_id = page.eval("""(() => {
          __emit(0, { type: 'user', n: 12, text: 'same', queue_id: 'q1', images: 0, seq: 105 });
          const afterFirst = { ids: view.waiting.map(n => n.dataset.id),
            domIds: [...document.querySelectorAll('#outbox .note.queued')].map(n => n.dataset.id),
            stateIds: view.state.queued_messages.map(e => e.id) };
          __emit(0, { type: 'user', queued: true, text: 'same', queue_id: 'q2', images: 0, seq: 106 });
          const afterQueue = { ids: view.waiting.map(n => n.dataset.id),
            domIds: [...document.querySelectorAll('#outbox .note.queued')].map(n => n.dataset.id) };
          __emit(0, { type: 'user', n: 13, text: 'steer-text', queue_id: 'missing-id', images: 0, seq: 107 });
          const afterMissing = { ids: view.waiting.map(n => n.dataset.id),
            domIds: [...document.querySelectorAll('#outbox .note.queued')].map(n => n.dataset.id) };
          return { afterFirst, afterQueue, afterMissing };
        })()""")
        assert by_id["afterFirst"] == {"ids": ["q2", "q3"], "domIds": ["q2", "q3"], "stateIds": ["q2", "q3"]}
        assert by_id["afterQueue"] == {"ids": ["q3"], "domIds": ["q3"]}
        assert by_id["afterMissing"] == {"ids": ["q3"], "domIds": ["q3"]}

        ret_probe = page.eval("""(() => {
          setState({ ...view.state,
            queued: ['dup-text', 'dup-text'],
            queued_messages: [
              { id: 'r1', text: 'dup-text', mode: 'steer' },
              { id: 'r2', text: 'dup-text', mode: 'steer' },
            ] });
          __emit(0, { type: 'returned', seq: 200, texts: ['dup-text'], images: [], not_sent: ['dup-text'] });
          const box = document.getElementById('outbox');
          const first = { waitingCount: view.waiting.length, domCount: box.querySelectorAll('.note.queued').length,
            childCount: box.children.length, inSync: [...box.children].every(n => view.waiting.includes(n)),
            remainingIds: view.waiting.map(n => n.dataset.id),
            inputHasDraft: document.getElementById('input').value.includes('dup-text') };
          __emit(0, { type: 'returned', seq: 201, texts: ['dup-text'], images: [], not_sent: ['dup-text'] });
          const second = { waitingCount: view.waiting.length, domCount: box.querySelectorAll('.note.queued').length,
            childCount: box.children.length, hidden: box.hidden,
            inputOccurrences: document.getElementById('input').value.split('dup-text').length - 1 };
          return { first, second };
        })()""")
        assert ret_probe["first"] == {"waitingCount": 1, "domCount": 1, "childCount": 1, "inSync": True,
                                      "remainingIds": ["r2"], "inputHasDraft": True}
        assert ret_probe["second"] == {"waitingCount": 0, "domCount": 0, "childCount": 0, "hidden": True,
                                       "inputOccurrences": 2}
    finally:
        cs._stop(httpd)


def test_sentpics_and_pictures_rules_on_user_and_returned(tmp_path, page):
    a = cs._seed(tmp_path, title="Alpha", journal=[], images={"0002.png": cs.PNG})
    httpd, hub = cs._server(tmp_path)
    try:
        cs._open(page, httpd, hub, init=cs.FAKE_EVENT_SOURCE, hash=a.name)
        page.wait_for("__streams.length === 1")
        _hello(page, 0, seq=1)
        cs._ready(page, a.name)

        probe = page.eval(f"""(() => {{
          view.sentPics = ['data:image/png;base64,STALE_SENT_PICS'];
          __emit(0, {{ type: 'user', n: 0, text: 'with server pictures', images: 1, pictures: ['0002.png'], seq: 30 }});
          const firstYou = document.querySelectorAll('#log .you')[0];
          const firstImgs = [...firstYou.querySelectorAll('.pics img')];
          const sentPicsAfterFirst = view.sentPics;
          const firstPaths = firstImgs.map(i => new URL(i.src).pathname);

          view.sentPics = ['data:image/png;base64,SENTPIC_FALLBACK'];
          __emit(0, {{ type: 'user', n: 1, text: 'fallback from sentPics', images: 1, seq: 31 }});
          const secondYou = document.querySelectorAll('#log .you')[1];
          const secondSrcs = [...secondYou.querySelectorAll('.pics img')].map(i => i.getAttribute('src'));
          const sentPicsAfterSecond = view.sentPics;

          view.sentPics = ['data:image/png;base64,SHOULD_NOT_ATTACH'];
          __emit(0, {{ type: 'user', n: 2, text: 'plain text prompt', images: 0, seq: 32 }});
          const thirdYou = document.querySelectorAll('#log .you')[2];
          const sentPicsAfterText = view.sentPics;

          view.sentPics = ['data:image/png;base64,CLEAR_ON_RETURN'];
          __emit(0, {{ type: 'returned', seq: 33, texts: [],
            images: [{{ name: 'back.png', data: '{_b64(cs.PNG)}', url: 'data:image/png;base64,{_b64(cs.PNG)}' }}] }});
          return {{
            youCount: document.querySelectorAll('#log .you').length,
            firstPaths, firstAllData: firstImgs.some(i => i.getAttribute('src').startsWith('data:')),
            sentPicsAfterFirst, secondSrcs, sentPicsAfterSecond,
            thirdPicsCount: thirdYou.querySelectorAll('.pics').length,
            thirdImgCount: thirdYou.querySelectorAll('img').length,
            thirdText: thirdYou.querySelector('.text').textContent,
            sentPicsAfterText, sentPicsAfterReturn: view.sentPics,
            imageReturnedToComposer: view.images.some(img => img.name === 'back.png'),
          }};
        }})()""")
        expected_path = f"/api/sessions/{a.name}/images/0002.png"
        assert probe["youCount"] == 3
        assert probe["firstPaths"] == [expected_path] and probe["firstAllData"] is False
        assert probe["sentPicsAfterFirst"] is None and probe["sentPicsAfterSecond"] is None
        assert probe["secondSrcs"] == ["data:image/png;base64,SENTPIC_FALLBACK"]
        assert probe["thirdPicsCount"] == 0 and probe["thirdImgCount"] == 0
        assert probe["thirdText"] == "plain text prompt"
        assert probe["sentPicsAfterText"] is None
        assert probe["sentPicsAfterReturn"] is None and probe["imageReturnedToComposer"] is True
    finally:
        cs._stop(httpd)


def test_recovered_prompt_across_resync_no_duplicate_and_live_turn_folds(tmp_path, page):
    a = cs._seed(tmp_path, title="Resync", journal=())
    cs._resync_journal(a)
    httpd, hub = cs._server(tmp_path)
    try:
        cs._open(page, httpd, hub, init=cs.FAKE_EVENT_SOURCE, hash=a.name)
        page.wait_for("__streams.length === 1")
        _hello(page, 0, seq=1)
        cs._ready(page, a.name)

        prior = page.eval("""(() => ({
          users: document.querySelectorAll('#log .you').length,
          foldedTurns: document.querySelectorAll('#log .turn:not(.live)').length }))()""")
        assert prior["users"] == 1 and prior["foldedTurns"] >= 1, prior

        # * A non-queued prompt lands in the journal between the first snapshot and the resync subscription.
        log_path = a / "log" / "journal.jsonl"
        with log_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"ts": 500.0, "turn": 2, "kind": "user", "text": "Recovered gap prompt",
                                     "images": 0}) + "\n")
        hist_users = [h for h in history(a) if h["type"] == "user" and not h.get("queued")]
        assert len(hist_users) == 2 and hist_users[1]["text"] == "Recovered gap prompt"
        n_expected = hist_users[1]["n"]

        _start_open(page, a.name, "resync")
        page.wait_for("__streams.length === 2 && view.stream === __streams[1]")
        page.eval(f"""(() => {{
          __emit(1, {{ type: 'hello', state: view.state, jobs_resync: true, resumed: false, seq: 500 }});
          __emit(1, {{ type: 'user', n: {n_expected}, text: 'Recovered gap prompt', images: 0, seq: 999999 }});
          return true;
        }})()""")
        page.wait_for("window.__openState.resync && window.__openState.resync.done === true && !view.replaying",
                      timeout=20)
        cs._ready(page, a.name)

        after_resync = page.eval("""(() => {
          const texts = [...document.querySelectorAll('#log .you .text')].map(n => n.textContent);
          return { users: texts, recoveredCount: texts.filter(t => t === 'Recovered gap prompt').length };
        })()""")
        assert after_resync["recoveredCount"] == 1 and after_resync["users"].count("First question") == 1
        assert len(after_resync["users"]) == prior["users"] + 1

        mid = page.eval("""(() => {
          __emit(1, { type: 'user', n: 2, text: 'Live prompt after resync', images: 0, seq: 100000 });
          __emit(1, { type: 'model_call', turn: 3, seq: 100001 });
          __emit(1, { type: 'tool_start', name: 'bash', args: { command: 'echo live-fold-marker' },
            call_id: 'live-c1', seq: 100002 });
          const you3s = [...document.querySelectorAll('#log .you')]
            .filter(n => n.querySelector('.text')?.textContent === 'Live prompt after resync');
          const you3 = you3s[0];
          const live = document.querySelectorAll('#log .turn.live');
          const liveTurn = live[0];
          return {
            you3Count: you3s.length, liveCount: live.length,
            liveAfterYou3: Boolean(you3 && liveTurn
              && (you3.compareDocumentPosition(liveTurn) & Node.DOCUMENT_POSITION_FOLLOWING)),
            stepsInLive: liveTurn ? liveTurn.querySelectorAll('.step[data-kind="tool"]').length : 0,
            cmdInLive: liveTurn ? liveTurn.textContent.includes('echo live-fold-marker') : false,
            cmdInOldFolded: [...document.querySelectorAll('#log .turn:not(.live)')]
              .some(n => n.textContent.includes('echo live-fold-marker')),
          };
        })()""")
        assert mid["you3Count"] == 1 and mid["liveCount"] == 1 and mid["liveAfterYou3"] is True
        assert mid["stepsInLive"] >= 1 and mid["cmdInLive"] is True and mid["cmdInOldFolded"] is False

        done = page.eval("""(() => {
          __emit(1, { type: 'tool_end', name: 'bash', call_id: 'live-c1', output: 'done',
            ok: true, status: '', seq: 100003 });
          __emit(1, { type: 'assistant', text: 'Live answer three', seq: 100004 });
          __emit(1, { type: 'turn_end', status: 'replied', summary: '', elapsed_s: 1, seq: 100005 });
          __emit(1, { type: 'idle', state: { ...view.state, busy: false }, seq: 100006 });
          const logEl = document.getElementById('log');
          const yous = [...logEl.querySelectorAll('.you')];
          const byText = (text) => yous.filter(n => n.querySelector('.text')?.textContent === text);
          const you1 = byText('First question')[0], you2 = byText('Recovered gap prompt')[0];
          const you3 = byText('Live prompt after resync')[0];
          const answer = [...logEl.querySelectorAll('.say')].find(n => n.textContent.includes('Live answer three'));
          const follows = (a, b) => Boolean(a && b
            && (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING));
          const folded = [...logEl.querySelectorAll('.turn:not(.live)')]
            .find(n => n.textContent.includes('echo live-fold-marker'));
          return {
            liveLeft: logEl.querySelectorAll('.turn.live').length,
            you2Count: byText('Recovered gap prompt').length, you3Count: byText('Live prompt after resync').length,
            totalYou: yous.length,
            orderOk: follows(you1, you2) && follows(you2, you3) && follows(you3, answer),
            foldedAfterYou3: follows(you3, folded),
          };
        })()""")
        assert done == {"liveLeft": 0, "you2Count": 1, "you3Count": 1, "totalYou": prior["users"] + 2,
                        "orderOk": True, "foldedAfterYou3": True}
    finally:
        cs._stop(httpd)


def test_end_to_end_composer_prompt_image_then_text_and_reopen(tmp_path, page):
    # * Keep the project workdir outside tmp_path so git checkpoints never scan FREEHAND_HOME itself.
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    png = make_png(4, 3, tag=b"e2e-image")
    srv = FakeResponses([[say("reply one")], [say("reply two")]])
    _configure_fake_model(srv, project_dir)
    httpd, hub = cs._server(tmp_path)
    try:
        cs._open(page, httpd, hub)
        cs._open_folder(page, project_dir)
        page.eval("""(() => {
          const bytes = Uint8Array.from(atob(B64), ch => ch.charCodeAt(0));
          attach([new File([bytes], 'one.png', { type: 'image/png' })]);
        })()""".replace("B64", json.dumps(_b64(png))))
        page.wait_for("view.images.length === 1 && pendingAttachments().length === 0")
        e2e._type(page, "first image prompt")
        page.wait_for("document.getElementById('input').value === 'first image prompt'")
        page.eval("document.getElementById('composer').requestSubmit()")
        page.wait_for("document.getElementById('log').textContent.includes('reply one')"
                      " && document.querySelectorAll('#log .you').length === 1"
                      " && view.state && view.state.busy === false && !view.sending", timeout=20)

        e2e._type(page, "second text prompt")
        page.wait_for("document.getElementById('input').value === 'second text prompt'")
        page.eval("document.getElementById('composer').requestSubmit()")
        page.wait_for("document.getElementById('log').textContent.includes('reply two')"
                      " && document.querySelectorAll('#log .you').length === 2"
                      " && view.state && view.state.busy === false && !view.sending", timeout=20)

        live = page.eval("""(() => {
          const yous = [...document.querySelectorAll('#log .you')];
          return { texts: yous.map(n => n.querySelector('.text')?.textContent),
                   firstImgs: yous[0].querySelectorAll('.pics img').length,
                   firstSrc: yous[0].querySelector('.pics img')?.src || '',
                   secondImgs: yous[1].querySelectorAll('img').length,
                   secondPics: yous[1].querySelectorAll('.pics').length,
                   liveTurns: document.querySelectorAll('#log .turn.live').length };
        })()""")
        assert live["texts"] == ["first image prompt", "second text prompt"]
        assert live["firstImgs"] == 1 and "/images/" in live["firstSrc"] and live["firstSrc"].startswith("http")
        assert live["secondImgs"] == 0 and live["secondPics"] == 0 and live["liveTurns"] == 0
        sid = page.eval("view.session")
        assert len(srv.requests) == 2

        page.call("Page.reload", {"ignoreCache": True})
        page.wait_for("typeof view !== 'undefined' && Boolean(view.overview) && view.session !== null", timeout=20)
        cs._ready(page, sid)
        page.eval("for (const img of document.querySelectorAll('#log .you img')) img.loading = 'eager'")
        page.wait_for("document.querySelectorAll('#log .you img').length === 1"
                      " && [...document.querySelectorAll('#log .you img')]"
                      ".every(i => i.complete && i.naturalWidth > 0)",
                      timeout=15)
        reopened = page.eval("""(() => {
          const yous = [...document.querySelectorAll('#log .you')];
          return { texts: yous.map(n => n.querySelector('.text')?.textContent),
                   secondImgs: yous[1].querySelectorAll('img').length,
                   liveTurns: document.querySelectorAll('#log .turn.live').length };
        })()""")
        assert reopened == {"texts": ["first image prompt", "second text prompt"], "secondImgs": 0, "liveTurns": 0}
        assert len(srv.requests) == 2
    finally:
        cs._stop(httpd, srv)
