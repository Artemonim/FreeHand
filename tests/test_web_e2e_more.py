"""The browser interface in a real headless Chromium, beyond a turn: another process's turn followed, sessions that
finish in the background, the drawer beside the input, settings that ask first, a reply stopped midway, images sent
again, messages edited in place, text files attached, the sidebar complete, pins and archives, keys. Offline: the
model APIs are scripted (fakes.py), and Chromium is driven over the DevTools protocol (test_web_e2e.CDPPage)."""
from __future__ import annotations

import base64
import json
import os
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import test_web_e2e as e2e
from browser_ui import click as ui_click
from fakes import FakeResponses, call, say, send_json, send_sse, stream_events
from freehand import server, session, workbench
from freehand.runtime.agent import Agent

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5E"
                       "rkJggg==")
_type, _press = e2e._type, e2e._press


@pytest.fixture()
def page(chrome_binary):
    p = e2e.CDPPage(chrome_binary)
    try:
        yield p
    finally:
        p.close()


def serve(tmp_path, url, page, before=None):
    """The page of a server on *tmp_path*, its model at *url*; *before*: a script run in the page before its own."""
    httpd, hub = server.make_server(tmp_path, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    session.save_setting("api_base", url)
    session.set_trust(tmp_path, True)
    if before:
        page.call("Page.addScriptToEvaluateOnNewDocument", {"source": before})
    page.navigate(server.address(httpd, hub))
    page.wait_for("typeof view !== 'undefined' && Boolean(view.overview)"
                  " && Boolean(document.querySelector('#log .welcome'))"
                  " && [...document.querySelectorAll('#log .welcome img')].filter(i => i.checkVisibility())"
                  ".every(i => i.complete && i.naturalHeight > 0)")
    return httpd, hub


def stop(httpd, *fakes):
    httpd.shutdown()
    httpd.server_close()
    for f in fakes:
        f.close()


def send(page, text):
    _type(page, text)
    _press(page, "Enter", 13)


def key(page, k, code, vk, modifiers=0):
    for kind in ("keyDown", "keyUp"):
        page.call("Input.dispatchKeyEvent", {"type": kind, "key": k, "code": code, "windowsVirtualKeyCode": vk,
                                             "modifiers": modifiers})


IDLE = "view.state && !view.state.busy && !view.state.elsewhere"


def test_a_turn_run_by_another_process_is_followed_and_what_is_sent_meanwhile_stays(tmp_path, isolated_home, page):
    def slow(body):
        time.sleep(2.5)
        return [say("answered in the terminal")]
    srv = FakeResponses([[say("first")], slow])
    httpd, hub = serve(tmp_path, srv.url, page)
    try:
        send(page, "hello")
        page.wait_for(f"{IDLE} && view.sent.length === 1")
        other = Agent(session.sessions_dir() / page.eval("view.session"))       # the terminal, on this session
        other.log_to_stderr = False
        other.start()
        threading.Thread(target=other.submit, args=("asked in the terminal",), daemon=True).start()
        page.wait_for("view.state.elsewhere && document.body.innerText.includes('asked in the terminal')")
        assert page.eval("document.getElementById('composer').classList.contains('busy')")
        assert page.eval("Boolean(document.querySelector('.turn.live'))")              # Working, with its time
        assert page.eval("document.title").startswith("● ")
        assert "another Freehand window or terminal" in page.eval("$('hint').textContent")
        send(page, "me too")
        page.wait_for("$('notice').textContent.includes('another Freehand window or terminal')")
        assert page.eval("document.getElementById('input').value") == "me too"          # kept, not dropped
        page.wait_for(f"{IDLE} && document.body.innerText.includes('answered in the terminal')", timeout=20)
        page.wait_for("$('notice').hidden")                     # "send it once that turn is done": it is
        assert not page.eval("Boolean(document.querySelector('.turn.live'))")
        assert not page.eval("document.title").startswith("● ")
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd, srv)


def test_inline_skill_popup_offers_only_skills_and_sends_the_raw_message(tmp_path, isolated_home, page):
    srv = FakeResponses([[say("Hello.")], [say("Deployed.")]])
    skill = tmp_path / ".agents" / "skills" / "deploy" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: deploy\ndescription: ship the release\n---\n# Deploy\n\nFollow the checklist.\n",
                     encoding="utf-8")
    commands = tmp_path / ".freehand" / "commands"
    commands.mkdir(parents=True)
    (commands / "decide.md").write_text("---\ndescription: decide something\n---\nDecide.\n", encoding="utf-8")
    httpd, hub = serve(tmp_path, srv.url, page)
    try:
        page.wait_for("view.commands.some(c => c.name === 'deploy') && "
                      "view.commands.some(c => c.name === 'decide')")
        send(page, "hello")
        page.wait_for(f"{IDLE} && document.body.innerText.includes('Hello.')")
        _type(page, "Use /de")
        page.wait_for("JSON.stringify(view.popupItems.map(i => i.key)) === JSON.stringify(['/deploy'])")
        assert page.eval("!$('popup').hidden")
        _press(page, "Enter", 13)
        page.wait_for("$('input').value === 'Use /deploy '")
        assert page.eval("$('input').selectionStart === $('input').value.length")
        _type(page, "for staging")
        assert page.eval("$('input').value") == "Use /deploy for staging"
        _press(page, "Enter", 13)
        page.wait_for(f"{IDLE} && document.body.innerText.includes('Deployed.')")
        logged = page.eval("$('log').innerText")
        assert "Use /deploy for staging" in logged and "<invoked_skill" not in logged
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd, srv)

    sent = srv.requests[1]["input"][-1]["content"][0]["text"]
    assert sent.count('<invoked_skill name="deploy"') == 1
    assert str(skill) in sent and "# Deploy" in sent and sent.endswith("Use /deploy for staging")
    assert str(commands / "decide.md") not in sent


def test_slash_popup_ignores_help_shell_paths_and_stays_closed_through_cursor_moves(tmp_path, isolated_home, page):
    srv = FakeResponses([[say("Hello.")]])
    httpd, hub = serve(tmp_path, srv.url, page)
    try:
        send(page, "hello")
        page.wait_for(f"{IDLE} && document.body.innerText.includes('Hello.')")
        requests_before = len(srv.requests)

        page.eval("setInput(''); grow(); $('input').focus()")
        _type(page, "/HELP")
        assert page.eval("view.popupItems.length === 0 && $('popup').hidden")
        _press(page, "Enter", 13)
        page.wait_for("!$('notice').hidden && $('notice').textContent.includes('/HELP')")
        assert page.eval("$('input').value") == "/HELP" and not page.eval("$('dialog').open")
        assert len(srv.requests) == requests_before

        page.eval("setInput(''); grow(); $('input').focus()")
        _type(page, "!echo /de")
        assert page.eval("view.popupItems.length === 0 && $('popup').hidden")

        page.eval("setInput(''); grow(); $('input').focus()")
        _type(page, "/app/src")
        for _ in range(6):
            key(page, "ArrowLeft", "ArrowLeft", 37)
        page.wait_for("$('input').selectionStart === 2")
        assert page.eval("view.popupItems.length === 0 && $('popup').hidden")
        assert page.eval("$('input').value") == "/app/src"
        assert not page.eval("Boolean(view.state && view.state.archived)")

        page.eval("setInput(''); grow(); $('input').focus()")
        _type(page, "/he")
        page.wait_for("[...document.querySelectorAll('#popup .k')].some(k => k.textContent === '/help')")
        _press(page, "Escape", 27)
        page.wait_for("view.popupItems.length === 0 && $('popup').hidden")
        key(page, "ArrowLeft", "ArrowLeft", 37)
        key(page, "ArrowRight", "ArrowRight", 39)
        assert page.eval("view.popupItems.length === 0 && $('popup').hidden")
        _press(page, "Enter", 13)
        page.wait_for("!$('notice').hidden && $('notice').textContent.includes('/he')")
        assert page.eval("$('input').value") == "/he" and not page.eval("$('dialog').open")
        assert len(srv.requests) == requests_before
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd, srv)


NOTIFY = """window.__notes = []; window.__sounds = [];
window.Audio = class { constructor(src) { this.src = String(src); this.played = 0; __sounds.push(this); }
  play() { this.played++; return Promise.resolve(); } pause() {} };
window.Notification = class { constructor(title, o) { this.title = title; this.body = o.body; this.options = o;
  __notes.push(this); }
  close() {} static get permission() { return "granted"; } static requestPermission() { return "granted"; } };"""


def test_a_session_that_finishes_in_the_background_notifies_and_its_notification_opens_it(tmp_path, isolated_home,
                                                                                          page):
    def slow(body):
        time.sleep(2)
        return [say("done in the background")]
    srv = FakeResponses([slow])
    session.save_setting("notify", "system")
    httpd, hub = serve(tmp_path, srv.url, page, before=NOTIFY)
    try:
        c = hub.create(tmp_path)
        c.send("work on it")
        page.eval("document.hasFocus = () => false")             # the person is in another window
        page.eval("loadOverview()")
        page.wait_for(f"view.busyIds.has({c.dir.name!r}) && document.title.startsWith('● ')")
        while hub.busy():
            time.sleep(0.1)
        page.eval("loadOverview()")
        page.wait_for("__notes.length === 1")
        assert page.eval("[__notes[0].title, __notes[0].body]") == ["work on it", "The model is done."]
        assert page.eval("__notes[0].options.silent !== true")
        page.wait_for("__sounds.length === 1 && __sounds[0].played === 1")
        assert page.eval("__sounds[0].src") == "/notify-done.wav"
        assert page.eval("document.title").startswith("✓ ")                 # finished, not seen yet
        page.eval("__notes[0].onclick()")
        page.wait_for(f"view.session === {c.dir.name!r} && document.body.innerText.includes('done in the background')")
        page.wait_for("!document.title.startsWith('✓ ')")
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd, srv)


# The desktop app: an unsigned build's page has its permission denied (macOS refuses the app), so the page leaves
# notifications to the app's own process, which shows its own card (desktop/notice.js).
DESKTOP_NOTIFY = """window.__notes = []; window.__desk = [];
window.Notification = class { constructor(title, o) { __notes.push(title); } close() {}
  static get permission() { return "denied"; } static requestPermission() { return "denied"; } };
window.freehandDesktop = { platform: 'darwin', attention() {}, focus() {},
  notify: (title, body, id, look) => __desk.push([title, body, id, look]),
  onCommand: (fn) => { window.__command = fn; } };"""


def test_in_the_desktop_app_a_finished_session_notifies_through_the_app(tmp_path, isolated_home, page):
    def slow(body):
        time.sleep(2)
        return [say("done in the background")]
    srv = FakeResponses([slow])
    httpd, hub = serve(tmp_path, srv.url, page, before=DESKTOP_NOTIFY)
    pane = "document.querySelector('#dialog .pane')"
    try:
        page.eval("void openSettings('defaults')")
        page.wait_for(f"Boolean({pane}) && {pane}.textContent.includes('Notifications')")
        page.eval("document.querySelector('#dialog .switch[aria-label=\"Notify when a reply is ready\"]').click()")
        deadline = time.time() + 10
        while session.load_settings().get("notify") != "system" and time.time() < deadline:
            time.sleep(0.05)
        assert session.load_settings().get("notify") == "system"     # on, though the page's permission is denied
        assert "Notifications are blocked" not in page.eval(f"{pane}.textContent")
        page.eval("document.getElementById('dialog').close()")
        page.wait_for("view.notify === 'system'")

        c = hub.create(tmp_path)
        c.send("work on it")
        page.eval("document.hasFocus = () => false")
        page.eval("loadOverview()")
        page.wait_for(f"view.busyIds.has({c.dir.name!r})")
        while hub.busy():
            time.sleep(0.1)
        page.eval("loadOverview()")
        page.wait_for("__desk.length === 1")
        assert page.eval("__desk[0].slice(0, 3)") == ["work on it", "The model is done.", c.dir.name]
        dark = page.eval("getComputedStyle(document.documentElement).colorScheme === 'dark'")
        assert page.eval("__desk[0][3]") == {"ok": True, "dark": dark, "lang": "en"}    # the card's look
        assert page.eval("__notes.length") == 0                  # not the page's own, which the app would lose
        page.eval(f"__command('session', {c.dir.name!r})")       # its notification was clicked
        page.wait_for(f"view.session === {c.dir.name!r} && document.body.innerText.includes('done in the background')")
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd, srv)


