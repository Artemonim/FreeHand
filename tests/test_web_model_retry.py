"""Real-browser retry continuation and returned-draft restoration."""
from __future__ import annotations

import base64
import json
import threading

from browser_ui import click
from fakes import FakeResponses, call, say
from freehand import cli, session
import test_web_e2e_more as more
from waiting import wait_until

page = more.page
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5E"
                       "rkJggg==")
PNG_B64 = base64.b64encode(PNG).decode()
OVERLOAD_STREAM = {"type": "error", "error": {"type": "service_unavailable_error",
                                              "code": "server_is_overloaded", "message": "Server is overloaded"}}


def test_try_again_button_continues_failed_request_without_rewind_or_replay(tmp_path, isolated_home, page):
    cwd = tmp_path
    started, release = threading.Event(), threading.Event()

    def first(body):
        started.set()
        assert release.wait(10)
        return [call("bash", 1, command="printf 'tool\\n' >> ran.txt")]

    srv = FakeResponses([
        first,
        ("sse", [OVERLOAD_STREAM]),
        [say("Recovered after overload.")],
    ])
    session.save_setting("overload_max_retries", 0)
    session.save_setting("stream_max_retries", 0)
    session.save_setting("request_max_retries", 0)
    httpd, hub = more.serve(tmp_path, srv.url, page)
    try:
        more.send(page, "check this")
        assert started.wait(10)
        more.send(page, "queued browser follow-up")
        page.wait_for("view.waiting.length === 1 || Boolean(document.querySelector('.note.queued'))")
        release.set()
        page.wait_for("Boolean(document.querySelector('.receipt.err .again')) && !view.state.busy", timeout=20)
        assert (cwd / "ran.txt").read_text() == "tool\n"
        sid = page.eval("view.session")
        controller = hub.controller(sid)
        history = controller.conversation()["history"]
        assert sorted(e["text"] for e in history if e["type"] == "user") == [
            "check this", "queued browser follow-up"]
        before_users = page.eval("document.querySelectorAll('.you').length")
        before_cost = controller.agent.meta["cost_usd"]
        failed_input = srv.requests[1]["input"]
        assert before_cost > 0

        click(page, ".receipt.err .again")
        page.wait_for("document.body.innerText.includes('Recovered after overload.') && !view.state.busy",
                      timeout=20)
        assert len(srv.requests) == 3
        assert srv.requests[2]["input"] == failed_input
        assert (cwd / "ran.txt").read_text() == "tool\n"
        assert page.eval("document.querySelectorAll('.you').length") == before_users
        assert page.eval("document.querySelectorAll('.you').length") == 2
        history = controller.conversation()["history"]
        assert sorted(e["text"] for e in history if e["type"] == "user") == [
            "check this", "queued browser follow-up"]
        assert sum(e["type"] == "tool" for e in history) == 1
        assert controller.agent.meta["cost_usd"] > before_cost
        assert not page.eval("Boolean(document.querySelector('.again'))")
        assert not page.exceptions, page.exceptions
    finally:
        more.stop(httpd, srv)


