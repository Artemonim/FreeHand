"""Real-browser retry continuation and returned-draft restoration."""
from __future__ import annotations

import base64
import json
import threading

from browser_ui import click
from fakes import FakeResponses, call, say
from freehand import session
import test_web_e2e_more as more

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