NOTIFY_SOUND = """window.__notes = []; window.__sounds = []; window.__noteAttempts = 0;
window.__throwNotification = false; window.__notificationPermission = "granted";
window.Audio = class { constructor(src) { this.src = String(src); this.played = 0; __sounds.push(this); }
  play() { this.played++; return Promise.resolve(); } pause() {} };
window.Notification = class {
  constructor(title, o) {
    __noteAttempts++;
    if (window.__throwNotification) throw new Error("no notifications");
    this.title = title; this.body = o.body; this.options = o; __notes.push(this);
  }
  close() {}
  static get permission() { return window.__notificationPermission; }
  static requestPermission() { return window.__notificationPermission; }
};"""


DESKTOP_SOUND = """window.__notes = []; window.__desk = []; window.__sounds = [];
window.Audio = class { constructor(src) { this.src = String(src); this.played = 0; __sounds.push(this); }
  play() { this.played++; return Promise.resolve(); } pause() {} };
window.Notification = class { constructor(title, o) { this.body = o.body; this.options = o; __notes.push(this); }
  close() {} static get permission() { return "granted"; } static requestPermission() { return "granted"; } };
window.freehandDesktop = { platform: 'darwin', attention() {}, focus() {},
  notify: (title, body, id, look) => __desk.push([title, body, id, look]),
  onCommand: (fn) => { window.__command = fn; } };"""


def settle(page):
    return page.eval("(async () => { await new Promise(r => setTimeout(r, 0)); "
                     "return [__notes.length, __sounds.length, __sounds.filter(a => a.played).length]; })()")


def wait_idle(hub, timeout=15.0):
    deadline = time.time() + timeout
    while hub.busy() and time.time() < deadline:
        time.sleep(0.03)
    assert not hub.busy(), f"the hub stayed busy for {timeout}s"


@pytest.mark.parametrize(("kind", "expected"), [("replied", "/notify-done.wav"),
                                                ("error", "/notify-question.wav")])
def test_browser_notification_plays_outcome_sound_after_notification_is_created(
        tmp_path, isolated_home, page, kind, expected):
    script = [[say("done in the background")]] if kind == "replied" else [
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}})]
    srv = FakeResponses(script)
    session.save_setting("notify", "system")
    httpd, hub = serve(tmp_path, srv.url, page, before=NOTIFY_SOUND)
    try:
        page.eval("document.hasFocus = () => false")
        send(page, "work on it")
        page.wait_for(f"{IDLE} && __notes.length === 1")
        assert page.eval("__notes[0].options.silent !== true")
        assert page.eval("Boolean(__notes[0].body)")
        page.wait_for("__sounds.length === 1 && __sounds[0].played === 1")
        assert page.eval("__sounds[0].src") == expected
        assert settle(page) == [1, 1, 1]
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd, srv)


def test_browser_notification_skips_audio_when_notification_construction_fails(
        tmp_path, isolated_home, page):
    srv = FakeResponses([[say("done in the background")]])
    session.save_setting("notify", "system")
    httpd, hub = serve(tmp_path, srv.url, page, before=NOTIFY_SOUND)
    try:
        page.eval("window.__throwNotification = true; document.hasFocus = () => false")
        send(page, "work on it")
        page.wait_for(f"{IDLE} && __noteAttempts === 1")
        assert settle(page) == [0, 0, 0]
        assert page.eval("__noteAttempts") == 1
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd, srv)


@pytest.mark.parametrize("case", ["default", "off", "denied", "focused", "desktop", "replay"])
def test_browser_sound_is_gated_to_permitted_away_nonsystem_notifications(
        tmp_path, isolated_home, page, case):
    if case == "off":
        session.save_setting("notify", "off")
    elif case in ("denied", "focused", "desktop", "replay"):
        session.save_setting("notify", "system")
    release = None
    if case == "focused":
        entered = threading.Event()
        release = threading.Event()

        def held(body):
            entered.set()
            assert release.wait(10)
            return [say("done in the background")]
        script = [held]
    elif case in ("default", "off", "denied", "desktop"):
        script = [[say("done in the background")]]
    else:
        script = [[say("old finished turn")]]
    srv = FakeResponses(script)
    before = DESKTOP_SOUND if case == "desktop" else NOTIFY_SOUND
    httpd, hub = serve(tmp_path, srv.url, page, before=before)
    try:
        if case in ("default", "off", "denied", "desktop"):
            page.eval("document.hasFocus = () => false")
            if case == "denied":
                page.eval("window.__notificationPermission = 'denied'")
            send(page, "work on it")
            page.wait_for(f"{IDLE} && document.body.innerText.includes('done in the background')")
            if case == "desktop":
                page.wait_for("__desk.length === 1")
                assert page.eval("__sounds.length === 0 && __notes.length === 0")
            else:
                assert settle(page) == [0, 0, 0]
        elif case == "focused":
            page.eval("document.hasFocus = () => true; "
                      "Object.defineProperty(document, 'hidden', {value: false, configurable: true})")
            assert not page.eval("document.hidden || !document.hasFocus()")
            c = hub.create(tmp_path)
            c.send("background work")
            assert entered.wait(10)
            page.eval("loadOverview()")
            page.wait_for(f"view.busyIds.has({c.dir.name!r})")
            release.set()
            wait_idle(hub)
            page.eval("loadOverview()")
            page.wait_for("Boolean(document.querySelector('#toasts .toast'))")
            assert settle(page) == [0, 0, 0]
        else:
            c = hub.create(tmp_path)
            c.send("old finished turn")
            wait_idle(hub)
            page.eval("document.hasFocus = () => false; view.notify = 'system'")
            page.eval(f"openSession({c.dir.name!r})")
            page.wait_for(f"view.session === {c.dir.name!r} && !view.replaying "
                          "&& document.body.innerText.includes('old finished turn')")
            assert settle(page) == [0, 0, 0]
            assert page.eval("__noteAttempts") == 0
        assert not page.exceptions, page.exceptions
    finally:
        if release is not None:
            release.set()
        stop(httpd, srv)


@pytest.mark.parametrize(("kind", "expected_ok"), [("replied", True), ("error", False)])
def test_desktop_payload_and_sound_use_explicit_failure_outcome_not_body_text(
        tmp_path, isolated_home, page, kind, expected_ok):
    script = [[say("done in the background")]] if kind == "replied" else [
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "The model is done."}})]
    srv = FakeResponses(script)
    session.save_setting("notify", "system")
    httpd, hub = serve(tmp_path, srv.url, page, before=DESKTOP_SOUND)
    try:
        page.wait_for("view.notify === 'system'")
        page.eval("document.hasFocus = () => false")
        send(page, "work on it")
        page.wait_for("__desk.length === 1")
        look = page.eval("__desk[0][3]")
        assert look["ok"] is expected_ok
        assert set(look) == {"ok", "dark", "lang"}
        assert settle(page) == [0, 0, 0]
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd, srv)


def test_ended_uses_explicit_outcome_when_body_matches_success_text(tmp_path, isolated_home, page):
    srv = FakeResponses([])
    session.save_setting("notify", "system")
    httpd, hub = serve(tmp_path, srv.url, page, before=DESKTOP_SOUND)
    try:
        page.wait_for("view.notify === 'system'")
        page.eval("document.hasFocus = () => false")
        page.eval("ended('s-other', 'Fix the build', 'The model is done.', false)")
        page.wait_for("__desk.length === 1")
        assert page.eval("__desk[0][3].ok") is False
        assert settle(page) == [0, 0, 0]
        page.eval("delete window.freehandDesktop.notify")
        page.eval("ended('s-other', 'Fix the build', 'The model is done.', false)")
        page.wait_for("__notes.length === 1 && __sounds.length === 1 && __sounds[0].played === 1")
        assert page.eval("__sounds[0].src") == "/notify-question.wav"
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd, srv)


def test_browser_interrupted_turn_plays_question_sound_with_visual_notification(
        tmp_path, isolated_home, page):
    srv = Stalls()
    session.save_setting("notify", "system")
    httpd, hub = serve(tmp_path, srv.url, page, before=NOTIFY_SOUND)
    try:
        page.eval("document.hasFocus = () => false")
        page.wait_for("view.notify === 'system'")
        send(page, "tell me")
        page.wait_for("document.body.innerText.includes('Half of a reply') && view.state && view.state.busy")
        _press(page, "Escape", 27)
        page.wait_for(f"{IDLE} && __notes.length === 1", timeout=20)
        assert page.eval("__notes[0].options.silent !== true")
        assert page.eval("Boolean(__notes[0].body)")
        page.wait_for("__sounds.length === 1 && __sounds[0].played === 1")
        assert page.eval("__sounds[0].src") == "/notify-question.wav"
        assert settle(page) == [1, 1, 1]
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd, srv)


def test_the_drawer_leaves_the_input_in_sight_and_closes_from_beside_it(tmp_path, isolated_home, page):
    srv = FakeResponses([[call("bash", 1, command="echo hi > made.txt")], [say("made it")]])
    httpd, hub = serve(tmp_path, srv.url, page)
    clear = """(() => { const d = $('drawer').getBoundingClientRect();
        return ['send', 'model', 'composer'].every((id) => $(id).getBoundingClientRect().right <= d.left + 0.5); })()"""
    try:
        send(page, "make a file")
        page.wait_for(f"{IDLE} && document.body.innerText.includes('made it')")
        for width in (1600, 1320, 1000, 800):
            page.set_viewport(width, 800)
            page.eval("showChanges()")
            page.wait_for("!$('drawer').hidden && view.drawer === 'changes'")
            assert page.eval(clear), f"the drawer covers the input at {width}px"
            assert page.eval("$('side').getBoundingClientRect().right <= 0") == (width <= 1320)
            assert page.eval("document.documentElement.scrollWidth - innerWidth") <= 1
        page.eval("$('menu').click()")                        # the sidebar, over the page beside the drawer
        page.wait_for("$('app').classList.contains('nav') && getComputedStyle($('scrim')).display === 'block'")
        page.eval("$('scrim').click()")
        assert not page.eval("$('app').classList.contains('nav')") and not page.eval("$('drawer').hidden")
        page.set_viewport(700, 800)                           # a phone: the drawer over the page, a tap beside it
        page.wait_for("getComputedStyle($('scrim')).display === 'block'")
        page.eval("document.elementFromPoint(20, 400).click()")
        page.wait_for("$('drawer').hidden && view.drawer === null")
        page.set_viewport(390, 800)                           # and the sidebar likewise
        page.eval("$('menu').click()")
        page.wait_for("$('app').classList.contains('nav')")
        page.eval("document.elementFromPoint(370, 400).click()")
        page.wait_for("!$('app').classList.contains('nav')")
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd, srv)