def test_gap_and_second_snapshot_restore_returned_draft_once_not_history(tmp_path, isolated_home, page):
    srv = FakeResponses([])
    folder = session.create(tmp_path, interactive=True, web=True)
    sid = folder.name
    (folder / "log").mkdir(exist_ok=True)
    lines = [{"ts": 1.0, "turn": 1, "kind": "user", "text": "earlier question", "images": 0},
             {"ts": 2.0, "turn": 1, "kind": "assistant", "text": "Earlier reply."}]
    (folder / "log" / "journal.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines),
                                                       encoding="utf-8")
    httpd, hub = more.serve(tmp_path, srv.url, page)
    try:
        controller = hub.controller(sid)
        page.eval(
            "window.__retryFetch = window.fetch.bind(window);"
            "window.__snapshotCount = 0; window.__holdSnapshot = true;"
            f"const snapshotPath = '/api/sessions/{sid}';"
            "window.fetch = async (input, init) => {"
            "  const url = typeof input === 'string' ? input : input.url;"
            "  const method = (init && init.method) || (typeof input === 'object' && input.method) || 'GET';"
            "  const hold = window.__holdSnapshot && method === 'GET'"
            "    && new URL(url, location.href).pathname === snapshotPath;"
            "  if (hold) window.__holdSnapshot = false;"
            "  const response = await window.__retryFetch(input, init);"
            "  if (method === 'GET' && new URL(url, location.href).pathname === snapshotPath) {"
            "    window.__snapshotCount += 1;"
            "    if (hold) await new Promise((resolve) => { window.__releaseSnapshot = resolve; });"
            "  }"
            "  return response;"
            "};"
        )
        page.eval(f"void openSession({json.dumps(sid)})")
        page.wait_for("typeof window.__releaseSnapshot === 'function'")
        controller.emit({"type": "returned", "texts": ["restore this"],
                         "images": [{"name": "shot.png", "data": PNG_B64,
                                     "url": "data:image/png;base64," + PNG_B64}]})
        controller.emit({"type": "turn_end", "status": "interrupted", "summary": ""})
        page.eval("window.__releaseSnapshot()")
        page.wait_for(f"view.session === {json.dumps(sid)} && Boolean(view.state) "
                      "&& input.value.includes('restore this') && view.images.length === 1", timeout=20)
        page.wait_for("window.__snapshotCount === 2")
        assert page.eval("input.value") == "restore this"
        assert page.eval("view.images.map(i => i.name)") == ["shot.png"]
        page.wait_for("document.querySelectorAll('#thumbs img').length === 1"
                      " && document.querySelector('#thumbs img').naturalWidth === 1")
        assert "Earlier reply." in page.eval("document.body.innerText")
        assert page.eval("document.querySelectorAll('.you').length") == 1
        page.wait_for(f"(JSON.parse(localStorage.getItem('freehand.drafts') || '{{}}'))"
                      f"[{json.dumps(sid)}] === 'restore this'")
        assert page.eval("input.value") == "restore this"
        assert not page.exceptions, page.exceptions
    finally:
        more.stop(httpd, srv)


def test_browser_undo_opens_for_a_logical_plan_when_net_changes_are_empty(tmp_path, isolated_home, page):
    cwd = tmp_path / "work"
    cwd.mkdir()
    srv = FakeResponses([
        [call("bash", 1, command="echo A > a.txt")],
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}}),
        [call("bash", 2, command="rm a.txt c.txt")],
        [say("first done")],
    ])
    httpd, hub = more.serve(cwd, srv.url, page)
    try:
        more.send(page, "first")
        page.wait_for("Boolean(document.querySelector('.receipt.err .again')) && !view.state.busy", timeout=20)
        (cwd / "c.txt").write_text("C\n")
        click(page, ".receipt.err .again")
        page.wait_for("document.body.innerText.includes('first done') && !view.state.busy", timeout=20)
        assert not (cwd / "a.txt").exists() and not (cwd / "c.txt").exists()
        page.wait_for("Array.isArray(view.changes?.files) && view.changes.files.length === 0", timeout=20)
        click(page, "#more")
        page.wait_for("Boolean([...document.querySelectorAll('.pop button')]"
                      ".find(b => b.textContent.includes('More actions')))")
        page.eval("[...document.querySelectorAll('.pop button')]"
                  ".find(b => b.textContent.includes('More actions')).click()")
        page.wait_for("Boolean([...document.querySelectorAll('.pop button')]"
                      ".find(b => b.textContent.includes('Undo those changes')))")
        page.eval("[...document.querySelectorAll('.pop button')]"
                  ".find(b => b.textContent.includes('Undo those changes')).click()")
        page.wait_for("document.getElementById('dialog').open")
        assert "c.txt" in page.eval("document.getElementById('dialog').innerText")
        page.eval("[...document.querySelectorAll('#dialog button')]"
                  ".find(b => b.textContent.startsWith('Yes')).click()")
        wait_until(lambda: (cwd / "c.txt").exists() and (cwd / "c.txt").read_text() == "C\n",
                   timeout=20, what="the planned undo restore")
        assert not (cwd / "a.txt").exists()
        assert not page.exceptions, page.exceptions
    finally:
        more.stop(httpd, srv)


