"""Switching chats in a real browser: loading feedback, cancellation, recovery, replay and assets."""
from __future__ import annotations

import base64
import json
import threading
from pathlib import Path

import pytest

from browser_ui import click
from fakes import FakeResponses, say
from freehand import control, server, session
from waiting import wait_until
import test_web_e2e as e2e

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)

INIT = r"""
(() => {
  const realFetch = window.fetch.bind(window);
  const gates = window.__gates = [];
  const requests = window.__requests = [];
  window.__gateFetch = (prefix, mode = 'hold') => {
    const gate = { prefix, mode, used: false, waiting: false, aborted: false,
                   release: null, jsonRead: false };
    gates.push(gate);
    return true;
  };
  window.fetch = (url, options = {}) => {
    const raw = typeof url === 'string' ? url : String((url && url.url) || url);
    const path = raw.split('?')[0];
    requests.push({ path, url: raw, method: (options && options.method) || 'GET',
                    body: options && options.body ? String(options.body) : '' });
    const gate = gates.find((item) => !item.used && item.prefix === path);
    if (!gate) return realFetch(url, options);
    gate.used = true;
    if (gate.mode === 'fail500') {
      return Promise.resolve(new Response(JSON.stringify({ error: 'Planned server failure.' }),
        { status: 500, headers: { 'Content-Type': 'application/json' } }));
    }
    gate.waiting = true;
    return new Promise((resolve, reject) => {
      const signal = options.signal;
      if (gate.mode === 'late') {
        if (signal && signal.aborted) gate.aborted = true;
        if (signal) signal.addEventListener('abort', () => { gate.aborted = true; }, { once: true });
      } else {
        const abort = () => {
          gate.aborted = true;
          gate.waiting = false;
          reject(Object.assign(new Error('Aborted'), { name: 'AbortError' }));
        };
        if (signal && signal.aborted) { abort(); return; }
        if (signal) signal.addEventListener('abort', abort, { once: true });
      }
      gate.release = () => {
        gate.waiting = false;
        gate.release = null;
        if (gate.aborted && gate.mode !== 'late') return;
        const next = gate.mode === 'late' && options.signal
          ? { ...options, signal: undefined } : options;
        const tracking = (response) => new Proxy(response, {
          get(target, prop) {
            if (prop === 'json') {
              return async () => {
                const data = await target.json();
                gate.jsonRead = true;
                return data;
              };
            }
            const value = target[prop];
            return typeof value === 'function' ? value.bind(target) : value;
          },
        });
        resolve(realFetch(url, next).then(tracking));
      };
    });
  };
  const timerGate = window.__timerGate = { hold: false, queue: [] };
  const realSetTimeout = window.setTimeout.bind(window);
  const realClearTimeout = window.clearTimeout.bind(window);
  const ticketTimers = window.__ticketTimers = new Map();
  let ticketTimerId = 1000000;
  window.setTimeout = (fn, ms, ...args) => {
    if (timerGate.hold && (ms === 0 || ms === undefined)) {
      timerGate.queue.push(() => fn(...args));
      return -1;
    }
    if (typeof ms === 'number' && ms >= 5000) {
      const id = ticketTimerId++;
      ticketTimers.set(id, () => fn(...args));
      return id;
    }
    return realSetTimeout(fn, ms, ...args);
  };
  window.clearTimeout = (id) => {
    if (ticketTimers.delete(id)) return;
    realClearTimeout(id);
  };
  window.__fireTicketTimers = () => {
    const pending = [...ticketTimers.values()];
    ticketTimers.clear();
    for (const fn of pending) fn();
  };
  window.__flushTimers = () => {
    const queued = timerGate.queue;
    timerGate.queue = [];
    for (const fn of queued) fn();
  };
  const realPerfNow = performance.now.bind(performance);
  window.__fakeReplayClock = 0;
  performance.now = () => {
    if (window.__fakeReplayClock) {
      window.__fakeReplayClock = window.__fakeReplayClock + 20;
      return realPerfNow() + window.__fakeReplayClock;
    }
    return realPerfNow();
  };
})();
"""

FAKE_EVENT_SOURCE = r"""
(() => {
  const streams = window.__streams = [];
  class FakeEventSource {
    constructor(url) {
      this.url = url;
      this.readyState = 1;
      this.closed = false;
      this.onmessage = null;
      this.onerror = null;
      streams.push(this);
    }
    close() { this.readyState = 2; this.closed = true; }
    emit(event) { if (this.onmessage) this.onmessage({ data: JSON.stringify(event) }); }
  }
  FakeEventSource.CONNECTING = 0;
  FakeEventSource.OPEN = 1;
  FakeEventSource.CLOSED = 2;
  window.EventSource = FakeEventSource;
  window.__emit = (index, event) => streams[index].emit(event);
})();
"""


@pytest.fixture()
def page(chrome_binary):
    p = e2e.CDPPage(chrome_binary)
    try:
        yield p
        assert not p.exceptions, p.exceptions
    finally:
        p.close()