def test_overview_changes_follow_a_running_turn_and_an_undo(tmp_path, isolated_home, page):
    release_reply = threading.Event()

    def finish(_body):
        release_reply.wait(20)
        return [say("made one")]

    srv = FakeResponses([[call("bash", 1, command="echo 1 > a1 && echo 2 > a2")], [say("made two")],
                         [call("bash", 2, command="echo 3 > b1")], finish])
    work = tmp_path / "work"                              # not the home the fixture made beside it
    work.mkdir()
    httpd, hub = serve(work, srv.url, page)
    count = "document.querySelector('.overview-changes .overview-hint')?.textContent"
    title = "document.querySelector('.overview-changes').title"
    try:
        send(page, "first message")
        page.wait_for(f"{IDLE} && view.changes?.files.length === 2")
        page.eval("document.querySelector('.workspace-menu').click()")
        page.wait_for(f"{count} === '2 files'")
        assert "since “first message”" in page.eval(title)
        page.eval("closeMenus()")
        send(page, "second message")
        page.wait_for("view.state.busy")
        page.eval("document.querySelector('.workspace-menu').click()")
        page.wait_for(f"view.state.busy && {count} === '1 file'", timeout=10)
        assert "since “second message”" in page.eval(title)       # updates while the menu and turn stay open
        release_reply.set()
        page.wait_for(f"{IDLE} && document.body.innerText.includes('made one')", timeout=20)
        page.eval("document.querySelector('.overview-changes').click()")
        page.wait_for("$('drawer-title').textContent === 'Changes since “second message”'")
        page.eval("[...document.querySelectorAll('#drawer-body button')].find(b => b.textContent === 'Undo these')"
                  ".click()")
        page.wait_for("document.getElementById('dialog').open")
        page.eval("[...document.querySelectorAll('#dialog button')].find(b => b.textContent.startsWith('Yes')).click()")
        # what an undo would now put back: the first message's changes, said to be since it
        page.wait_for("view.changes?.files.length === 2 && view.changes.label === 'first message'")
        page.eval("document.querySelector('.workspace-menu').click()")
        page.wait_for(f"{count} === '2 files' && {title}.includes('since “first message”')")
        page.wait_for("$('drawer-title').textContent === 'Changes since “first message”'")
        assert not (work / "b1").exists() and (work / "a1").exists()
        assert not page.exceptions, page.exceptions
    finally:
        release_reply.set()
        stop(httpd, srv)


def test_settings_ask_before_removing_or_replacing_and_say_what_they_did(tmp_path, isolated_home, page, monkeypatch):
    monkeypatch.setattr("freehand.ui._fetch_models", lambda cfg: [])
    srv = FakeResponses([])
    httpd, hub = serve(tmp_path, srv.url, page)
    pane = "document.querySelector('#dialog .pane')"
    click = "[...document.querySelectorAll('#dialog button')].find(b => b.textContent === %s).click()"
    try:
        # a connection: added with its key, then deleted only once that is confirmed
        anywhere = "[...document.querySelectorAll('dialog[open] button')].find(b => b.textContent === %s).click()"
        key = "document.querySelector('#dialog input[aria-label=\"API key\"]')"
        page.eval("void openSettings('account', 'openrouter')")
        page.wait_for(f"Boolean({key})")
        page.eval(f"{key}.value = 'sk-test'; "      # kept off the default, which cannot be deleted
                  "document.querySelector('#dialog [aria-label=\"Use for new conversations\"]').click()")
        page.eval(click % "'Add connection'")
        page.wait_for("$('toasts').textContent.includes('Connection added')")
        page.wait_for(f"{pane}.textContent.includes('Delete connection')")
        page.eval(click % "'Delete connection'")
        page.wait_for("document.body.textContent.includes('Delete connection?')")
        page.eval(anywhere % "'Cancel'")
        page.wait_for("!document.body.textContent.includes('Delete connection?')")
        assert page.eval(f"{pane}.textContent.includes('OpenRouter')")
        page.eval(click % "'Delete connection'")
        page.wait_for("document.body.textContent.includes('Delete connection?')")
        page.eval("[...document.querySelectorAll('dialog[open] button.danger')].pop().click()")
        page.wait_for(f"!{pane}.textContent.includes('OpenRouter')")

        page.eval("[...document.querySelectorAll('#dialog nav button')].find(b => b.dataset.tab === 'mcp').click()")
        fill = ("(() => { const f = [...document.querySelectorAll('#dialog .pane form input')];"
                " const set = (n, v) => { f[n].value = v; f[n].dispatchEvent(new Event('input')); };"
                " set(0, 'files'); set(1, %s); document.querySelector('#dialog .pane form').requestSubmit(); })()")
        page.eval(fill % "'echo one'")
        page.wait_for("$('toasts').textContent.includes('Files added')")
        page.eval(fill % "'echo two'")
        page.wait_for(f"{pane}.textContent.includes('There is a server named files already. Replace it?')")
        page.eval(click % "'Replace'")
        page.wait_for(f"{pane}.textContent.includes('echo two')")
        assert session.load_settings()["mcp_servers"]["files"]["command"] == "echo"
        assert session.load_settings()["mcp_servers"]["files"]["args"] == ["two"]
        page.eval(click % "'Remove'")
        page.wait_for(f"{pane}.textContent.includes('Remove files?')")
        page.eval(click % "'Remove'")
        page.wait_for(f"{pane}.textContent.includes('No MCP servers yet.')")
        page.eval("document.getElementById('dialog').close()")

        base = server.address(httpd, hub).split("/?")[0]
        page.call("Browser.setPermission", {"permission": {"name": "notifications"}, "setting": "denied",
                                            "origin": base})
        page.eval("void openSettings('defaults')")
        page.wait_for(f"Boolean({pane}) && {pane}.textContent.includes('Notifications')")
        page.eval("document.querySelector('#dialog .switch[aria-label=\"Notify when a reply is ready\"]').click()")
        page.wait_for(f"{pane}.textContent.includes('Notifications are blocked for this page')")
        assert session.load_settings().get("notify") is None
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd, srv)


class Stalls:
    """Streams the start of a reply, then waits (until closed); every later request is answered at once."""

    def __init__(self):
        self.requests, self.stop = [], threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                outer.requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                if len(outer.requests) > 1:
                    send_sse(self, stream_events({"id": "r", "status": "completed", "model": "fake",
                                                  "output": [say("going on")], "usage": {}}))
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for delta in ("Half of ", "a reply"):
                    ev = {"type": "response.output_text.delta", "output_index": 0, "delta": delta}
                    self.wfile.write(f"event: {ev['type']}\ndata: {json.dumps(ev)}\n\n".encode())
                self.wfile.flush()
                deadline = time.time() + 30
                while not outer.stop.wait(0.05) and time.time() < deadline:
                    try:
                        self.wfile.write(b": waiting\n\n")
                        self.wfile.flush()
                    except OSError:
                        break

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.stop.set()
        self.httpd.shutdown()
        self.httpd.server_close()


def test_a_reply_stopped_midway_stays_and_the_model_goes_on_from_it(tmp_path, isolated_home, page):
    srv = Stalls()
    httpd, hub = serve(tmp_path, srv.url, page)
    try:
        send(page, "tell me")
        page.wait_for("document.body.innerText.includes('Half of a reply')")
        _press(page, "Escape", 27)
        page.wait_for(f"{IDLE} && document.body.innerText.includes('the model has what it wrote so far')")
        page.eval("window.__beforeReload = 1; location.reload()")
        page.wait_for("!window.__beforeReload && (typeof view !== 'undefined' && view.state) "
                      "&& Boolean(document.querySelector('.say.cut'))")
        assert page.eval("document.querySelector('.say.cut').dataset.raw") == "Half of a reply"
        send(page, "go on")
        page.wait_for("document.body.innerText.includes('going on')")
    finally:
        stop(httpd, srv)
    assert "Half of a reply" in json.dumps(srv.requests[1]["input"])


def test_try_again_sends_the_images_of_the_message_again(tmp_path, isolated_home, page):
    bodies = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            if len(bodies) == 1:
                send_json(self, 401, {"error": {"message": "bad key"}})
                return
            send_sse(self, stream_events({"id": "r", "status": "completed", "model": "fake",
                                          "output": [say(f"answer {len(bodies)}")], "usage": {}}))
    fake = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    project = tmp_path / "project"
    project.mkdir()                                  # rewind snapshots must not capture the test's own state
    httpd, hub = serve(project, f"http://127.0.0.1:{fake.server_address[1]}", page)
    try:
        page.eval(f"view.images.push({{name: 'dot.png', data: {base64.b64encode(PNG).decode()!r}, "
                  "url: 'data:image/png;base64,' + " + repr(base64.b64encode(PNG).decode()) + "}); drawThumbs()")
        send(page, "what is in it")
        page.wait_for("Boolean(document.querySelector('.receipt.err .again'))", timeout=20)
        page.eval("document.querySelector('.receipt.err .again').click()")
        page.wait_for(f"{IDLE} && document.body.innerText.includes('answer 2')", timeout=20)
        assert page.eval("document.querySelectorAll('.you').length") == 1
        assert page.eval("document.querySelectorAll('.you .pics img').length") == 1
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd)
        fake.shutdown()
        fake.server_close()
    assert len(bodies) == 2 and all('"input_image"' in json.dumps(b["input"]) for b in bodies)


def test_text_files_go_with_a_message_and_other_files_are_refused_or_given_as_paths(tmp_path, isolated_home, page):
    srv = FakeResponses([[say("read it")]])
    notes = tmp_path / "notes.py"
    notes.write_text("print('```')\n")
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 binary")
    httpd, hub = serve(tmp_path, srv.url, page)
    try:
        doc = page.call("DOM.getDocument")["root"]["nodeId"]
        node = page.call("DOM.querySelector", {"nodeId": doc, "selector": "#file"})["nodeId"]
        page.call("DOM.setFileInputFiles", {"nodeId": node, "files": [str(notes), str(pdf)]})
        page.wait_for("document.querySelectorAll('#thumbs .file').length === 2")
        page.wait_for("$('toasts').textContent.includes('only images and text files')")
        send(page, "look at this")
        page.wait_for("$('notice').textContent.includes('Remove or reattach')")
        assert not srv.requests
        assert page.eval("input.value") == "look at this"
        page.eval("$('thumbs').querySelector('.bad button').click(); send()")
        page.wait_for("document.body.innerText.includes('read it')")
    finally:
        stop(httpd, srv)
    sent = srv.requests[0]["input"][0]["content"][0]["text"]
    assert sent.endswith("look at this\n\nnotes.py:\n````py\nprint('```')\n````")   # a fence longer than its own


def test_older_desktop_bridges_show_file_cards_without_native_previews(tmp_path, isolated_home, page):
    srv = FakeResponses([])
    stub = "window.freehandDesktop = { platform: 'linux', pathFor: (f) => '/data/' + f.name };"
    httpd, hub = serve(tmp_path, srv.url, page, before=stub)
    try:
        page.eval("attach([new File(['%PDF'], 'my paper.pdf', {type: 'application/pdf'})])")
        assert page.eval("$('input').value") == ''
        assert page.eval("view.files[0].path") == '/data/my paper.pdf'
        assert page.eval("document.querySelector('.file-card-name').textContent") == 'my paper.pdf'
        page.eval("attach([new File(['x = 1'], 'a.py', {type: 'text/x-python'})], true)")     # Shift: paths
        assert page.eval("$('input').value") == '/data/a.py '
    finally:
        stop(httpd, srv)


def _listed(d, title, asked):
    session.set_title(d, title)
    (d / "messages.json").write_text(json.dumps([{"items": 0, "commit": None, "text": title, "time": asked}]))


def test_the_sidebar_lists_every_project_and_session_and_search_finds_projects(tmp_path, isolated_home, page):
    srv = FakeResponses([])
    here = (tmp_path / "here").resolve()
    here.mkdir()
    for i in range(server.MAX_LISTED + 2):
        folder = (tmp_path / f"proj-{i:02d}").resolve()
        folder.mkdir()
        _listed(session.create(folder, interactive=True), f"in {i}", 2000.0 + i)
    crowded = (tmp_path / "proj-00").resolve()
    for i in range(server.MAX_LISTED):
        _listed(session.create(crowded, interactive=True), f"more {i}", 500.0 + i)
    httpd, hub = serve(here, srv.url, page)
    try:
        page.set_viewport(1280, 900)
        assert page.eval("document.querySelector('#conversations h2').textContent") == "Conversations"
        assert page.eval("document.querySelectorAll('#sessions .proj').length") == server.MAX_LISTED
        page.eval("[...document.querySelectorAll('#sessions .all.projects')][0].click()")
        page.wait_for(f"document.querySelectorAll('#sessions .proj').length === {server.MAX_LISTED + 3}")
        box = "[...document.querySelectorAll('#sessions .proj')].find(p => p.querySelector('.proj-head').title"
        box += ".endsWith('proj-00'))"
        page.eval(f"{box}.querySelector('.all').click()")
        page.wait_for(f"{box}.querySelectorAll('.row').length === {server.MAX_LISTED + 1}")
        page.eval("search(true)")
        page.call("Input.insertText", {"text": "proj-01"})
        page.wait_for("Boolean(document.querySelector('#sessions .row.project'))")
        page.eval("document.querySelector('#sessions .row.project').click()")
        page.wait_for("view.cwd.endsWith('proj-01') && $('find').parentNode.hidden")
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd, srv)