def test_headless_resume_failure_after_web_turn_can_retry_repeatedly(tmp_path, isolated_home, page,
                                                                     monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    srv = FakeResponses([
        [say("web ready")],
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "headless failure"}}),
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "retry failure"}}),
        [say("replayed by web")],
    ])
    httpd, hub = more.serve(work, srv.url, page)
    try:
        more.send(page, "web question")
        page.wait_for("view.state?.model_calls === 1 && !view.state.busy "
                      "&& document.body.innerText.includes('web ready')", timeout=20)
        sid = page.eval("view.session")
        folder = session.sessions_dir() / sid
        messages = json.loads((folder / "messages.json").read_text(encoding="utf-8"))
        assert messages and messages[-1].get("commit")
        monkeypatch.chdir(work)
        assert cli.main(["--resume", sid, "-p", "headless question"]) == 1
        controller = hub.controller(sid)
        wait_until(lambda: bool(controller.state().get("retry_id")), timeout=10,
                   what="the headless retry receipt")
        page.eval(f"void openSession({sid!r})")
        page.wait_for(f"view.session === {json.dumps(sid)} && !view.loadingSession && Boolean(view.stream) "
                      "&& Boolean(document.querySelector('.receipt.err .again')) && !view.state.busy",
                      timeout=20)
        assert "headless question" in page.eval("document.body.innerText")
        first_id = page.eval("view.state.retry_id")
        assert first_id
        click(page, ".receipt.err .again")
        wait_until(lambda: len(srv.requests) >= 3, timeout=3, what="the first web retry request")
        page.wait_for(f"view.state?.retry_id && view.state.retry_id !== {json.dumps(first_id)} "
                      "&& !view.state.busy "
                      "&& Boolean(document.querySelector('.receipt.err .again'))", timeout=20)
        click(page, ".receipt.err .again")
        page.wait_for("document.body.innerText.includes('replayed by web') && !view.state.busy", timeout=20)
        assert len(srv.requests) == 4
        assert page.eval("document.querySelectorAll('.you').length") == 2
        assert page.eval("view.state.retry_id") is None
        assert not page.exceptions, page.exceptions
    finally:
        more.stop(httpd, srv)


def test_delete_restore_returned_draft_is_not_deduped_by_old_subscription_seq(
        tmp_path, isolated_home, page):
    srv = FakeResponses([])
    folder = session.create(tmp_path, interactive=True, web=True)
    sid = folder.name
    httpd, hub = more.serve(tmp_path, srv.url, page)
    try:
        page.eval(f"void openSession({json.dumps(sid)})")
        page.wait_for(f"view.session === {json.dumps(sid)} && Boolean(view.state)", timeout=20)
        old = hub.controller(sid)
        old.emit({"type": "returned", "texts": ["first returned"], "images": []})
        page.wait_for("input.value.includes('first returned')", timeout=10)
        first_seq = old.seq
        page.eval("setInput(''); keepDraft(); grow()")
        page.eval(f"void deleteSession({json.dumps(sid)}, 'Restore target')")
        page.wait_for("document.getElementById('dialog').open")
        click(page, "#dialog .btn.danger")
        page.wait_for("view.session === null && Boolean(document.querySelector('.toast button'))", timeout=10)
        click(page, ".toast button")
        page.wait_for(f"view.session === {json.dumps(sid)} && Boolean(view.state)", timeout=20)
        new = hub.controller(sid)
        assert new is not old
        new.emit({"type": "returned", "texts": ["new after restore"], "images": []})
        assert new.seq == first_seq
        wait_until(lambda: page.eval("input.value") == "new after restore", timeout=2,
                   what="a returned draft after delete and restore")
        assert not page.exceptions, page.exceptions
    finally:
        more.stop(httpd, srv)


def test_revert_file_removes_stale_try_again_button(tmp_path, isolated_home, page):
    cwd = tmp_path / "work"
    cwd.mkdir()
    srv = FakeResponses([
        [call("bash", 1, command="echo A > affected.txt")],
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}}),
    ])
    httpd, hub = more.serve(cwd, srv.url, page)
    try:
        more.send(page, "change a file")
        page.wait_for("Boolean(document.querySelector('.receipt.err .again')) && !view.state.busy", timeout=20)
        assert (cwd / "affected.txt").read_text() == "A\n"
        page.wait_for("Array.isArray(view.changes?.files) && "
                      "view.changes.files.some(f => f.path === 'affected.txt')", timeout=20)
        sid = page.eval("view.session")
        assert page.eval("view.state?.retry_id")
        page.eval("document.querySelector('.workspace-menu').click()")
        page.wait_for("Boolean(document.querySelector('.overview-changes'))")
        click(page, ".overview-changes")
        page.wait_for("Boolean(document.querySelector('.d-file[data-path=\"affected.txt\"] .d-tools .danger'))",
                      timeout=20)
        click(page, '.d-file[data-path="affected.txt"] .d-tools .danger')
        page.wait_for("document.getElementById('dialog').open")
        click(page, "#dialog .row button:last-child")
        page.wait_for("!view.state.retry_id && !view.state.busy && "
                      "!document.querySelector('.receipt.err .again')", timeout=20)
        assert not (cwd / "affected.txt").exists()
        assert page.eval(f"api('/api/sessions/{sid}')")["state"]["retry_id"] is None
        assert not page.exceptions, page.exceptions
    finally:
        more.stop(httpd, srv)