def _server(tmp_path):
    httpd, hub = server.make_server(tmp_path, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, hub


def _stop(httpd, *fakes):
    httpd.shutdown()
    httpd.server_close()
    for fake in fakes:
        fake.close()


def _open(page, httpd, hub, *, hash="", init=None, welcome=True):
    page.call("Emulation.setEmulatedMedia",
              {"features": [{"name": "prefers-reduced-motion", "value": "reduce"}]})
    page.call("Page.addScriptToEvaluateOnNewDocument", {"source": INIT})
    if init:
        page.call("Page.addScriptToEvaluateOnNewDocument", {"source": init})
    url = server.address(httpd, hub) + (f"#{hash}" if hash else "")
    page.navigate(url)
    if welcome and not hash:
        page.wait_for("typeof view !== 'undefined' && Boolean(view.overview)"
                      " && Boolean(document.querySelector('#log .welcome'))")
    else:
        page.wait_for("typeof view !== 'undefined' && Boolean(view.overview)")


def _ready(page, sid):
    page.wait_for(f"view.session === {json.dumps(sid)} && view.loadingSession === null "
                  "&& view.failedSession === null && !view.replaying && Boolean(view.stream) "
                  "&& view.stream.readyState === EventSource.OPEN && sessionReady === null")


def _seed(root, *, title="", journal=(), images=None):
    folder = session.create(root, interactive=True, web=True)
    log = folder / "log" / "journal.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    if journal:
        with log.open("a", encoding="utf-8") as stream:
            for row in journal:
                stream.write(json.dumps(row) + "\n")
    if images:
        (folder / "images").mkdir(exist_ok=True)
        for name, data in images.items():
            (folder / "images" / name).write_bytes(data)
    if title:
        session.set_title(folder, title)
    meta = folder / ".state" / "meta.json"
    meta.parent.mkdir(exist_ok=True)
    meta.write_text(json.dumps({"turn": 1, "status": "idle"}), encoding="utf-8")
    return folder


def _turns(count, prefix="Question", *, markdown=False, ts=1_700_000_000.0, images=None):
    lines = []
    for i in range(count):
        at = ts + i * 10
        user = {"ts": at, "turn": i + 1, "kind": "user", "text": f"{prefix} {i + 1}",
                "images": 2 if images and i == 0 else 0}
        lines.append(user)
        if markdown:
            reply = (f"## {prefix} {i + 1}\n\n"
                     + "\n".join(f"- item {k} with **bold** and [link](https://example.test/{i}/{k})"
                                 for k in range(4))
                     + "\n\n```python\n"
                     + "\n".join(f"def fn_{k}(): return {k}" for k in range(6))
                     + "\n```\n")
        else:
            reply = f"{prefix} reply {i + 1}"
        lines.append({"ts": at + 1, "turn": i + 1, "kind": "assistant", "text": reply})
        lines.append({"ts": at + 2, "turn": i + 1, "kind": "turn_end", "status": "done"})
    return lines


def _click_row(page, sid):
    page.wait_for(f"Boolean(document.querySelector('#sessions .row[data-session={json.dumps(sid)}]'))")
    click(page, f'#sessions .row[data-session="{sid}"]')


def _pause_replay(page):
    page.eval("__fakeReplayClock = 1; __timerGate.hold = true")


def _resume_replay(page):
    page.eval("__fakeReplayClock = 0; __timerGate.hold = false; __flushTimers()")


def _open_folder(page, folder):
    path = str(folder.resolve())
    page.eval(f"openFolder({json.dumps(path)})")
    page.wait_for(f"view.cwd === {json.dumps(path)} && view.session === null"
                  " && !view.loadingSession && !view.sending && !view.opening")
    return path


def test_chat_switch_shows_loading_immediately_and_clears_it_when_loaded(tmp_path, page):
    a = _seed(tmp_path, title="Alpha chat", journal=_turns(1, "Alpha"))
    b = _seed(tmp_path, title="Beta chat", journal=_turns(1, "Beta"))
    httpd, hub = _server(tmp_path)
    try:
        _open(page, httpd, hub, hash=a.name)
        _ready(page, a.name)
        page.eval(f"__gateFetch('/api/sessions/{b.name}', 'hold')")
        _click_row(page, b.name)
        page.wait_for(f"__gates[0].waiting && view.loadingSession === {json.dumps(b.name)}")
        snap = page.eval("""(() => {
          const b = document.querySelector('#sessions .row[data-session="BID"]');
          const a = document.querySelector('#sessions .row[data-session="AID"]');
          const overlay = document.getElementById('session-loading');
          const log = document.getElementById('log');
          return {
            bLoading: b.classList.contains('loading'), bCurrent: b.classList.contains('current'),
            bBusy: b.getAttribute('aria-busy'), bCurrentAttr: b.getAttribute('aria-current'),
            aCurrent: a.classList.contains('current'), aCurrentAttr: a.getAttribute('aria-current'),
            overlayHidden: overlay.hidden, overlayVisible: overlay.checkVisibility(),
            overlayTitle: overlay.querySelector('.name')?.textContent,
            mainLoading: document.querySelector('main').classList.contains('loading-session'),
            logDisplay: getComputedStyle(log).display, logVisible: log.checkVisibility(),
            logInert: log.inert, logBusy: log.getAttribute('aria-busy'),
            inputDisabled: document.getElementById('input').disabled,
            attachDisabled: document.getElementById('attach').disabled,
            sendDisabled: document.getElementById('send').disabled,
          };
        })()""".replace("BID", b.name).replace("AID", a.name))
        assert snap["bLoading"] is True and snap["bCurrent"] is False
        assert snap["bBusy"] == "true" and snap["bCurrentAttr"] is None
        assert snap["aCurrent"] is False and snap["aCurrentAttr"] is None
        assert snap["overlayHidden"] is False and snap["overlayVisible"] is True
        assert snap["overlayTitle"] == "Beta chat"
        assert snap["mainLoading"] is True
        assert snap["logDisplay"] == "none" and snap["logVisible"] is False
        assert snap["logInert"] is True and snap["logBusy"] == "true"
        assert snap["inputDisabled"] is True and snap["attachDisabled"] is True
        assert snap["sendDisabled"] is True
        page.eval("__gates[0].release()")
        _ready(page, b.name)
        page.wait_for("document.querySelector('#log').textContent.includes('Beta 1')")
        after = page.eval("""(() => {
          const b = document.querySelector('#sessions .row[data-session="BID"]');
          const a = document.querySelector('#sessions .row[data-session="AID"]');
          const overlay = document.getElementById('session-loading');
          const log = document.getElementById('log');
          return {
            bLoading: b.classList.contains('loading'), bCurrent: b.classList.contains('current'),
            bBusy: b.getAttribute('aria-busy'), bCurrentAttr: b.getAttribute('aria-current'),
            aCurrent: a.classList.contains('current'),
            overlayHidden: overlay.hidden,
            mainLoading: document.querySelector('main').classList.contains('loading-session'),
            logDisplay: getComputedStyle(log).display, logInert: log.inert,
            logBusy: log.getAttribute('aria-busy'),
            inputDisabled: document.getElementById('input').disabled,
            attachDisabled: document.getElementById('attach').disabled,
            sendDisabled: document.getElementById('send').disabled,
            hash: location.hash,
          };
        })()""".replace("BID", b.name).replace("AID", a.name))
        assert after["bLoading"] is False and after["bCurrent"] is True
        assert after["bBusy"] is None and after["bCurrentAttr"] == "page"
        assert after["aCurrent"] is False
        assert after["overlayHidden"] is True and after["mainLoading"] is False
        assert after["logDisplay"] != "none" and after["logInert"] is False
        assert after["logBusy"] is None
        assert after["inputDisabled"] is False and after["attachDisabled"] is False
        assert after["sendDisabled"] is False
        assert after["hash"] == f"#{b.name}"
    finally:
        _stop(httpd)


def test_superseded_fetch_and_chunked_replay_cancel_cleanly(tmp_path, page):
    a = _seed(tmp_path, title="Alpha", journal=_turns(1, "Alpha"))
    b = _seed(tmp_path, title="Big Beta", journal=_turns(12, "Beta", markdown=True))
    c = _seed(tmp_path, title="Gamma", journal=_turns(1, "Gamma"))
    httpd, hub = _server(tmp_path)
    try:
        _open(page, httpd, hub, hash=a.name)
        _ready(page, a.name)
        page.eval(f"__gateFetch('/api/sessions/{b.name}', 'late')")
        _click_row(page, b.name)
        page.wait_for(f"__gates[0].waiting && view.loadingSession === {json.dumps(b.name)}")
        _click_row(page, c.name)
        _ready(page, c.name)
        assert page.eval("__gates[0].aborted") is True
        page.eval("__gates[0].release()")
        page.wait_for("__gates[0].jsonRead === true")
        page.eval("new Promise(resolve => queueMicrotask(() => queueMicrotask(resolve)))")
        late = page.eval("""(() => ({
          session: view.session, hash: location.hash, loading: view.loadingSession,
          failed: view.failedSession, replaying: view.replaying,
          stream: view.stream ? view.stream.url : '', text: document.getElementById('log').textContent,
          users: document.querySelectorAll('#log .you').length,
        }))()""")
        assert late["session"] == c.name and late["hash"] == f"#{c.name}"
        assert late["loading"] is None and late["failed"] is None and late["replaying"] is False
        assert f"/api/sessions/{c.name}/events" in late["stream"]
        assert "Gamma 1" in late["text"] and "Beta" not in late["text"]
        assert late["users"] == 1

        _pause_replay(page)
        _click_row(page, b.name)
        page.wait_for(f"view.loadingSession === {json.dumps(b.name)} && view.replaying === true "
                      "&& __timerGate.queue.length > 0"
                      " && document.getElementById('log').dataset.replaying === '1'")
        mid = page.eval("""(() => {
          const log = document.getElementById('log');
          return { session: view.session, partial: view.partialLog, inert: log.inert,
                   pointer: getComputedStyle(log).pointerEvents,
                   children: log.children.length, text: log.textContent };
        })()""")
        assert mid["session"] is None and mid["partial"] is True
        assert mid["inert"] is True and mid["pointer"] == "none"
        _click_row(page, c.name)
        _ready(page, c.name)
        _resume_replay(page)
        page.eval("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        done = page.eval("""(() => {
          const log = document.getElementById('log');
          return { session: view.session, hash: location.hash, loading: view.loadingSession,
                   replaying: view.replaying, partial: view.partialLog, inert: log.inert,
                   flag: log.dataset.replaying || null,
                   pointer: getComputedStyle(log).pointerEvents, text: log.textContent,
                   users: document.querySelectorAll('#log .you').length };
        })()""")
        assert done["session"] == c.name and done["hash"] == f"#{c.name}"
        assert done["loading"] is None and done["replaying"] is False and done["partial"] is False
        assert done["inert"] is False and done["flag"] is None and done["pointer"] != "none"
        assert "Gamma 1" in done["text"] and "Beta" not in done["text"]
        assert done["users"] == 1
    finally:
        _stop(httpd)


def test_failed_load_retry_draft_recovery_and_hash_404(tmp_path, page):
    a = _seed(tmp_path, title="Alpha", journal=_turns(1, "Alpha"))
    b = _seed(tmp_path, title="Beta", journal=_turns(1, "Beta"))
    httpd, hub = _server(tmp_path)
    try:
        _open(page, httpd, hub, hash=a.name)
        _ready(page, a.name)
        page.eval("document.getElementById('input').focus()")
        e2e._type(page, "draft in A")
        page.wait_for("$('input').value === 'draft in A'")
        page.eval(f"__gateFetch('/api/sessions/{b.name}', 'fail500')")
        _click_row(page, b.name)
        page.wait_for(f"view.failedSession === {json.dumps(b.name)} && view.loadingSession === null")
        page.wait_for("!document.getElementById('session-loading').hidden")
        failed = page.eval("""(() => {
          const b = document.querySelector('#sessions .row[data-session="BID"]');
          const log = document.getElementById('log');
          const overlay = document.getElementById('session-loading');
          const retry = overlay.querySelector('button');
          return { session: view.session, loading: view.loadingSession, failed: view.failedSession,
                   stream: view.stream, bLoading: b.classList.contains('loading'),
                   bBusy: b.getAttribute('aria-busy'), bCurrent: b.classList.contains('current'),
                   overlayHidden: overlay.hidden, mainLoading:
                     document.querySelector('main').classList.contains('loading-session'),
                   logInert: log.inert, logDisplay: getComputedStyle(log).display,
                   retry: Boolean(retry), retryType: retry ? retry.type : null,
                   requests: __requests.filter(r => r.path === '/api/sessions/' + 'BID').length };
        })()""".replace("BID", b.name))
        assert failed["session"] is None and failed["loading"] is None
        assert failed["failed"] == b.name and failed["stream"] is None
        assert failed["bLoading"] is False and failed["bBusy"] is None
        assert failed["bCurrent"] is False
        assert failed["overlayHidden"] is False and failed["mainLoading"] is True
        assert failed["logInert"] is True and failed["logDisplay"] == "none"
        assert failed["retry"] is True and failed["retryType"] == "button"
        assert failed["requests"] == 1
        click(page, "#session-loading button")
        _ready(page, b.name)
        page.wait_for("document.querySelector('#log').textContent.includes('Beta 1')")
        recovered = page.eval("""(() => ({
          session: view.session, hash: location.hash, loading: view.loadingSession,
          failed: view.failedSession, overlayHidden: document.getElementById('session-loading').hidden,
          mainLoading: document.querySelector('main').classList.contains('loading-session'),
          logInert: document.getElementById('log').inert,
        }))()""")
        assert recovered == {"session": b.name, "hash": f"#{b.name}", "loading": None,
                             "failed": None, "overlayHidden": True, "mainLoading": False,
                             "logInert": False}
        _click_row(page, a.name)
        _ready(page, a.name)
        assert page.eval("document.getElementById('input').value") == "draft in A"

        page.eval("location.hash = '#missing-session-id'")
        page.wait_for("view.session === null && view.loadingSession === null"
                      " && location.hash === ''"
                      " && Boolean(document.querySelector('#log .welcome'))")
        cleared = page.eval("""(() => ({
          overlayHidden: document.getElementById('session-loading').hidden,
          mainLoading: document.querySelector('main').classList.contains('loading-session'),
          logInert: document.getElementById('log').inert,
          users: document.querySelectorAll('#log .you').length,
          noticeHidden: document.getElementById('notice').hidden,
        }))()""")
        assert cleared["overlayHidden"] is True and cleared["mainLoading"] is False
        assert cleared["logInert"] is False and cleared["users"] == 0
        assert cleared["noticeHidden"] is False
    finally:
        _stop(httpd)


def test_send_started_during_pending_creation_keeps_draft_in_its_folder(tmp_path, page):
    folder_a = tmp_path / "proj-a"
    folder_b = tmp_path / "proj-b"
    folder_a.mkdir()
    folder_b.mkdir()
    b = _seed(folder_b, title="Other chat", journal=_turns(1, "Other"))
    srv = FakeResponses([])
    httpd, hub = _server(tmp_path)
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        session.set_trust(folder_a, True)
        session.set_trust(folder_b, True)
        _open(page, httpd, hub)
        _open_folder(page, folder_a)
        _type = e2e._type
        _type(page, "send from A")
        page.wait_for("$('input').value === 'send from A'")
        key_a = page.eval("draftKey()")
        page.eval("__gateFetch('/api/sessions', 'hold')")
        page.eval("document.getElementById('composer').requestSubmit()")
        page.wait_for("__gates[0].waiting && view.sending === true")
        page.eval(f"location.hash = '#' + {json.dumps(b.name)}")
        _ready(page, b.name)
        page.eval("__gates[0].release()")
        page.wait_for(f"view.sending === false && view.session === {json.dumps(b.name)}")
        page.eval("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        messages = page.eval("__requests.filter(r => r.method === 'POST' && r.path.endsWith('/message'))")
        assert messages == []
        assert page.eval("location.hash") == f"#{b.name}"
        assert page.eval(f"drafts[{json.dumps(key_a)}]") == "send from A"
        _open_folder(page, folder_a)
        page.wait_for("$('input').value === 'send from A'")
    finally:
        _stop(httpd, srv)


def test_failed_new_session_creation_returns_the_message_to_the_draft(tmp_path, page):
    srv = FakeResponses([])
    httpd, hub = _server(tmp_path)
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        _open(page, httpd, hub)
        e2e._type(page, "keep this draft")
        page.wait_for("$('input').value === 'keep this draft'")
        key = page.eval("draftKey()")
        page.eval("__gateFetch('/api/sessions', 'fail500')")
        page.eval("document.getElementById('composer').requestSubmit()")
        page.wait_for("view.sending === false && Boolean(document.querySelector('#notice:not([hidden])'))")
        state = page.eval("""(() => ({
          session: view.session, value: document.getElementById('input').value,
          noticeHidden: document.getElementById('notice').hidden,
          messages: __requests.filter(r => r.method === 'POST' && r.path.endsWith('/message')),
        }))()""")
        assert state["session"] is None
        assert state["value"] == "keep this draft"
        assert state["noticeHidden"] is False
        assert state["messages"] == []
        assert page.eval(f"drafts[{json.dumps(key)}]") == "keep this draft"
    finally:
        _stop(httpd, srv)


def test_project_switch_send_preserves_target_folder_draft_on_the_new_session(tmp_path, page):
    folder_a = tmp_path / "alpha"
    folder_b = tmp_path / "beta"
    folder_a.mkdir()
    folder_b.mkdir()
    srv = FakeResponses([[say("received in beta")]])
    httpd, hub = _server(tmp_path)
    try:
        session.save_setting("api_base", srv.url)
        for folder in (tmp_path, folder_a, folder_b):
            session.set_trust(folder, True)
        _open(page, httpd, hub)
        cwd_b = _open_folder(page, folder_b)
        _type = e2e._type
        _type(page, "saved draft B")
        page.wait_for("$('input').value === 'saved draft B'")
        _open_folder(page, folder_a)
        _type(page, "send to beta")
        page.wait_for("$('input').value === 'send to beta'")
        key_b = f"new:{cwd_b}"
        assert page.eval(f"drafts[{json.dumps(key_b)}]") == "saved draft B"
        page.eval("__gateFetch('/api/state', 'hold')")
        page.eval(f"void openFolder({json.dumps(cwd_b)})")
        page.wait_for("__gates[0].waiting && Boolean(view.opening)")
        assert page.eval("$('input').value") == "send to beta"
        page.eval("document.getElementById('composer').requestSubmit()")
        page.wait_for("view.sending === true")
        page.eval("__gates[0].release()")
        page.wait_for("Boolean(view.session) && !view.sending && !view.loadingSession", timeout=15)
        page.wait_for("document.getElementById('log').textContent.includes('received in beta')", timeout=15)
        sid = page.eval("view.session")
        info = session.info(session.sessions_dir() / sid)
        assert Path(info.get("project") or info.get("cwd")) == folder_b.resolve()
        assert page.eval("document.getElementById('input').value") == "saved draft B"
        assert page.eval(f"drafts[{json.dumps(sid)}]") == "saved draft B"
        assert page.eval(f"drafts[{json.dumps(key_b)}]") is None
        messages = page.eval("__requests.filter(r => r.method === 'POST'"
                             " && r.path.endsWith('/message')).map(r => JSON.parse(r.body).text)")
        assert messages == ["send to beta"]
        assert "send to beta" in json.dumps(srv.requests[0]["input"])
    finally:
        _stop(httpd, srv)


def test_actions_and_composer_are_guarded_while_a_replay_is_active(tmp_path, page):
    srv = FakeResponses([[say("after replay reply")]])
    session.save_setting("api_base", srv.url)
    session.set_trust(tmp_path, True)
    a = _seed(tmp_path, title="Alpha", journal=_turns(1, "Alpha"))
    b = _seed(tmp_path, title="Big Beta", journal=_turns(12, "Beta", markdown=True))
    httpd, hub = _server(tmp_path)
    try:
        _open(page, httpd, hub, hash=a.name)
        _ready(page, a.name)
        _pause_replay(page)
        _click_row(page, b.name)
        page.wait_for(f"view.loadingSession === {json.dumps(b.name)} && view.replaying === true "
                      "&& __timerGate.queue.length > 0"
                      " && document.getElementById('log').dataset.replaying === '1'")
        page.eval("document.getElementById('input').value = 'blocked during replay'")
        before = page.eval("""(() => {
          const log = document.getElementById('log');
          return { children: log.children.length, text: log.textContent,
                   html: log.innerHTML, draft: document.getElementById('input').value,
                   disabled: document.getElementById('input').disabled,
                   requests: __requests.length, inert: log.inert,
                   messages: __requests.filter((r) => r.method === 'POST'
                     && r.path.endsWith('/message')).length,
                   pointer: getComputedStyle(log).pointerEvents };
        })()""")
        assert before["inert"] is True and before["pointer"] == "none"
        assert before["draft"] == "blocked during replay" and before["messages"] == 0
        page.eval("""(async () => {
          undo(); rewind(0, 'Question 1'); tryAgain(0, 'Question 1'); branch(0); copyLast();
          document.getElementById('composer').requestSubmit();
          await Promise.resolve();
        })()""")
        after = page.eval("""(() => {
          const log = document.getElementById('log');
          return { children: log.children.length, text: log.textContent,
                   html: log.innerHTML, draft: document.getElementById('input').value,
                   disabled: document.getElementById('input').disabled,
                   requests: __requests.length, toasts: document.querySelectorAll('.toast').length,
                   messages: __requests.filter((r) => r.method === 'POST'
                     && r.path.endsWith('/message')).length };
        })()""")
        assert after["requests"] == before["requests"]
        assert after["messages"] == 0
        assert after["children"] == before["children"]
        assert after["text"] == before["text"] and after["html"] == before["html"]
        assert after["draft"] == "blocked during replay" and after["draft"] == before["draft"]
        assert after["disabled"] is True
        assert after["toasts"] == 0
        _resume_replay(page)
        _ready(page, b.name)
        page.wait_for("document.querySelectorAll('#log .you').length === 12 && !view.replaying")
        finished = page.eval("""(() => {
          const log = document.getElementById('log');
          return { inert: log.inert, flag: log.dataset.replaying || null,
                   pointer: getComputedStyle(log).pointerEvents,
                   partial: view.partialLog, users: document.querySelectorAll('#log .you').length };
        })()""")
        assert finished["inert"] is False and finished["flag"] is None
        assert finished["pointer"] != "none" and finished["partial"] is False
        assert finished["users"] == 12
        page.eval("document.getElementById('input').value = ''")
        e2e._type(page, "after replay works")
        page.wait_for("$('input').value === 'after replay works'")
        page.eval("document.getElementById('composer').requestSubmit()")
        page.wait_for("document.getElementById('log').textContent.includes('after replay reply')")
        sent = page.eval("__requests.filter(r => r.method === 'POST'"
                         " && r.path === '/api/sessions/BID/message').length".replace("BID", b.name))
        assert sent == 1
    finally:
        _stop(httpd, srv)


def _mixed_history(folder):
    out_file = folder / "log" / "cmd.out"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text("$ echo hi\nhello from command\n", encoding="utf-8")
    lines = [
        {"ts": 1.0, "turn": 1, "kind": "user", "text": "Question with images", "images": 2},
        {"ts": 1.1, "turn": 1, "kind": "model_call", "model": "gpt-x"},
        {"ts": 1.2, "turn": 1, "kind": "tool_call", "tool": "subagent",
         "args": json.dumps({"description": "Explore repo", "prompt": "Inspect",
                             "mode": "read_only", "model": "gpt-x"}), "call_id": "s1"},
        {"ts": 1.3, "turn": 1, "kind": "tool_result", "tool": "subagent", "call_id": "s1",
         "result": {"status": "ok", "summary": "Subagent found it", "mode": "read_only",
                    "model": "gpt-x", "route": "gpt-x", "duration_s": 0.4}},
        {"ts": 1.4, "turn": 1, "kind": "tool_call", "tool": "bash",
         "args": json.dumps({"command": "echo hi"}), "call_id": "c1"},
        {"ts": 1.5, "turn": 1, "kind": "tool_result", "tool": "bash", "call_id": "c1",
         "exit_code": 0, "duration_s": 0.3, "output": str(out_file)},
        {"ts": 1.6, "turn": 1, "kind": "tool_call", "tool": "bash",
         "args": json.dumps({"command": "longjob", "description": "Background work", "background": True}),
         "call_id": "bg1"},
        {"ts": 1.7, "turn": 1, "kind": "tool_result", "tool": "bash", "call_id": "bg1",
         "background": True, "job_id": "job_abcdef0123456789abcdef0123456789",
         "state": "running", "revision": 0, "status": "running", "tail": "bg tail\n"},
        {"ts": 1.8, "turn": 1, "kind": "changes",
         "files": [{"path": "a.py", "added": 3, "deleted": 1}], "commit": "abc", "to": "def"},
        {"ts": 1.9, "turn": 1, "kind": "assistant",
         "text": "## Heading\n\nA [link](https://example.test/a) and `inline`.\n\n"
                 "```python\ndef f():\n    return 1\n```"},
        {"ts": 2.0, "turn": 1, "kind": "tool_call", "tool": "finish",
         "args": json.dumps({"summary": "Finished summary"}), "call_id": "f1"},
        {"ts": 2.1, "turn": 1, "kind": "turn_end", "status": "done"},
    ]
    lines += _turns(12, prefix="More", ts=1_700_000_100.0)
    log = folder / "log" / "journal.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as stream:
        for row in lines:
            stream.write(json.dumps(row) + "\n")
    return lines


def test_chunked_replay_equals_synchronous_dom_and_yields_with_locked_log(tmp_path, page):
    folder = _seed(tmp_path, title="Mixed", images={"0001.png": PNG, "0002.png": PNG})
    _mixed_history(folder)
    history = control.history(folder)
    assert any(entry["type"] == "changes" for entry in history)
    assert any(entry["type"] == "finish" for entry in history)
    assert any(entry["type"] == "user" and entry.get("pictures") for entry in history)
    history_json = json.dumps(history)
    httpd, hub = _server(tmp_path)
    try:
        _open(page, httpd, hub, hash=folder.name)
        _ready(page, folder.name)
        page.eval("""(() => {
          window.__canonLog = () => {
            const root = document.getElementById('log');
            const nodes = [...root.querySelectorAll('*')];
            return {
              count: nodes.length,
              order: nodes.map(n => n.tagName + ':' + (n.className || '')).join('|'),
              leaves: nodes.filter(n => n.children.length === 0).map(n => n.textContent).join('|'),
              text: root.textContent,
              links: [...root.querySelectorAll('a')].map(a => [a.getAttribute('href'), a.textContent]),
              codes: [...root.querySelectorAll('pre code')].map(c => c.textContent),
              images: [...root.querySelectorAll('img')].map(i => [i.getAttribute('src'), i.alt]),
            };
          };
        })()""")
        sync = page.eval(f"(() => {{ drawHistory({history_json}); return window.__canonLog(); }})()")
        page.eval("__timerGate.hold = true")
        page.eval(f"""(() => {{
          window.__probe = null;
          Promise.resolve().then(() => {{
            const log = document.getElementById('log');
            window.__probe = {{ replaying: view.replaying, flag: log.dataset.replaying || '',
              inert: log.inert, pointer: getComputedStyle(log).pointerEvents,
              partial: view.partialLog }};
          }});
          window.__replay = drawHistory({history_json}, false, {{ chunked: true, chunkMs: -1 }});
          return true;
        }})()""")
        page.wait_for("Boolean(window.__probe)")
        assert page.eval("__timerGate.queue.length > 0 && view.replaying === true") is True
        probe = page.eval("window.__probe")
        assert probe == {"replaying": True, "flag": "1", "inert": True,
                         "pointer": "none", "partial": True}
        page.eval("__timerGate.hold = false; __flushTimers()")
        assert page.eval("window.__replay") is True
        chunked = page.eval("window.__canonLog()")
        assert chunked == sync
        final = page.eval("""(() => {
          const log = document.getElementById('log');
          return { replaying: view.replaying, partial: view.partialLog,
                   inert: log.inert, flag: log.dataset.replaying || null,
                   pointer: getComputedStyle(log).pointerEvents };
        })()""")
        assert final == {"replaying": False, "partial": False, "inert": False,
                         "flag": None, "pointer": "auto"}
        page.eval("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        assert page.eval("Math.abs(log.scrollHeight - log.clientHeight - log.scrollTop) < 2") is True
    finally:
        _stop(httpd)


def test_timeline_refreshes_after_replay_and_stale_marks_clear_on_shorter_session(tmp_path, page):
    b = _seed(tmp_path, title="Big Beta", journal=_turns(12, "Beta", markdown=True))
    c = _seed(tmp_path, title="Gamma", journal=_turns(2, "Gamma"))
    d = _seed(tmp_path, title="Delta", journal=_turns(1, "Delta"))
    httpd, hub = _server(tmp_path)
    try:
        _open(page, httpd, hub)
        _pause_replay(page)
        _click_row(page, b.name)
        page.wait_for(f"view.loadingSession === {json.dumps(b.name)} && view.replaying === true "
                      "&& __timerGate.queue.length > 0")
        assert page.eval("document.querySelectorAll('.timeline-mark').length") == 0
        _resume_replay(page)
        _ready(page, b.name)
        page.wait_for("document.querySelectorAll('.timeline-mark').length === 12"
                      " && document.querySelector('.timeline-mark[aria-current]')?.dataset.start === '11'")
        hovered = page.eval("""(() => {
          const r = document.querySelector('.timeline-mark[data-start="3"]').getBoundingClientRect();
          return [r.left + r.width / 2, r.top + r.height / 2];
        })()""")
        page.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": hovered[0], "y": hovered[1]})
        page.wait_for("!document.querySelector('.timeline-preview').hidden")
        assert "Beta 4" in page.eval("document.querySelector('.timeline-title').textContent")
        page.eval("document.querySelector('.timeline-mark[data-start=\"3\"]').click()")
        page.wait_for("document.querySelector('.timeline-mark[aria-current]')?.dataset.start === '3'")
        assert page.eval("document.querySelector('.timeline-preview').hidden") is True

        _pause_replay(page)
        _click_row(page, b.name)
        page.wait_for(f"view.loadingSession === {json.dumps(b.name)} && view.replaying === true "
                      "&& __timerGate.queue.length > 0")
        _click_row(page, d.name)
        _ready(page, d.name)
        _resume_replay(page)
        page.eval("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        cleared = page.eval("""(() => ({
          session: view.session, replaying: view.replaying,
          marks: document.querySelectorAll('.timeline-mark').length,
          railHidden: document.querySelector('.timeline').hidden,
          previewHidden: document.querySelector('.timeline-preview').hidden,
          text: document.getElementById('log').textContent,
          users: document.querySelectorAll('#log .you').length,
        }))()""")
        assert cleared["session"] == d.name and cleared["replaying"] is False
        assert cleared["marks"] == 0 and cleared["railHidden"] is True
        assert cleared["previewHidden"] is True and cleared["users"] == 1
        assert "Delta 1" in cleared["text"] and "Beta" not in cleared["text"]
        _click_row(page, c.name)
        _ready(page, c.name)
        page.wait_for("document.querySelectorAll('.timeline-mark').length === 2")
        shorter = page.eval("""(() => ({
          session: view.session,
          marks: document.querySelectorAll('.timeline-mark').length,
          railHidden: document.querySelector('.timeline').hidden,
          users: document.querySelectorAll('#log .you').length,
        }))()""")
        assert shorter == {"session": c.name, "marks": 2, "railHidden": False, "users": 2}
    finally:
        _stop(httpd)


def test_sent_pictures_from_a_switched_chat_never_leak_onto_text_only_messages(tmp_path, page):
    srv = FakeResponses([[say("reply one")], [say("reply two")]])
    session.save_setting("api_base", srv.url)
    session.set_trust(tmp_path, True)
    a = _seed(tmp_path, title="Alpha", journal=_turns(1, "Alpha"))
    b = _seed(tmp_path, title="Beta", journal=_turns(1, "Beta"))
    httpd, hub = _server(tmp_path)
    try:
        _open(page, httpd, hub, hash=a.name)
        _ready(page, a.name)
        encoded = base64.b64encode(PNG).decode()
        page.eval("""(() => {
          const bytes = Uint8Array.from(atob(B64), ch => ch.charCodeAt(0));
          attach([new File([bytes], 'dot.png', { type: 'image/png' })]);
        })()""".replace("B64", json.dumps(encoded)))
        page.wait_for("view.images.length === 1 && pendingAttachments().length === 0")
        e2e._type(page, "image message")
        page.wait_for("$('input').value === 'image message'")
        page.eval(f"__gateFetch('/api/sessions/{a.name}/message', 'hold')")
        page.eval("document.getElementById('composer').requestSubmit()")
        page.wait_for("__gates[0].waiting && Array.isArray(view.sentPics)")
        assert page.eval("view.sentPics.length") == 1
        _click_row(page, b.name)
        _ready(page, b.name)
        assert page.eval("view.sentPics") is None
        page.eval("__gates[0].release()")
        wait_until(lambda: len(srv.requests) >= 1 and not hub.controller(a.name).busy,
                   timeout=10, what="the first turn to finish")
        e2e._type(page, "text only message")
        page.wait_for("$('input').value === 'text only message'")
        page.eval("document.getElementById('composer').requestSubmit()")
        page.wait_for("document.getElementById('log').textContent.includes('reply two')")
        result = page.eval("""(() => ({
          users: [...document.querySelectorAll('#log .you')].map(n => n.textContent),
          pics: document.querySelectorAll('#log .you .pics').length,
          images: document.querySelectorAll('#log .you img').length,
        }))()""")
        assert result["users"][-1] == "text only message"
        assert result["users"].count("text only message") == 1
        assert result["pics"] == 0 and result["images"] == 0
    finally:
        _stop(httpd, srv)


def _resync_journal(folder):
    out = folder / "log" / "resync.out"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("$ echo ok\nok\n", encoding="utf-8")
    heavy = ("## Section\n\n"
             + "\n".join(f"- line {k} with **bold** and [link](https://example.test/{k})" for k in range(60))
             + "\n\n```python\n"
             + "\n".join(f"def part_{k}(): return {k}" for k in range(80))
             + "\n```\n")
    lines = [
        {"ts": 1.0, "turn": 1, "kind": "user", "text": "First question", "images": 0},
        {"ts": 1.1, "turn": 1, "kind": "model_call", "model": "gpt-x"},
        {"ts": 1.2, "turn": 1, "kind": "tool_call", "tool": "subagent",
         "args": json.dumps({"description": "Inspect repo", "prompt": "Inspect",
                             "mode": "read_only", "model": "gpt-x"}), "call_id": "call-1"},
        {"ts": 1.3, "turn": 1, "kind": "tool_result", "tool": "subagent", "call_id": "call-1",
         "result": {"status": "ok", "summary": "Inspected", "mode": "read_only",
                    "model": "gpt-x", "route": "gpt-x"}},
    ]
    for index in range(6):
        lines.append({"ts": 1.4 + index * 0.01, "turn": 1, "kind": "assistant",
                      "text": f"{heavy}\n\nDocument {index}"})
    for index in range(26):
        lines.append({"ts": 2.0 + index * 0.02, "turn": 1, "kind": "tool_call", "tool": "bash",
                      "args": json.dumps({"command": f"echo {index}"}), "call_id": f"b{index}"})
        lines.append({"ts": 2.01 + index * 0.02, "turn": 1, "kind": "tool_result", "tool": "bash",
                      "call_id": f"b{index}", "exit_code": 0, "duration_s": 0.1, "output": str(out)})
    lines.append({"ts": 3.0, "turn": 1, "kind": "changes",
                  "files": [{"path": "a.py", "added": 1, "deleted": 0}], "commit": "c", "to": "d"})
    lines.append({"ts": 3.1, "turn": 1, "kind": "assistant", "text": "Closing summary."})
    lines.append({"ts": 3.2, "turn": 1, "kind": "turn_end", "status": "done"})
    log = folder / "log" / "journal.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as stream:
        for row in lines:
            stream.write(json.dumps(row) + "\n")
    return lines


def test_jobs_resync_replays_chunked_and_drains_live_events_without_duplicates(tmp_path, page):
    a = _seed(tmp_path, title="Resync", journal=())
    _resync_journal(a)
    httpd, hub = _server(tmp_path)
    try:
        _open(page, httpd, hub, init=FAKE_EVENT_SOURCE, hash=a.name)
        page.wait_for(f"view.session === {json.dumps(a.name)} && __streams.length === 1")
        page.eval("document.getElementById('input').focus()")
        e2e._type(page, "draft in A")
        page.wait_for("$('input').value === 'draft in A'")
        controller = hub.controller(a.name)
        job_seq = controller.seq
        _pause_replay(page)
        page.eval(f"""(() => {{
          __emit(0, {{ type: 'hello', state: {{ id: {json.dumps(a.name)}, cwd: {json.dumps(str(tmp_path))},
            busy: false, title: 'Snapshot title' }}, jobs_resync: true, seq: {job_seq} }});
        }})()""")
        page.wait_for("view.replaying === true && __timerGate.queue.length > 0"
                      " && document.getElementById('log').dataset.replaying === '1'")
        page.eval(f"""(() => {{
          __emit(0, {{ type: 'user', n: 0, text: 'First question', seq: {job_seq} }});
          __emit(0, {{ type: 'tool_start', name: 'subagent', parent_turn: 1, call_id: 'call-1',
            args: {{ description: 'Inspect repo', prompt: 'Inspect', mode: 'read_only', model: 'gpt-x' }},
            seq: {job_seq + 1} }});
          __emit(0, {{ type: 'user', n: 1, text: 'Live message during replay', seq: {job_seq + 2} }});
          __emit(0, {{ type: 'user', queued: true, text: 'Queued live', seq: {job_seq + 3} }});
          __emit(0, {{ type: 'assistant', text: 'Live answer during replay', seq: {job_seq + 4} }});
          __emit(0, {{ type: 'idle', state: {{ id: {json.dumps(a.name)}, cwd: {json.dumps(str(tmp_path))},
            busy: false, title: 'Live title' }}, seq: {job_seq + 5} }});
        }})()""")
        _resume_replay(page)
        page.wait_for("view.replaying === false && view.loadingSession === null"
                      " && document.getElementById('title').textContent === 'Live title'"
                      " && document.getElementById('log').textContent.includes('Live answer during replay')",
                      timeout=15)
        result = page.eval("""(() => {
          const log = document.getElementById('log');
          return {
            session: view.session, title: view.state.title, replaying: view.replaying,
            partial: view.partialLog, loadFlag: log.dataset.replaying || null, inert: log.inert,
            draft: document.getElementById('input').value,
            storedDraft: drafts[view.session] || '',
            users: [...document.querySelectorAll('#log .you .text')].map(n => n.textContent),
            text: log.textContent,
            subagents: document.querySelectorAll('#log details.step.subagent').length,
            streams: __streams.length,
          };
        })()""")
        assert result["session"] == a.name and result["title"] == "Live title"
        assert result["replaying"] is False and result["partial"] is False
        assert result["loadFlag"] is None and result["inert"] is False
        assert result["draft"] == "draft in A" and result["storedDraft"] == "draft in A"
        assert result["users"] == ["First question", "Live message during replay", "Queued live"]
        assert result["subagents"] == 1, "duplicate subagent tool_start must not add another card"
        assert result["streams"] == 1
        assert result["text"].count("First question") == 1
        assert result["text"].index("Live message during replay") < result["text"].index("Live answer during replay")
        page.eval(f"""__emit(0, {{ type: 'user', n: 2, text: 'After resync', seq: {job_seq + 10} }})""")
        page.wait_for("document.getElementById('log').textContent.includes('After resync')")
        assert page.eval("document.querySelectorAll('#log .you').length") == 4
        assert page.eval("__streams.length") == 1
    finally:
        _stop(httpd)


def test_history_images_bind_to_loading_session_and_ticket_refreshes_follow_the_session(tmp_path, page):
    a = _seed(tmp_path, title="Alpha", journal=_turns(1, "Alpha"))
    b = _seed(tmp_path, title="Big Beta",
              journal=_turns(12, "Beta", markdown=True, images={"0001.png": PNG, "0002.png": PNG}),
              images={"0001.png": PNG, "0002.png": PNG})
    c = _seed(tmp_path, title="Gamma", journal=_turns(1, "Gamma", images={"0001.png": PNG}),
              images={"0001.png": PNG})
    httpd, hub = _server(tmp_path)
    try:
        _open(page, httpd, hub, hash=a.name)
        _ready(page, a.name)
        _pause_replay(page)
        _click_row(page, b.name)
        page.wait_for(f"view.loadingSession === {json.dumps(b.name)} && view.replaying === true "
                      "&& __timerGate.queue.length > 0")
        during = page.eval("""(() => ({
          session: view.session, ticket: view.assetTicket,
          images: [...document.querySelectorAll('#log img')].map(i => i.getAttribute('src')),
        }))()""")
        assert during["session"] is None
        assert during["ticket"]
        assert during["images"]
        assert all(f"/api/sessions/{b.name}/images/" in src for src in during["images"])
        assert all(f"ticket={during['ticket']}" in src for src in during["images"])
        _resume_replay(page)
        _ready(page, b.name)
        page.eval("for (const img of document.querySelectorAll('#log img')) img.loading = 'eager'")
        page.wait_for("[...document.querySelectorAll('#log img')].length === 2"
                      " && [...document.querySelectorAll('#log img')]"
                      ".every(img => img.complete && img.naturalWidth > 0)")
        loaded = page.eval("[...document.querySelectorAll('#log img')]"
                           ".map(i => i.getAttribute('src'))")
        assert all(f"/api/sessions/{b.name}/images/" in src for src in loaded)
        scope_b = f"/api/sessions/{b.name}/"
        page.wait_for("__ticketTimers.size === 1")
        page.eval("__fireTicketTimers()")
        page.wait_for(f"__requests.filter(r => r.path === '/api/ticket'"
                      f" && decodeURIComponent(r.url).includes({json.dumps(scope_b)})).length === 1",
                      timeout=10)
        page.wait_for("__ticketTimers.size === 1")
        _click_row(page, c.name)
        _ready(page, c.name)
        assert page.eval("__ticketTimers.size") == 1, "the previous session's refresh timer must be cancelled"
        mark = page.eval("__requests.length")
        scope_c = f"/api/sessions/{c.name}/"
        page.eval("__fireTicketTimers()")
        page.wait_for(f"__requests.slice({mark}).filter(r => r.path === '/api/ticket').length === 1",
                      timeout=10)
        page.wait_for("__ticketTimers.size === 1")
        page.eval("__fireTicketTimers()")
        page.wait_for(f"__requests.slice({mark}).filter(r => r.path === '/api/ticket').length === 2",
                      timeout=10)
        tickets = page.eval(f"""__requests.slice({mark}).filter(r => r.path === '/api/ticket')
          .map(r => decodeURIComponent(r.url))""")
        assert len(tickets) == 2
        assert all(scope_c in url for url in tickets)
        assert all(scope_b not in url for url in tickets)
        page.eval("for (const img of document.querySelectorAll('#log img')) img.loading = 'eager'")
        page.wait_for("[...document.querySelectorAll('#log img')].length === 1"
                      " && [...document.querySelectorAll('#log img')]"
                      ".every(img => img.complete && img.naturalWidth > 0)")
        final_images = page.eval("[...document.querySelectorAll('#log img')]"
                                 ".map(i => i.getAttribute('src'))")
        ticket = page.eval("view.assetTicket")
        assert final_images and all(f"/api/sessions/{c.name}/images/" in src for src in final_images)
        assert all(f"ticket={ticket}" in src for src in final_images)
    finally:
        _stop(httpd)


def _settings_switch(page):
    page.eval("void openSettings('defaults')")
    page.wait_for("Boolean(document.querySelector('.progress-setting .switch'))")
    page.eval("document.querySelector('.progress-setting .switch').click()")


def test_settings_save_does_not_overwrite_a_replaying_conversation_with_welcome(tmp_path, page, monkeypatch):
    from freehand import model_catalog

    monkeypatch.setattr(model_catalog, "_fetch_models", lambda cfg: [])
    a = _seed(tmp_path, title="Alpha", journal=_turns(1, "Alpha"))
    b = _seed(tmp_path, title="Big Beta", journal=_turns(12, "Beta", markdown=True))
    httpd, hub = _server(tmp_path)
    try:
        _open(page, httpd, hub, hash=a.name)
        _ready(page, a.name)
        _pause_replay(page)
        _click_row(page, b.name)
        page.wait_for(f"view.loadingSession === {json.dumps(b.name)} && view.replaying === true "
                      "&& __timerGate.queue.length > 0")
        before = page.eval("""(() => ({
          children: document.getElementById('log').children.length,
          text: document.getElementById('log').textContent,
        }))()""")
        page.eval("__gateFetch('/api/state', 'hold')")
        _settings_switch(page)
        page.wait_for("__gates[0].waiting")
        page.eval("__gates[0].release()")
        page.wait_for("__gates[0].jsonRead === true")
        page.eval("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        after = page.eval("""(() => ({
          welcome: Boolean(document.querySelector('#log .welcome')),
          children: document.getElementById('log').children.length,
          text: document.getElementById('log').textContent,
          replaying: view.replaying, loading: view.loadingSession,
        }))()""")
        assert after["welcome"] is False
        assert after["replaying"] is True and after["loading"] == b.name
        assert after["children"] == before["children"] and after["text"] == before["text"]
        page.eval("document.getElementById('dialog').close()")

        page.eval("void openSettings('account', 'advanced')")
        page.wait_for("Boolean(document.querySelector('[data-section=models] .model-row input'))")
        page.eval("__gateFetch('/api/state', 'hold')")
        page.eval("document.querySelector('[data-section=models] .model-row input')"
                  ".value = 'replay-guard-model'")
        page.eval("document.querySelector('[data-section=models] button.ink').click()")
        page.wait_for("__gates[1].waiting")
        page.eval("__gates[1].release()")
        page.wait_for("__gates[1].jsonRead === true")
        page.eval("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        workbench = page.eval("""(() => ({
          welcome: Boolean(document.querySelector('#log .welcome')),
          children: document.getElementById('log').children.length,
          text: document.getElementById('log').textContent,
          replaying: view.replaying, loading: view.loadingSession,
        }))()""")
        assert workbench["welcome"] is False
        assert workbench["replaying"] is True and workbench["loading"] == b.name
        assert workbench["children"] == before["children"] and workbench["text"] == before["text"]
        page.eval("document.getElementById('dialog').close()")
        _resume_replay(page)
        _ready(page, b.name)
        page.wait_for("document.querySelectorAll('#log .you').length === 12")
        assert page.eval("Boolean(document.querySelector('#log .welcome'))") is False
    finally:
        _stop(httpd)


def test_settings_save_does_not_overwrite_a_loading_conversation_with_welcome(tmp_path, page):
    a = _seed(tmp_path, title="Alpha", journal=_turns(1, "Alpha"))
    b = _seed(tmp_path, title="Beta", journal=_turns(1, "Beta"))
    httpd, hub = _server(tmp_path)
    try:
        _open(page, httpd, hub, hash=a.name)
        _ready(page, a.name)
        page.eval(f"__gateFetch('/api/sessions/{b.name}', 'hold')")
        _click_row(page, b.name)
        page.wait_for(f"__gates[0].waiting && view.loadingSession === {json.dumps(b.name)}")
        page.eval("__gateFetch('/api/state', 'hold')")
        _settings_switch(page)
        page.wait_for("__gates[1].waiting")
        page.eval("__gates[1].release()")
        page.wait_for("__gates[1].jsonRead === true")
        page.eval("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        state = page.eval("""(() => ({
          welcome: Boolean(document.querySelector('#log .welcome')),
          loading: view.loadingSession, ringing: view.replaying,
          overlayHidden: document.getElementById('session-loading').hidden,
          mainLoading: document.querySelector('main').classList.contains('loading-session'),
        }))()""")
        assert state["welcome"] is False
        assert state["loading"] == b.name and state["ringing"] is False
        assert state["overlayHidden"] is False and state["mainLoading"] is True
        page.eval("document.getElementById('dialog').close()")
        page.eval("__gates[0].release()")
        _ready(page, b.name)
        page.wait_for("document.querySelector('#log').textContent.includes('Beta 1')")
        assert page.eval("Boolean(document.querySelector('#log .welcome'))") is False
    finally:
        _stop(httpd)