def test_sessions_are_pinned_and_archived_from_their_menu(tmp_path, isolated_home, page):
    srv = FakeResponses([])
    here = tmp_path.resolve()
    ids = []
    for i in range(3):
        d = session.create(here, interactive=True)
        _listed(d, f"talk {i}", 1000.0 + i)
        ids.append(d.name)
    httpd, hub = serve(tmp_path, srv.url, page)
    rows = "[...document.querySelectorAll('#sessions .proj .row')].map(r => r.querySelector('.name').textContent)"
    pick = "[...document.querySelectorAll('.pop button')].find(b => b.textContent === %r).click()"
    menu = "document.querySelector('[data-menu=\"session:%s\"]').click()"
    try:
        assert page.eval(rows) == ["talk 2", "talk 1", "talk 0"]
        page.eval(menu % ids[0])
        page.eval(pick % "Pin to the top")
        page.wait_for(f"JSON.stringify({rows}) === JSON.stringify(['talk 0', 'talk 2', 'talk 1'])")
        assert page.eval("Boolean(document.querySelector('#sessions .row.pinned svg'))")
        page.eval(menu % ids[1])
        page.eval(pick % "Archive")
        page.wait_for(f"JSON.stringify({rows}) === JSON.stringify(['talk 0', 'talk 2'])")
        page.eval("search(true)")
        page.call("Input.insertText", {"text": "talk 1"})
        page.wait_for("[...document.querySelectorAll('#sessions .row .meta')].some(m => m.textContent.startsWith("
                      "'archived'))")
        page.eval("document.querySelector('#sessions .row').click()")
        page.wait_for(f"view.session === {ids[1]!r} && $('title').classList.contains('archived')")
        page.eval("$('more').click()")
        page.eval(pick % "Unarchive")
        page.wait_for("!$('title').classList.contains('archived')")
        page.eval("search(false)")
        page.wait_for(f"{rows}.length === 3")
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd, srv)


def test_slash_commands_that_are_messages_are_offered_and_sent_as_their_text(tmp_path, isolated_home, page):
    srv = FakeResponses([[say("hello sent")]])
    mine = isolated_home / "commands"
    mine.mkdir(parents=True)
    (mine / "hello.md").write_text("---\ndescription: say hello\n---\nSay hello to $ARGUMENTS.\n")
    httpd, hub = serve(tmp_path, srv.url, page)
    try:
        page.wait_for("view.commands.some(c => c.name === 'hello')")
        _type(page, "/hell")
        page.wait_for("[...document.querySelectorAll('#popup .k')].some(k => k.textContent === '/hello')")
        assert page.eval("$('popup').getAttribute('role')") == "listbox"
        _press(page, "Enter", 13)
        assert page.eval("$('input').value") == "/hello "
        _type(page, "the world")
        _press(page, "Enter", 13)
        page.wait_for("document.body.innerText.includes('hello sent')")
        page.eval("help()")                                   # the list of keys names it too
        assert "/hello" in page.eval("document.getElementById('dialog').textContent")
    finally:
        stop(httpd, srv)
    assert "Say hello to the world." in json.dumps(srv.requests[0]["input"])


def test_keys_toggle_the_sidebar_list_the_keys_rename_and_return_from_menus(tmp_path, isolated_home, page):
    srv = FakeResponses([[say("hi")]])
    httpd, hub = serve(tmp_path, srv.url, page)
    meta = 4                                                  # ⌘; the page takes Ctrl alike
    try:
        page.set_viewport(1400, 860)
        send(page, "a session")
        page.wait_for(f"{IDLE} && document.body.innerText.includes('hi')")
        assert page.eval("$('model').title").endswith(f"Using {srv.url}")           # not "Not signed in"
        key(page, "b", "KeyB", 66, meta)
        page.wait_for("$('app').classList.contains('noside') && getComputedStyle($('side')).display === 'none'")
        assert page.eval("$('menu').offsetParent !== null")
        page.eval("window.__beforeReload = 1; location.reload()")
        page.wait_for("!window.__beforeReload && (typeof view !== 'undefined' && view.state)")
        assert page.eval("$('app').classList.contains('noside')")                       # kept
        page.eval("$('menu').click()")
        page.wait_for("!$('app').classList.contains('noside') && $('side').getBoundingClientRect().width > 200")
        key(page, "/", "Slash", 191, meta)
        page.wait_for("$('dialog').open && $('dialog').textContent.includes('Keys and commands')")
        page.eval("$('dialog').close()")
        key(page, "F2", "F2", 113)
        page.wait_for("$('title').isContentEditable && document.activeElement.id === 'title'")
        _press(page, "Escape", 27)
        page.wait_for("!$('title').isContentEditable")
        page.eval("$('title').focus()")
        _press(page, "Enter", 13)
        page.wait_for("$('title').isContentEditable")
        _press(page, "Escape", 27)
        sid = page.eval("view.session")
        page.eval(f"document.querySelector('[data-menu=\"session:{sid}\"]').focus()")
        page.eval(f"document.querySelector('[data-menu=\"session:{sid}\"]').click()")
        page.wait_for("Boolean(document.querySelector('.pop[role=menu]'))")
        _press(page, "Escape", 27)
        page.wait_for(f"!document.querySelector('.pop') && document.activeElement.dataset.menu === 'session:{sid}'")
        page.eval("addProject('/no/such/folder')")
        page.wait_for("$('notice').textContent.includes('does not exist')")
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd, srv)


def test_the_conversation_is_not_read_out_word_by_word_and_every_button_has_a_name(tmp_path, isolated_home, page):
    srv = FakeResponses([[call("bash", 1, command="echo hi")], [say("All done.")]])
    httpd, hub = serve(tmp_path, srv.url, page)
    try:
        page.eval("view.images.push({name: 'a.png', data: '', url: 'data:,'}); drawThumbs()")
        send(page, "do it")
        page.wait_for(f"{IDLE} && document.body.innerText.includes('All done.')")
        assert page.eval("$('log').getAttribute('aria-live')") is None
        page.wait_for("$('announce').textContent === 'The model is done.'")
        page.eval("view.images.push({name: 'b.png', data: '', url: 'data:,'}); drawThumbs()")
        nameless = page.eval("""[...document.querySelectorAll('button')]
            .filter(b => b.getClientRects().length
                         && !(b.textContent.trim() || b.getAttribute('aria-label') || b.title))
            .map(b => b.outerHTML.slice(0, 120))""")
        assert nameless == [], nameless
        assert page.eval("$('thumbs').querySelector('.image-remove').getAttribute('aria-label')") == "Remove the image b.png"
    finally:
        stop(httpd, srv)


def test_the_model_chip_opens_one_panel_at_once_with_the_models_and_the_effort(tmp_path, page, monkeypatch):
    # A gateway's model list takes seconds. The page asks for it when it opens and the server keeps it, so the
    # chip shows the models at once: a search, the list (the current one marked), a name it does not list, the effort.
    fetched = []

    def slow(cfg):
        fetched.append(1)
        time.sleep(1.5)
        return ["claude-haiku", "gpt-luna", "gpt-sol"]
    monkeypatch.setattr("freehand.ui._fetch_models", slow)
    srv = FakeResponses([[say("on luna")]])
    httpd, hub = serve(tmp_path, srv.url, page)
    # each row says the model's name as people say it; the service's own spelling is its tooltip
    names = "[...document.querySelectorAll('.pop.models .model-list button')].map(b => b.title)"
    try:
        page.wait_for("Array.isArray(view.models)", timeout=10)          # fetched while the page was looked at
        page.eval("$('model').click()")
        assert page.eval(names) == ["claude-haiku", "gpt-luna", "gpt-sol"]      # no wait: drawn in the click
        assert page.eval("document.activeElement.type") == "search"
        assert page.eval("[...document.querySelectorAll('.pop.models .seg button')].map(b => b.textContent)") \
            == ["Low", "Medium", "High", "Extra high", "Max"][:page.eval("view.overview.efforts.length")]
        page.call("Input.insertText", {"text": "gpt"})
        assert page.eval(names) == ["gpt-luna", "gpt-sol"]
        e2e._press(page, "ArrowDown", 40)
        e2e._press(page, "Enter", 13)
        page.wait_for("!document.querySelector('.pop') && $('model').title.startsWith('gpt-sol')")
        assert page.eval("document.activeElement.id") == "input" and page.eval("view.session") is None
        page.eval("$('model').click()")                                         # again: the pick is marked
        assert page.eval("document.querySelector('.model-list button.current').title") == "gpt-sol"
        page.call("Input.insertText", {"text": "my-own-model"})
        assert page.eval("[...document.querySelectorAll('.pop.models .model-list button .name')]"
                         ".map(b => b.textContent)") == ["Use “my-own-model”"]
        e2e._press(page, "Escape", 27)
        page.wait_for("!document.querySelector('.pop')")
        assert page.eval("$('model').title").startswith("gpt-sol")              # Esc picked nothing
        assert len(fetched) == 1                                                # the server kept the list
        assert not page.exceptions, f"JS exceptions: {page.exceptions}"
    finally:
        stop(httpd, srv)


def test_before_the_list_comes_the_panel_says_so_and_fills_in(tmp_path, page, monkeypatch):
    gate = threading.Event()

    def held(cfg):
        gate.wait(10)
        return ["only-one"]
    monkeypatch.setattr("freehand.ui._fetch_models", held)
    srv = FakeResponses([])
    httpd, hub = serve(tmp_path, srv.url, page)
    try:
        page.eval("$('model').click()")
        page.wait_for("document.querySelector('.pop.models .empty')?.textContent === 'Loading models…'")
        gate.set()
        page.wait_for("document.querySelector('.pop.models .model-list button')?.title === 'only-one'")
    finally:
        gate.set()
        stop(httpd, srv)


def test_a_message_sent_while_a_chosen_project_loads_goes_there_and_its_conversation_stays_open(
        tmp_path, isolated_home, page):
    # Choosing a project takes a moment (its sessions, its state). A message sent in that moment went to the project
    # before, and the page then went back to the new project's empty start: the message seemed lost.
    srv = FakeResponses([[say("done there")]])
    first, other = tmp_path / "first", tmp_path / "other"
    first.mkdir()
    other.mkdir()
    httpd, hub = serve(first, srv.url, page)
    session.set_trust(other, True)
    try:
        page.eval("window.realApi = api; window.api = (path, body) => path.startsWith('/api/state?') "
                  "? new Promise((ok) => setTimeout(() => ok(realApi(path, body)), 700)) : realApi(path, body)")
        page.eval(f"void openFolder({json.dumps(str(other))})")
        page.eval("setInput('hello there')")
        _press(page, "Enter", 13)
        page.wait_for(f"{IDLE} && Boolean(view.session) && document.body.innerText.includes('done there')", timeout=20)
        made = session.info(session.sessions_dir() / page.eval("view.session"))
        assert os.path.realpath(session.project_path(made)) == os.path.realpath(other)
        assert os.path.realpath(page.eval("view.cwd")) == os.path.realpath(other)
        assert page.eval("document.querySelector('#log .you').textContent").startswith("hello there")
        assert page.eval("input.value") == ""
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd, srv)


def test_an_image_queued_mid_turn_is_withdrawn_restored_and_delivered(tmp_path, isolated_home, page):
    entered, release = threading.Event(), threading.Event()

    def held(body):
        entered.set()
        assert release.wait(20)
        return [call("bash", 1, command="echo hi")]

    srv = FakeResponses([held, [say("Saw the screenshot.")]])
    httpd, hub = serve(tmp_path, srv.url, page)
    try:
        send(page, "start")
        assert entered.wait(10)
        data = base64.b64encode(PNG).decode()
        page.eval(f"attach([new File([Uint8Array.from(atob('{data}'), c => c.charCodeAt(0))], "
                  "'shot.png', {type: 'image/png'})])")
        page.wait_for("!view.sending && view.images.length === 1 && !pendingAttachments().length")
        send(page, "use this screenshot")
        page.wait_for("Boolean(document.querySelector('.note.queued .pics img'))")
        assert page.eval("view.images.length") == 0
        page.eval("document.querySelector('.note.queued .link').click()")
        page.wait_for("!view.sending && view.images.length === 1 && $('input').value === 'use this screenshot'")
        page.wait_for("!document.querySelector('.note.queued')")
        _press(page, "Enter", 13)
        page.wait_for("Boolean(document.querySelector('.note.queued .pics img'))")
        release.set()
        page.wait_for(f"{IDLE} && document.body.innerText.includes('Saw the screenshot.')", timeout=20)
        page.wait_for("Boolean(document.querySelector('.you.queued .pics img'))")
        assert not page.eval("Boolean(document.querySelector('.note.queued'))")
        assert "input_image" in json.dumps(srv.requests[1]["input"])
        page.call("Page.reload")
        page.wait_for("Boolean(document.querySelector('.you.queued .pics img'))")
        page.wait_for("document.querySelector('.you.queued .pics img').naturalWidth === 1")
    finally:
        release.set()
        stop(httpd, srv)


def test_stopping_returns_a_queued_image_to_the_composer(tmp_path, isolated_home, page):
    srv = FakeResponses([[call("bash", 1, command="echo begun; sleep 30")]])
    httpd, hub = serve(tmp_path, srv.url, page)
    try:
        send(page, "wait")
        page.wait_for("Boolean(document.querySelector('[data-kind=tool].running'))")
        data = base64.b64encode(PNG).decode()
        page.eval(f"attach([new File([Uint8Array.from(atob('{data}'), c => c.charCodeAt(0))], "
                  "'shot.png', {type: 'image/png'})])")
        page.wait_for("!view.sending && view.images.length === 1 && !pendingAttachments().length")
        send(page, "use this screenshot")
        page.wait_for("Boolean(document.querySelector('.note.queued .pics img'))")
        page.eval("api(at('interrupt'), {})")
        page.wait_for(f"{IDLE} && view.images.length === 1 && $('input').value === 'use this screenshot'")
        page.wait_for("document.querySelector('#thumbs img').naturalWidth === 1")
        assert page.eval("view.images[0].data") == data
        assert not page.eval("Boolean(document.querySelector('.note.queued'))")
    finally:
        stop(httpd, srv)


def test_the_effort_buttons_are_those_the_picked_model_takes(tmp_path, page, monkeypatch):
    # Levels come from the catalog for this service: three, on/off, none at all, or (unknown) every level but off.
    # A model that does not take the effort set gets the nearest one it does, and the page says so.
    srv = FakeResponses([])
    host = urllib.parse.urlparse(srv.url).hostname
    monkeypatch.setattr("freehand.modelmetadata.bundled_efforts",
                        lambda: {host: {"gpt-sol": "low high max", "gpt-luna": "none high", "gpt-fixed": ""}})
    monkeypatch.setattr("freehand.ui._fetch_models", lambda cfg: ["gpt-sol", "gpt-luna", "gpt-fixed", "gpt-other"])
    httpd, hub = serve(tmp_path, srv.url, page)
    seg = "[...document.querySelectorAll('.pop.models .seg button')].map(b => b.textContent)"

    def pick(model):
        page.eval("$('model').click()")
        page.wait_for("Array.isArray(view.models) && view.models.length && document.querySelector('.pop.models')")
        page.eval(f"[...document.querySelectorAll('.pop.models .model-list button')]"
                  f".find(b => b.title === '{model}').click()")
        page.wait_for(f"!document.querySelector('.pop') && $('model').title.startsWith('{model}')")

    def offered(model):
        page.eval("$('model').click()")
        page.wait_for("document.querySelector('.pop.models')")
        shown = page.eval(seg), page.eval("document.querySelector('.pop.models .efforts').textContent")
        e2e._press(page, "Escape", 27)
        page.wait_for("!document.querySelector('.pop')")
        return shown

    try:
        page.wait_for("Array.isArray(view.models) && view.models.length", timeout=10)
        page.eval("setEffort('medium')")
        pick("gpt-sol")
        assert "reasoning effort Medium → High (gpt-sol takes Low, High, Max)" in page.eval("$('toasts').textContent")
        assert offered("gpt-sol")[0] == ["Low", "High", "Max"]
        assert page.eval("$('model').querySelector('.effort').textContent") == "High"
        pick("gpt-luna")
        assert offered("gpt-luna")[0] == ["Off", "On"]
        assert page.eval("$('model').querySelector('.effort').textContent") == "On"
        pick("gpt-fixed")
        buttons, text = offered("gpt-fixed")
        assert buttons == [] and "Set by the model" in text
        assert page.eval("$('model').querySelector('.effort')") is None
        pick("gpt-other")
        assert offered("gpt-other")[0] == ["Low", "Medium", "High", "Extra high", "Max"]
        assert not page.exceptions, f"JS exceptions: {page.exceptions}"
    finally:
        stop(httpd, srv)

def _ok_responses(count: int = 24, text: str = "ok") -> FakeResponses:
    return FakeResponses([[say(text)] for _ in range(count)])


def _install_gates(page):
    """Record api calls and let a test hold, release or reject matching requests deterministically."""
    page.eval("""(() => {
      window.__gates = [];
      window.__calls = [];
      window.__done = [];
      window.realApi = api;
      window.__stateCwd = (path) => {
        const p = String(path);
        if (!p.startsWith('/api/state')) return undefined;
        const params = new URLSearchParams(p.includes('?') ? p.slice(p.indexOf('?') + 1) : '');
        if (params.has('cwd')) return params.get('cwd');
        if (params.get('no_project') === '1') return null;
        return undefined;
      };
      window.__hold = (match, limit = 1) => {
        const gate = { match, limit, held: 0, items: [] };
        window.__gates.push(gate);
        return window.__gates.length - 1;
      };
      window.api = (path, body) => {
        const p = String(path);
        window.__calls.push({ path: p, post: body !== undefined, body: body === undefined ? null : body });
        const tracked = () => window.realApi(path, body).then(
          (data) => { window.__done.push(p); return data; },
          (err) => { window.__done.push(p); throw err; });
        const gate = window.__gates.find((g) => g.held < g.limit && g.match(p, body));
        if (!gate) return tracked();
        gate.held += 1;
        return new Promise((resolve, reject) => {
          gate.items.push({
            path: p, body,
            resolve: () => tracked().then(resolve, reject),
            reject: (err) => reject(err),
          });
        });
      };
      window.__drain = async (n = 12) => {
        for (let i = 0; i < n; i++) await Promise.resolve();
        return true;
      };
      window.__release = async (index) => {
        const item = window.__gates[index].items.shift();
        if (!item) throw new Error('no held request');
        await item.resolve();
        await window.__drain();
        return true;
      };
      window.__reject = async (index, message) => {
        const item = window.__gates[index].items.shift();
        if (!item) throw new Error('no held request');
        item.reject(Object.assign(new Error(message || 'Simulated failure'), { httpStatus: 500 }));
        await window.__drain();
        return true;
      };
      return true;
    })()""")


def _hold(page, predicate: str, limit: int = 1) -> int:
    return page.eval(f"window.__hold({predicate}, {limit})")


def _hold_state(page, cwd: str | None, limit: int = 1) -> int:
    target = "null" if cwd is None else json.dumps(cwd)
    return _hold(page, f"(path) => window.__stateCwd(path) === {target}", limit)


def _wait_gate(page, gate: int, count: int = 1):
    page.wait_for(f"window.__gates[{gate}].items.length === {count}")


def _wait_new_chat(page, cwd: str):
    page.wait_for(f"view.cwd === {json.dumps(cwd)} && view.session === null && !view.opening")


def _welcome_where(page):
    return page.eval("""(() => {
      const w = document.querySelector('.welcome .where');
      if (!w) return null;
      return { label: w.querySelector('b')?.textContent || '', title: w.title,
               busy: w.getAttribute('aria-busy') };
    })()""")


def _saved_drafts(page) -> dict:
    return page.eval("JSON.parse(localStorage.getItem('freehand.drafts') || '{}')")


def _wait_saved_draft(page, key: str, text: str):
    page.wait_for("JSON.parse(localStorage.getItem('freehand.drafts') || '{}')"
                  f"[{json.dumps(key)}] === {json.dumps(text)}")


def _project_name(page, path: str) -> str:
    return page.eval(f"(view.overview.projects.find(p => p.path === {json.dumps(path)}) || {{}}).name")


def _click_project_plus(page, name: str):
    # The project head shows its tools on hover; move the pointer there before hitting the plus.
    region = page.eval("""(() => {
      const head = [...document.querySelectorAll('#sessions .proj-head')]
        .find((h) => h.querySelector('.name')?.textContent === NAME);
      if (!head) return null;
      head.scrollIntoView({block: 'nearest'});
      const r = head.getBoundingClientRect();
      return [r.x + r.width / 2, r.y + r.height / 2];
    })()""".replace("NAME", json.dumps(name)))
    assert region, f"project is not in the sidebar: {name}"
    page.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": region[0], "y": region[1]})
    selector = f'button[aria-label="New conversation in {name}"]'
    page.wait_for(f"Boolean(document.querySelector({json.dumps(selector)})) && "
                  f"document.querySelector({json.dumps(selector)}).checkVisibility()")
    ui_click(page, selector)


def test_folder_switch_shows_target_pending_and_ignores_stale_or_queued_refresh(
        tmp_path, isolated_home, page):
    srv = _ok_responses(4)
    a, b, c = tmp_path / "alpha", tmp_path / "beta", tmp_path / "gamma"
    for folder in (a, b, c):
        folder.mkdir()
    a_path, b_path, c_path = (str(folder.resolve()) for folder in (a, b, c))
    session.save_setting("web_projects", {"added": [b_path, c_path], "hidden": []})
    session.set_trust(b, True)
    session.set_trust(c, True)
    httpd, hub = serve(a, srv.url, page)
    try:
        page.set_viewport(1280, 900)
        page.wait_for(f"view.cwd === {json.dumps(a_path)} && Boolean(document.querySelector('.welcome .where'))")
        initial = _welcome_where(page)
        assert initial and initial["title"] == a_path and initial["busy"] is None
        a_label = initial["label"]
        b_name = _project_name(page, b_path)
        assert b_name == "beta"

        send(page, "hello in alpha")
        page.wait_for(f"{IDLE} && !view.sending && Boolean(view.session) "
                      f"&& view.cwd === {json.dumps(a_path)}")
        _install_gates(page)

        # A passive refresh started in A stays in flight while the person asks for B.
        stale_gate = _hold_state(page, a_path)
        page.eval("window.__staleA = loadOverview(); true")
        _wait_gate(page, stale_gate, 1)
        b_gate = _hold_state(page, b_path)
        _click_project_plus(page, "beta")
        _wait_gate(page, b_gate, 1)
        page.wait_for("Boolean(document.querySelector('.welcome .where'))")

        pending = _welcome_where(page)
        assert pending is not None
        assert pending["busy"] == "true", "the pending target chip must be marked busy"
        assert pending["title"] == b_path
        assert pending["label"] == b_name or pending["label"].endswith(b_name)
        assert pending["label"] != a_label
        assert page.eval("view.cwd") == a_path
        assert page.eval("localStorage.getItem('freehand.cwd')") == a_path
        assert page.eval("view.session") is None
        assert page.eval("window.__calls.filter(c => c.post && c.path === '/api/sessions').length") == 0

        # Passive refreshes arriving while B is pending must not fetch the old folder.
        before = page.eval("window.__calls.filter(c => window.__stateCwd(c.path) !== undefined).length")
        page.eval("window.__queued1 = loadOverview(); window.__queued2 = loadOverview(); true")
        page.eval("window.__drain()")
        after = page.eval("window.__calls.filter(c => window.__stateCwd(c.path) !== undefined).length")
        assert after == before, "a passive refresh during pending B must not fetch A"
        assert page.eval(f"window.__gates[{b_gate}].items.length") == 1

        page.eval(f"window.__release({b_gate})")
        page.wait_for(f"view.cwd === {json.dumps(b_path)} && !view.opening")
        page.wait_for("Boolean(document.querySelector('.welcome .where')) && "
                      "!document.querySelector('.welcome .where').hasAttribute('aria-busy')")
        assert page.eval("localStorage.getItem('freehand.cwd')") == b_path
        assert page.eval("view.session") is None
        settled = _welcome_where(page)
        assert settled and settled["title"] == b_path and settled["busy"] is None
        assert settled["label"] == b_name or settled["label"].endswith(b_name)
        page.wait_for(f"window.__done.filter(p => window.__stateCwd(p) === {json.dumps(b_path)}).length >= 2")
        assert page.eval("window.__calls.filter(c => window.__stateCwd(c.path) === "
                         f"{json.dumps(a_path)}).length") == 1
        assert page.eval(f"Promise.all([window.__queued1, window.__queued2]).then(([x, y]) => x === y "
                         f"&& x.cwd === {json.dumps(b_path)})") is True

        # Releasing the stale passive A refresh afterwards changes nothing.
        page.eval(f"window.__release({stale_gate})")
        assert page.eval("window.__staleA.then(() => true)") is True
        assert page.eval("view.cwd") == b_path
        assert page.eval("view.overview.cwd") == b_path
        assert page.eval("localStorage.getItem('freehand.cwd')") == b_path
        still = _welcome_where(page)
        assert still and still["title"] == b_path and still["busy"] is None

        # Rapid B -> C then No project: the welcome says the pending target while C's stale answer is dropped.
        c_gate = _hold_state(page, c_path)
        np_gate = _hold_state(page, None)
        _click_project_plus(page, "gamma")
        _wait_gate(page, c_gate, 1)
        chip_c = _welcome_where(page)
        assert chip_c and chip_c["busy"] == "true" and chip_c["title"] == c_path
        assert chip_c["label"] == "gamma" or chip_c["label"].endswith("gamma")
        assert page.eval("view.cwd") == b_path
        page.eval("document.getElementById('new-conversation').click()")
        _wait_gate(page, np_gate, 1)
        chip_np = _welcome_where(page)
        assert chip_np is not None
        assert chip_np["busy"] == "true"
        assert chip_np["label"] == "Conversation"
        assert page.eval("view.cwd") == b_path

        page.eval(f"window.__release({c_gate})")
        page.wait_for(f"window.__done.filter(p => window.__stateCwd(p) === {json.dumps(c_path)}).length >= 1")
        assert page.eval("view.cwd") == b_path
        chip_np2 = _welcome_where(page)
        assert chip_np2 and chip_np2["label"] == "Conversation" and chip_np2["busy"] == "true"

        page.eval(f"window.__release({np_gate})")
        page.wait_for("view.cwd === null && view.session === null && !view.opening")
        page.wait_for("Boolean(document.querySelector('.welcome .where')) && "
                      "!document.querySelector('.welcome .where').hasAttribute('aria-busy')")
        assert _welcome_where(page)["label"] == "Conversation"
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd, srv)


def test_send_and_failed_send_across_folder_navigation(tmp_path, isolated_home, page):
    srv = _ok_responses(20)
    a, b, c = tmp_path / "alpha", tmp_path / "beta", tmp_path / "gamma"
    for folder in (a, b, c):
        folder.mkdir()
    a_path, b_path, c_path = (str(folder.resolve()) for folder in (a, b, c))
    session.save_setting("web_projects", {"added": [b_path, c_path], "hidden": []})
    for folder in (b, c):
        session.set_trust(folder, True)
    httpd, hub = serve(a, srv.url, page)
    try:
        page.set_viewport(1280, 900)
        page.wait_for(f"view.cwd === {json.dumps(a_path)} && Boolean(document.querySelector('.welcome .where'))")
        _install_gates(page)

        # (a) An older session A message POST still in flight must not block sending in B or hijack B later.
        send(page, "seed A")
        page.wait_for(f"{IDLE} && !view.sending && Boolean(view.session) "
                      f"&& view.cwd === {json.dumps(a_path)}")
        sid_a = page.eval("view.session")
        msgs_a = _hold(page, f"(path) => path === {json.dumps(f'/api/sessions/{sid_a}/message')}", 1)
        send(page, "slow from A")
        _wait_gate(page, msgs_a, 1)
        assert page.eval("view.sending") is True
        assert page.eval("$('input').value") == ""

        _click_project_plus(page, "beta")
        _wait_new_chat(page, b_path)
        send(page, "hello from B")
        page.wait_for(f"Boolean(view.session) && view.session !== {json.dumps(sid_a)} "
                      f"&& view.cwd === {json.dumps(b_path)} && !view.sending && {IDLE}")
        sid_b = page.eval("view.session")
        info_b = session.info(session.sessions_dir() / sid_b)
        assert os.path.realpath(info_b["project"]) == os.path.realpath(b)
        assert page.eval("$('input').value") == ""
        _type(page, "draft stays in B")
        page.wait_for("$('input').value === 'draft stays in B'")
        page.eval(f"window.__release({msgs_a})")
        wait_idle(hub)
        page.wait_for("!view.sending")
        assert page.eval("view.session") == sid_b
        assert page.eval("view.cwd") == b_path
        assert page.eval("view.state?.id") == sid_b
        assert page.eval("$('input').value") == "draft stays in B"
        shown = page.eval("[...document.querySelectorAll('#log .you')].map(n => n.textContent)")
        assert any("hello from B" in text for text in shown)
        assert not any("slow from A" in text for text in shown)

        # (b1) An older A send rejecting after switching to B keeps B's newer draft and restores A's unsent text
        # when A is opened again.
        ui_click(page, f'#sessions .row[data-session="{sid_a}"]')
        page.wait_for(f"view.session === {json.dumps(sid_a)} && view.cwd === {json.dumps(a_path)} "
                      "&& !view.opening && Boolean(view.state)")
        page.wait_for("$('input').value === ''")
        msgs_a2 = _hold(page, f"(path) => path === {json.dumps(f'/api/sessions/{sid_a}/message')}", 1)
        send(page, "unsent from A")
        _wait_gate(page, msgs_a2, 1)
        assert page.eval("$('input').value") == ""
        _click_project_plus(page, "beta")
        _wait_new_chat(page, b_path)
        page.wait_for("$('input').value === ''")
        _type(page, "draft for B")
        page.wait_for("$('input').value === 'draft for B'")
        _wait_saved_draft(page, "new:" + b_path, "draft for B")
        page.eval(f"window.__reject({msgs_a2}, 'saved failure')")
        page.wait_for("!view.sending")
        assert page.eval("$('input').value") == "draft for B", "a late A failure must not overwrite B's newer draft"
        _wait_saved_draft(page, sid_a, "unsent from A")
        assert _saved_drafts(page).get("new:" + b_path) == "draft for B"
        ui_click(page, f'#sessions .row[data-session="{sid_a}"]')
        page.wait_for(f"view.session === {json.dumps(sid_a)} && view.cwd === {json.dumps(a_path)} "
                      "&& !view.opening && Boolean(view.state)")
        page.wait_for("$('input').value === 'unsent from A'")
        _click_project_plus(page, "beta")
        _wait_new_chat(page, b_path)
        page.wait_for("$('input').value === 'draft for B'")

        # (b2) saveOriginalDraft must not overwrite a newer draft already saved under the same key.
        _click_project_plus(page, "gamma")
        _wait_new_chat(page, c_path)
        page.wait_for("$('input').value === ''")
        msg_old_c = _hold(page, "(path) => String(path).endsWith('/message')", 1)
        send(page, "old C message")
        _wait_gate(page, msg_old_c, 1)
        assert page.eval("view.session") is not None
        assert page.eval("view.sending") is True
        _click_project_plus(page, "gamma")
        _wait_new_chat(page, c_path)
        _type(page, "newer C draft")
        page.wait_for("$('input').value === 'newer C draft'")
        _wait_saved_draft(page, "new:" + c_path, "newer C draft")
        page.eval(f"window.__reject({msg_old_c}, 'old send failed')")
        page.wait_for("!view.sending")
        assert page.eval("$('input').value") == "newer C draft"
        stored = _saved_drafts(page)
        assert stored.get("new:" + c_path) == "newer C draft"
        assert all(value != "old C message" for value in stored.values() if isinstance(value, str))

        # (c) A -> +B -> send X while B is pending; B confirms; POST /api/sessions held; switch to C; release:
        # X belongs to new:B, not new:A and not C.
        _click_project_plus(page, "alpha")
        _wait_new_chat(page, a_path)
        page.wait_for("$('input').value === ''")
        b_state = _hold_state(page, b_path)
        _click_project_plus(page, "beta")
        _wait_gate(page, b_state, 1)
        sessions_gate = _hold(page, "(path, body) => path === '/api/sessions' && body !== undefined", 1)
        _type(page, "probing message X")
        _press(page, "Enter", 13)
        page.wait_for("view.sending")
        page.eval(f"window.__release({b_state})")
        _wait_gate(page, sessions_gate, 1)
        page.wait_for(f"view.cwd === {json.dumps(b_path)} && view.session === null && !view.opening")
        create_body = page.eval(f"window.__gates[{sessions_gate}].items[0].body")
        assert os.path.realpath(create_body["cwd"]) == os.path.realpath(b)
        assert page.eval("drafts[" + json.dumps("new:" + a_path) + "] || ''") == ""
        _click_project_plus(page, "gamma")
        _wait_new_chat(page, c_path)
        page.wait_for("$('input').value === 'newer C draft'")
        page.eval(f"window.__release({sessions_gate})")
        page.wait_for("!view.sending")
        assert page.eval("view.session") is None
        assert page.eval("view.cwd") == c_path
        assert page.eval("$('input').value") == "newer C draft"
        _wait_saved_draft(page, "new:" + b_path, "probing message X")
        stored = _saved_drafts(page)
        assert "probing message X" not in (stored.get("new:" + a_path) or "")
        assert "probing message X" not in (stored.get("new:" + c_path) or "")
        _click_project_plus(page, "beta")
        _wait_new_chat(page, b_path)
        page.wait_for("$('input').value === 'probing message X'")

        # (d) A send() error must not overwrite a newer text and attachment already in the active composer.
        _click_project_plus(page, "alpha")
        _wait_new_chat(page, a_path)
        page.wait_for("$('input').value === ''")
        msg_fail = _hold(page, "(path) => String(path).endsWith('/message')", 1)
        send(page, "message that fails")
        _wait_gate(page, msg_fail, 1)
        page.wait_for("Boolean(view.session) && view.sending")
        sid_fail = page.eval("view.session")
        assert page.eval("$('input').value") == ""
        _type(page, "newer text in composer")
        page.wait_for("$('input').value === 'newer text in composer'")
        data = base64.b64encode(PNG).decode()
        page.eval(f"attach([new File([Uint8Array.from(atob('{data}'), c => c.charCodeAt(0))], "
                  "'newer.png', {type: 'image/png'})])")
        page.wait_for("view.images.length === 1 && !pendingAttachments().length")
        assert page.eval("view.images[0].name") == "newer.png"
        page.eval(f"window.__reject({msg_fail}, 'send failed')")
        page.wait_for("!view.sending")
        assert page.eval("view.session") == sid_fail
        assert page.eval("$('input').value") == "newer text in composer"
        assert page.eval("view.images.length") == 1
        assert page.eval("view.images[0].name") == "newer.png"
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd, srv)


def _git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                           "-c", "commit.gpgsign=false", *args], cwd=cwd, capture_output=True,
                          text=True, check=True).stdout


def _init_repo(folder):
    folder.mkdir(parents=True, exist_ok=True)
    _git(folder, "init", "-b", "main")
    (folder / "README.md").write_text("hello\n", encoding="utf-8")
    _git(folder, "add", ".")
    _git(folder, "commit", "-m", "initial")


def _choose_worktree(page, branch: str):
    page.wait_for("Boolean(window.freehandPanels)")
    page.eval("freehandPanels.refresh({pr:false})")
    page.wait_for("Boolean(freehandPanels.summary()?.repo) && "
                  "Boolean(document.querySelector('#composer .chip.branch')) && "
                  "!document.querySelector('#composer .chip.branch').hidden")
    ui_click(page, "#composer .chip.branch")
    page.wait_for("Boolean(document.querySelector('.pop.branches-menu'))")
    ui_click(page, ".branch-before button:nth-of-type(2)")
    page.wait_for("dialog.open && Boolean(document.querySelector('dialog[open] input'))")
    page.eval("document.querySelector('dialog[open] input').select()")
    page.call("Input.insertText", {"text": branch})
    ui_click(page, "dialog[open] form button.ink")
    page.wait_for(f"!dialog.open && view.nextWorktree?.branch === {json.dumps(branch)}")


def test_worktree_choice_resets_on_project_switch_and_setup_scripts_skip_after_navigation(
        tmp_path, isolated_home, page):
    srv = _ok_responses(8)
    a, b = tmp_path / "alpha", tmp_path / "beta"
    _init_repo(a)
    _init_repo(b)
    a_path, b_path = str(a.resolve()), str(b.resolve())
    session.save_setting("web_projects", {"added": [a_path, b_path], "hidden": []})
    session.set_trust(b, True)
    workbench.save_scripts(a_path, [
        {"name": "Setup A", "command": "echo SETUP_A", "setup": True},
        {"name": "Manual A", "command": "echo MANUAL_A", "setup": False},
    ])
    httpd, hub = serve(a, srv.url, page)
    try:
        page.set_viewport(1280, 900)
        page.wait_for(f"view.cwd === {json.dumps(a_path)} && Boolean(view.overview)")
        _install_gates(page)

        # (a1) A worktree chosen on new chat A must not leak into a session created in B via sidebar +.
        _choose_worktree(page, "fh/leak")
        _click_project_plus(page, "beta")
        _wait_new_chat(page, b_path)
        assert page.eval("freehandNewSession()") == {}
        send(page, "hello beta")
        page.wait_for(f"{IDLE} && !view.sending && Boolean(view.session) "
                      f"&& view.cwd === {json.dumps(b_path)}")
        sid_b = page.eval("view.session")
        info_b = session.info(session.sessions_dir() / sid_b)
        assert os.path.realpath(info_b["project"]) == os.path.realpath(b)
        assert os.path.realpath(info_b["cwd"]) == os.path.realpath(b)
        assert not info_b.get("worktree")
        assert "fh/leak" not in _git(a, "branch")
        assert "fh/leak" not in _git(b, "branch")
        worktrees_b = [line for line in _git(b, "worktree", "list", "--porcelain").splitlines()
                       if line.startswith("worktree ")]
        assert len(worktrees_b) == 1

        # (a2) A worktree session POST for A still in flight when switching to B must be cancelled in the UI.
        _click_project_plus(page, "alpha")
        _wait_new_chat(page, a_path)
        _choose_worktree(page, "fh/stale")
        sessions_gate = _hold(page, "(path, body) => path === '/api/sessions' && body !== undefined", 1)
        send(page, "worktree stale")
        _wait_gate(page, sessions_gate, 1)
        body = page.eval(f"window.__gates[{sessions_gate}].items[0].body")
        assert body.get("worktree", {}).get("branch") == "fh/stale"
        assert os.path.realpath(body["cwd"]) == os.path.realpath(a)
        _click_project_plus(page, "beta")
        _wait_new_chat(page, b_path)
        page.eval(f"window.__release({sessions_gate})")
        page.wait_for("!view.sending")
        assert page.eval("view.session") is None
        assert page.eval("view.cwd") == b_path
        assert page.eval("$('input').value") == ""
        _wait_saved_draft(page, "new:" + a_path, "worktree stale")
        assert not _saved_drafts(page).get("new:" + b_path)
        assert "fh/stale" in _git(a, "branch")
        assert not page.eval("Boolean(document.querySelector('#log .welcome .where[aria-busy]'))")

        # (b) The worktree setup-script callback only starts terminals while its own session is still open.
        _click_project_plus(page, "alpha")
        _wait_new_chat(page, a_path)
        page.eval("""(() => {
          window.__timers300 = [];
          const original = window.setTimeout;
          window.setTimeout = function (fn, delay, ...args) {
            if (delay === 300) { window.__timers300.push(() => fn(...args)); return 0; }
            return original.call(window, fn, delay, ...args);
          };
          window.__starts = [];
          window.freehandPanels.terminal.start = (...args) => {
            window.__starts.push(args);
            return Promise.resolve({ id: 'recorded-terminal', name: args[1] || '' });
          };
          return true;
        })()""")
        _choose_worktree(page, "fh/setup")
        send(page, "setup worktree")
        page.wait_for(f"{IDLE} && !view.sending && Boolean(view.session) "
                      f"&& view.cwd === {json.dumps(a_path)}")
        sid_setup = page.eval("view.session")
        info_setup = session.info(session.sessions_dir() / sid_setup)
        assert info_setup.get("worktree", {}).get("branch") == "fh/setup"
        page.wait_for("window.__timers300.length >= 1")
        page.eval("(async () => { for (const cb of window.__timers300) await cb(); return true; })()")
        starts = page.eval("window.__starts")
        assert starts == [["echo SETUP_A", "Setup A"]], f"unexpected setup script calls: {starts}"

        _click_project_plus(page, "beta")
        _wait_new_chat(page, b_path)
        assert page.eval("view.session") is None
        page.eval("window.__starts = []")
        page.eval("(async () => { for (const cb of window.__timers300) await cb(); return true; })()")
        assert page.eval("window.__starts.length") == 0, \
            "a setup script callback must not start a terminal after navigating away"
        assert page.eval("view.session") is None
        assert page.eval("view.cwd") == b_path
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd, srv)


def _saved_files(page) -> dict:
    return page.eval("JSON.parse(localStorage.getItem('freehand.draftFiles') || '{}')")


def _saved_images(page) -> dict:
    return page.eval("JSON.parse(localStorage.getItem('freehand.draftImages') || '{}')")


def _storage_snapshot(page) -> dict:
    # * pagehide flushes the delayed draft timer, as a real tab close or reload does.
    page.eval("window.dispatchEvent(new Event('pagehide'))")
    return {"drafts": _saved_drafts(page), "files": _saved_files(page), "images": _saved_images(page)}


def _wait_saved_file(page, key: str, name: str):
    page.wait_for("JSON.parse(localStorage.getItem('freehand.draftFiles') || '{}')"
                  f"[{json.dumps(key)}]?.some(f => f.name === {json.dumps(name)})")


def _assert_no_null_storage(snapshot: dict):
    for section in snapshot.values():
        assert "null" not in section, f"a provisional draft was stored under a null key: {section}"


def _attach_file(page, *paths):
    doc = page.call("DOM.getDocument")["root"]["nodeId"]
    node = page.call("DOM.querySelector", {"nodeId": doc, "selector": "#file"})["nodeId"]
    page.call("DOM.setFileInputFiles", {"nodeId": node, "files": [str(p) for p in paths]})


def _wait_attached(page, count: int = 1):
    page.wait_for(f"document.querySelectorAll('#thumbs .file').length === {count} && "
                  "!document.querySelector('#thumbs .file.reading')")


def _send_posts(page) -> int:
    return page.eval("window.__calls.filter(c => c.post && (c.path === '/api/sessions' || "
                     "c.path.endsWith('/message') || c.path.endsWith('/shell'))).length")


def _start_in_folder(page, path: str):
    page.set_viewport(1280, 900)
    page.wait_for(f"view.cwd === {json.dumps(path)} && "
                  "Boolean(document.querySelector('.welcome .where'))")


def _wait_welcome_ready(page):
    page.wait_for("Boolean(document.querySelector('.welcome .where')) && "
                  "!document.querySelector('.welcome .where').hasAttribute('aria-busy')")


def _wait_folder(page, path: str):
    page.wait_for(f"view.cwd === {json.dumps(path)} && !view.opening")


def _open_pending_folder(page, name: str, path: str) -> int:
    _install_gates(page)
    gate = _hold_state(page, path)
    _click_project_plus(page, name)
    _wait_gate(page, gate, 1)
    page.wait_for("Boolean(document.querySelector('.welcome .where[aria-busy]'))")
    return gate


def _assert_no_chat_created(srv):
    assert not srv.requests
    assert not session.sessions_dir().exists() or not any(session.sessions_dir().iterdir())


def _two_projects(tmp_path):
    a, b = tmp_path / "alpha", tmp_path / "beta"
    for folder in (a, b):
        folder.mkdir()
    a_path, b_path = str(a.resolve()), str(b.resolve())
    session.save_setting("web_projects", {"added": [a_path, b_path], "hidden": []})
    session.set_trust(b, True)
    return a, b, a_path, b_path


def test_pending_folder_edit_and_delayed_attachment_belong_to_confirmed_target(
        tmp_path, isolated_home, page):
    srv = _ok_responses(4)
    a, b, a_path, b_path = _two_projects(tmp_path)
    a_file, b_file, pending_file = (tmp_path / "a-note.txt", tmp_path / "b-note.txt",
                                    tmp_path / "pending-note.txt")
    a_file.write_text("from alpha")
    b_file.write_text("from beta")
    pending_file.write_text("while pending")
    httpd, hub = serve(a, srv.url, page)
    try:
        _start_in_folder(page, a_path)

        # * Seed both folders' drafts through the real editor and file input.
        _type(page, "draft in alpha")
        _wait_saved_draft(page, "new:" + a_path, "draft in alpha")
        _attach_file(page, a_file)
        _wait_attached(page)
        _wait_saved_file(page, "new:" + a_path, a_file.name)

        _click_project_plus(page, "beta")
        _wait_new_chat(page, b_path)
        page.wait_for("$('input').value === ''")
        _type(page, "draft in beta")
        _wait_saved_draft(page, "new:" + b_path, "draft in beta")
        _attach_file(page, b_file)
        _wait_attached(page)
        _wait_saved_file(page, "new:" + b_path, b_file.name)

        _click_project_plus(page, "alpha")
        _wait_new_chat(page, a_path)
        page.wait_for("$('input').value === 'draft in alpha'")
        _wait_attached(page)
        assert a_file.name in page.eval("document.querySelector('#thumbs .file').textContent")

        before_pending = _storage_snapshot(page)
        b_gate = _open_pending_folder(page, "beta", b_path)

        # * Provisional edits must not reach storage before the server confirms B's key.
        _type(page, " pending edit")
        provisional = "draft in alpha pending edit"
        page.wait_for(f"$('input').value === {json.dumps(provisional)}")
        page.eval("""(() => {
          window.__reads = [];
          const original = Blob.prototype.text;
          Blob.prototype.text = function () {
            return new Promise((resolve, reject) => {
              window.__reads.push({ name: this.name,
                release: () => original.call(this).then(resolve, reject) });
            });
          };
          return true;
        })()""")
        _attach_file(page, pending_file)
        page.wait_for("window.__reads.length === 1 && document.querySelectorAll('#thumbs .reading').length === 1")
        page.eval("window.__drain()")
        pending_storage = _storage_snapshot(page)
        assert pending_storage == before_pending
        _assert_no_null_storage(pending_storage)

        # * Confirming B while the read is outstanding merges the provisional edits into B.
        page.eval(f"window.__release({b_gate})")
        _wait_folder(page, b_path)
        _wait_welcome_ready(page)
        page.eval("window.__reads[0].release()")
        page.wait_for("JSON.parse(localStorage.getItem('freehand.draftFiles') || '{}')"
                      f"[{json.dumps('new:' + b_path)}]?.length === 2")
        page.wait_for("JSON.parse(localStorage.getItem('freehand.drafts') || '{}')"
                      f"[{json.dumps('new:' + b_path)}]?.includes('pending edit')")

        stored = _storage_snapshot(page)
        _assert_no_null_storage(stored)
        assert stored["drafts"]["new:" + a_path] == "draft in alpha"
        assert [f["name"] for f in stored["files"]["new:" + a_path]] == [a_file.name]
        merged = stored["drafts"]["new:" + b_path]
        assert merged.count("draft in beta") == 1
        assert merged.count(provisional) == 1
        assert sorted(f["name"] for f in stored["files"]["new:" + b_path]) == sorted(
            [b_file.name, pending_file.name])
        assert page.eval("$('input').value") == merged
        shown = page.eval("[...document.querySelectorAll('#thumbs .file')].map(n => n.textContent)")
        assert len(shown) == 2
        assert sum(b_file.name in text for text in shown) == 1
        assert sum(pending_file.name in text for text in shown) == 1

        # * Returning to A shows A's draft; B keeps the merged draft and files.
        _click_project_plus(page, "alpha")
        _wait_new_chat(page, a_path)
        page.wait_for("$('input').value === 'draft in alpha'")
        _wait_attached(page)
        assert a_file.name in page.eval("document.querySelector('#thumbs .file').textContent")
        after_a = _storage_snapshot(page)
        _assert_no_null_storage(after_a)
        assert after_a["drafts"]["new:" + a_path] == "draft in alpha"
        assert [f["name"] for f in after_a["files"]["new:" + a_path]] == [a_file.name]
        assert after_a["drafts"]["new:" + b_path] == merged
        assert sorted(f["name"] for f in after_a["files"]["new:" + b_path]) == sorted(
            [b_file.name, pending_file.name])

        _click_project_plus(page, "beta")
        _wait_new_chat(page, b_path)
        _wait_welcome_ready(page)
        assert page.eval("$('input').value") == merged
        _wait_attached(page, 2)
        final_storage = _storage_snapshot(page)
        _assert_no_null_storage(final_storage)
        assert final_storage["drafts"]["new:" + b_path].count(provisional) == 1
        assert final_storage["drafts"]["new:" + b_path].count("draft in beta") == 1
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd, srv)


def test_rejected_pending_folder_keeps_message_and_attachment_without_creating_a_chat(
        tmp_path, isolated_home, page):
    srv = _ok_responses(2)
    a, b, a_path, b_path = _two_projects(tmp_path)
    notes = tmp_path / "pending-message.txt"
    notes.write_text("attached before the folder failed")
    httpd, hub = serve(a, srv.url, page)
    try:
        _start_in_folder(page, a_path)
        before = _storage_snapshot(page)
        b_gate = _open_pending_folder(page, "beta", b_path)

        _type(page, "pending message for beta")
        _attach_file(page, notes)
        _wait_attached(page)
        _press(page, "Enter", 13)
        page.wait_for("$('input').value === ''")
        page.eval(f"window.__reject({b_gate}, 'Simulated folder failure')")
        page.wait_for("$('input').value === 'pending message for beta'")
        _wait_attached(page)
        _wait_welcome_ready(page)
        page.eval("window.__drain()")

        posts = _send_posts(page)
        assert posts == 0, "a rejected folder send must not create or send to the previous folder"
        _assert_no_chat_created(srv)
        assert notes.name in page.eval("document.querySelector('#thumbs .file').textContent")
        after = _storage_snapshot(page)
        _assert_no_null_storage(after)
        assert after == before

        # * Pressing Enter after the failure keeps the same draft and stays off the previous folder.
        page.eval("document.getElementById('input').focus()")
        _press(page, "Enter", 13)
        page.eval("window.__drain()")
        assert page.eval("$('input').value") == "pending message for beta"
        assert page.eval("document.querySelectorAll('#thumbs .file').length") == 1
        assert _send_posts(page) == 0
        assert not srv.requests
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd, srv)


@pytest.mark.parametrize("prefix, share", [("!", True), ("!!", False)])
def test_pending_shell_retry_after_rejected_folder_sends_to_target_with_share(
        tmp_path, isolated_home, page, prefix, share):
    srv = _ok_responses(2)
    a, b, a_path, b_path = _two_projects(tmp_path)
    httpd, hub = serve(a, srv.url, page)
    try:
        _start_in_folder(page, a_path)
        before = _storage_snapshot(page)
        command = f"{prefix}echo pending target"
        b_gate = _open_pending_folder(page, "beta", b_path)

        _type(page, command)
        _press(page, "Enter", 13)
        page.wait_for("$('input').value === ''")
        page.eval(f"window.__reject({b_gate}, 'Simulated folder failure')")
        page.wait_for(f"$('input').value === {json.dumps(command)}")
        _wait_welcome_ready(page)
        page.eval("window.__drain()")

        posts = _send_posts(page)
        assert posts == 0, "a shell command must wait for the folder and must not run in the previous folder"
        _assert_no_chat_created(srv)
        after = _storage_snapshot(page)
        _assert_no_null_storage(after)
        assert after == before

        # * Retrying B confirms it; the kept command runs in B with the prefix's share setting.
        retry_gate = _hold_state(page, b_path)
        _click_project_plus(page, "beta")
        _wait_gate(page, retry_gate, 1)
        assert page.eval("$('input').value") == command
        shell_gate = _hold(page, "(path, body) => String(path).endsWith('/shell') && body !== undefined", 1)
        page.eval(f"window.__release({retry_gate})")
        _wait_folder(page, b_path)
        _wait_welcome_ready(page)
        _press(page, "Enter", 13)
        _wait_gate(page, shell_gate, 1)
        item = page.eval(f"window.__gates[{shell_gate}].items[0]")
        assert item["path"].startswith("/api/sessions/") and item["path"].endswith("/shell")
        assert item["body"]["command"] == "echo pending target"
        assert item["body"]["share"] is share
        sid = item["path"].split("/")[3]
        info = session.info(session.sessions_dir() / sid)
        assert os.path.realpath(info["project"]) == os.path.realpath(b)
        assert [p.name for p in session.sessions_dir().iterdir()] == [sid]
        # * Reject at the HTTP boundary so no real command runs.
        page.eval(f"window.__reject({shell_gate}, 'Simulated shell refusal')")
        page.eval("window.__drain()")
        assert not srv.requests
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd, srv)


@pytest.mark.parametrize("prefix", ["!", "!!"])
def test_pending_shell_keeps_old_target_draft_and_does_not_replace_newer_input(
        tmp_path, isolated_home, page, prefix):
    srv = _ok_responses(2)
    a, b, a_path, b_path = _two_projects(tmp_path)
    old_file = tmp_path / f"old-target-{prefix.count('!')}.txt"
    old_file.write_text("old target attachment")
    httpd, hub = serve(a, srv.url, page)
    try:
        _start_in_folder(page, a_path)
        _click_project_plus(page, "beta")
        _wait_new_chat(page, b_path)
        page.wait_for("$('input').value === ''")
        _type(page, "saved target draft")
        _wait_saved_draft(page, "new:" + b_path, "saved target draft")
        _attach_file(page, old_file)
        _wait_attached(page)
        _wait_saved_file(page, "new:" + b_path, old_file.name)
        _click_project_plus(page, "alpha")
        _wait_new_chat(page, a_path)
        page.wait_for("$('input').value === ''")

        before = _storage_snapshot(page)
        b_gate = _open_pending_folder(page, "beta", b_path)
        _type(page, f"{prefix}echo old command")
        _press(page, "Enter", 13)
        page.wait_for("$('input').value === ''")

        # * A newer edit typed while waiting must survive the failed folder.
        _type(page, "newer draft typed while waiting")
        page.wait_for(f"$('input').value === {json.dumps('newer draft typed while waiting')}")
        page.eval(f"window.__reject({b_gate}, 'Simulated folder failure')")
        _wait_welcome_ready(page)
        page.eval("window.__drain()")

        assert page.eval("$('input').value") == "newer draft typed while waiting"
        assert _send_posts(page) == 0
        _assert_no_chat_created(srv)
        after = _storage_snapshot(page)
        _assert_no_null_storage(after)
        assert after == before
        assert after["drafts"]["new:" + b_path] == "saved target draft"
        assert [f["name"] for f in after["files"]["new:" + b_path]] == [old_file.name]
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd, srv)


def test_failed_creation_after_pending_folder_keeps_old_and_submitted_target_drafts(
        tmp_path, isolated_home, page):
    srv = _ok_responses(2)
    a, b, a_path, b_path = _two_projects(tmp_path)
    old_file, new_file = tmp_path / "old-target.txt", tmp_path / "new-pending.txt"
    old_file.write_text("old target attachment")
    new_file.write_text("submitted attachment")
    httpd, hub = serve(a, srv.url, page)
    try:
        _start_in_folder(page, a_path)
        _click_project_plus(page, "beta")
        _wait_new_chat(page, b_path)
        page.wait_for("$('input').value === ''")
        _type(page, "old beta draft")
        _wait_saved_draft(page, "new:" + b_path, "old beta draft")
        _attach_file(page, old_file)
        _wait_attached(page)
        _wait_saved_file(page, "new:" + b_path, old_file.name)
        _click_project_plus(page, "alpha")
        _wait_new_chat(page, a_path)
        page.wait_for("$('input').value === ''")

        b_gate = _open_pending_folder(page, "beta", b_path)

        _type(page, "X pending message")
        _attach_file(page, new_file)
        _wait_attached(page)
        sessions_gate = _hold(page, "(path, body) => path === '/api/sessions' && body !== undefined", 1)
        _press(page, "Enter", 13)
        page.wait_for("$('input').value === ''")
        page.eval(f"window.__release({b_gate})")
        _wait_gate(page, sessions_gate, 1)
        _wait_folder(page, b_path)
        create_body = page.eval(f"window.__gates[{sessions_gate}].items[0].body")
        assert os.path.realpath(create_body["cwd"]) == os.path.realpath(b)

        # * Creation fails after B confirmed; both the old B draft and submitted X with its new file stay in B.
        page.eval(f"window.__reject({sessions_gate}, 'Simulated creation failure')")
        page.wait_for("$('input').value.includes('X pending message') && "
                      "$('input').value.includes('old beta draft')")
        _wait_attached(page, 2)
        page.wait_for("JSON.parse(localStorage.getItem('freehand.draftFiles') || '{}')"
                      f"[{json.dumps('new:' + b_path)}]?.length === 2")
        page.eval("window.__drain()")

        stored = _storage_snapshot(page)
        _assert_no_null_storage(stored)
        text_b = stored["drafts"]["new:" + b_path]
        assert text_b.count("X pending message") == 1
        assert text_b.count("old beta draft") == 1
        assert page.eval("$('input').value") == text_b
        names = sorted(f["name"] for f in stored["files"]["new:" + b_path])
        assert names == sorted([old_file.name, new_file.name])
        shown = page.eval("[...document.querySelectorAll('#thumbs .file')].map(n => n.textContent)")
        assert len(shown) == 2
        assert sum(old_file.name in text for text in shown) == 1
        assert sum(new_file.name in text for text in shown) == 1
        assert "X pending message" not in (stored["drafts"].get("new:" + a_path) or "")
        assert not session.sessions_dir().exists() or not any(session.sessions_dir().iterdir())
        assert not srv.requests
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd, srv)
