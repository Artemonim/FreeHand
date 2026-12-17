"""The desktop notice's own page (desktop/notice.html) in Chrome, with its bridge to the app stubbed."""
import json
import os
import re
import urllib.parse
from pathlib import Path

import pytest

import test_web_e2e as e2e

NOTICE = (Path(__file__).parent.parent / "desktop" / "notice.html").resolve()
SOUNDS = (Path(__file__).parent.parent / "desktop" / "sounds").resolve()
BRIDGE = """window.__calls = [];
window.freehandNotice = {
  onNotice: (fn) => { window.__notice = fn; }, onClear: (fn) => { window.__clear = fn; },
  resize: (h) => __calls.push(["resize", h]), pointer: (over) => __calls.push(["pointer", over]),
  open: (id) => __calls.push(["open", id]) };"""
SOUND_STUB = """window.__now = 10000;
Date.now = () => window.__now;
window.__audios = []; window.__attempts = 0; window.__contexts = 0; window.__osc = []; window.__starts = [];
window.__playMode = "resolve"; window.__rejections = [];
window.addEventListener("unhandledrejection", (event) => {
  __rejections.push(String(event.reason)); event.preventDefault();
});
window.Audio = class {
  constructor(src) {
    __attempts++;
    if (window.__playMode === "throw") throw new Error("no audio device");
    this.src = String(src); this.paused = true; this.plays = 0; this.pauses = 0;
    __audios.push(this);
  }
  play() {
    this.plays++; this.paused = false;
    if (window.__playMode === "reject") return Promise.reject(new Error("autoplay blocked"));
    if (window.__playMode === "manual") {
      return new Promise((resolve, reject) => { this.resolve = resolve; this.reject = reject; });
    }
    return Promise.resolve();
  }
  pause() { this.pauses++; this.paused = true; }
};
window.AudioContext = class {
  constructor() { __contexts++; this.state = "running"; this.currentTime = 0; this.destination = {}; }
  resume() { return Promise.resolve(); }
  createOscillator() {
    const osc = { type: "", frequency: { value: 0, setValueAtTime(v) { this.value = v; },
      exponentialRampToValueAtTime() {} }, connect(to) { return to; },
      start(at) { __starts.push([this.frequency.value, at ?? 0, this.type]); }, stop() {} };
    __osc.push(osc); return osc;
  }
  createGain() {
    return { gain: { value: 0, setValueAtTime() {}, exponentialRampToValueAtTime() {} },
      connect(to) { return to; } };
  }
  createBiquadFilter() { return { type: "", frequency: { value: 0 }, connect(to) { return to; } }; }
};"""
LONG = "把这些论文都下载下来，然后翻译成中文，保持它们原有的 PDF 排版，再把图表里的文字也一起翻译好"


@pytest.fixture()
def notice(chrome_binary):
    page = e2e.CDPPage(chrome_binary)
    try:
        page.call("Page.addScriptToEvaluateOnNewDocument", {"source": BRIDGE})
        page.call("Emulation.setDeviceMetricsOverride", {   # the notice window's size (desktop/notice.js)
            "width": 384, "height": 320, "deviceScaleFactor": 1, "mobile": False})
        page.call("Page.navigate", {"url": NOTICE.as_uri()})
        page.wait_for("document.readyState === 'complete' && Boolean(window.__notice)")
        yield page
    finally:
        page.close()


def show(page, **note):
    note = {"title": "Fix the build", "body": "The model is done.", "id": "s1", "ok": True, "dark": False,
            "lang": "zh-CN", "sound": False, **note}
    page.eval(f"__notice({json.dumps(note)})")
    page.wait_for("document.querySelector('.card') "
                  "&& getComputedStyle(document.querySelector('.card')).opacity === '1'")


def test_a_long_title_is_cut_short_and_the_card_stays_inside_the_window(notice):
    show(notice, title=LONG)
    card = notice.eval("(() => { const r = document.querySelector('.card').getBoundingClientRect(); "
                       "return [r.left, r.right, r.bottom, innerWidth, innerHeight]; })()")
    left, right, bottom, width, height = card
    assert 0 <= left and right <= width - 8, card                # its shadow fits too
    assert bottom <= height
    assert notice.eval("(() => { const t = document.querySelector('.title'); "
                       "return t.scrollWidth > t.clientWidth; })()"), "the title ends in …"
    assert notice.eval("document.querySelector('.when').getBoundingClientRect().right") <= right
    assert notice.eval("document.querySelector('.status').textContent") == "回复已完成"


def test_the_window_hears_whether_cards_are_there_and_where_the_pointer_is(notice):
    show(notice)
    assert notice.eval("__calls.filter(c => c[0] === 'resize').at(-1)") == ["resize", 1]
    notice.eval("document.querySelector('.title').dispatchEvent(new MouseEvent('mousemove', {bubbles: true}))")
    assert notice.eval("__calls.at(-1)") == ["pointer", True], "over a card, the pointer is the notice's"
    notice.eval("document.getElementById('stack').dispatchEvent(new MouseEvent('mousemove', {bubbles: true}))")
    assert notice.eval("__calls.at(-1)") == ["pointer", False], "elsewhere it passes through"
    notice.eval("document.querySelector('.card').click()")
    assert ["open", "s1"] in notice.eval("__calls")
    notice.wait_for("!document.querySelector('.slot')")
    notice.wait_for("__calls.at(-1)[0] === 'resize' && __calls.at(-1)[1] === 0")   # once painted empty


def test_three_cards_at_most_and_clearing_removes_them(notice):
    for i in range(4):
        show(notice, id=f"s{i}", title=f"Session {i}")
    notice.wait_for("document.querySelectorAll('.slot:not(.gone)').length === 3")
    assert notice.eval("document.querySelector('.slot:not(.gone) .title').textContent") == "Session 3"
    stack_bottom = notice.eval("document.querySelector('.slot:last-child').getBoundingClientRect().bottom")
    assert stack_bottom <= 320, "three cards fit the window"
    notice.eval("__clear()")
    notice.wait_for("!document.querySelector('.slot')")


def test_the_cards_never_scroll_sideways(notice):
    show(notice, title=LONG)
    notice.eval("document.querySelector('.card').style.width = '900px'")   # whatever might widen it one day
    notice.eval("document.querySelector('.close').focus(); document.querySelector('.close').scrollIntoView()")
    assert notice.eval("[document.scrollingElement.scrollLeft, document.body.scrollLeft, scrollX]") == [0, 0, 0]
    assert notice.eval("document.querySelector('.icon').getBoundingClientRect().left") > 0, "the icon stays in sight"


@pytest.fixture()
def sound_page(chrome_binary):
    page = e2e.CDPPage(chrome_binary)
    try:
        page.call("Page.addScriptToEvaluateOnNewDocument", {"source": BRIDGE})
        page.call("Page.addScriptToEvaluateOnNewDocument", {"source": SOUND_STUB})
        page.call("Emulation.setDeviceMetricsOverride", {
            "width": 384, "height": 320, "deviceScaleFactor": 1, "mobile": False})
        page.call("Page.navigate", {"url": NOTICE.as_uri()})
        page.wait_for("document.readyState === 'complete' && Boolean(window.__notice)")
        yield page
    finally:
        page.close()


def show_sound(page, **note):
    note = {"title": "Fix the build", "body": "The model is done.", "id": "s1", "ok": True, "dark": False,
            "lang": "zh-CN", **note}
    page.eval(f"__notice({json.dumps(note)})")
    page.wait_for("document.querySelector('.card') "
                  "&& getComputedStyle(document.querySelector('.card')).opacity === '1'")


def resolved_audio(page):
    href = page.eval("new URL(__audios[0].src, location.href).href")
    parsed = urllib.parse.urlparse(href)
    assert parsed.scheme == "file"
    path = urllib.parse.unquote(parsed.path)
    if os.name == "nt" and re.match(r"^/[A-Za-z]:/", path):
        path = path[1:]
    return Path(path).resolve()


def expected_chime(page, ok):
    return page.eval("(() => { __starts.length = 0; __osc.length = 0; __contexts = 0;"
                     " chime(new AudioContext(), " + json.dumps(ok) + ");"
                     " const expected = __starts.slice();"
                     " __starts.length = 0; __osc.length = 0; __contexts = 0; return expected; })()")


@pytest.mark.parametrize(("ok", "name"), [(True, "done.wav"), (False, "question.wav")])
def test_notice_plays_done_or_question_recording_for_outcome(sound_page, ok, name):
    show_sound(sound_page, ok=ok)
    sound_page.wait_for("__audios.length === 1 && __audios[0].plays === 1")
    assert resolved_audio(sound_page) == (SOUNDS / name).resolve()
    state = sound_page.eval("(async () => { await Promise.resolve(); "
                            "return [__audios.length, __audios[0].plays, __contexts, __osc.length]; })()")
    assert state == [1, 1, 0, 0]
    sound_page.eval("document.querySelector('.card').click()")
    assert ["open", "s1"] in sound_page.eval("__calls")


@pytest.mark.parametrize("mode", ["reject", "throw"])
@pytest.mark.parametrize("ok", [True, False])
def test_notice_falls_back_once_to_synthesized_chime_on_audio_failure(sound_page, mode, ok):
    expected = expected_chime(sound_page, ok)
    sound_page.eval(f"window.__playMode = {json.dumps(mode)}")
    show_sound(sound_page, id=f"s-{mode}-{ok}", ok=ok)
    sound_page.wait_for("__contexts === 1 && __starts.length > 0")
    state = sound_page.eval("(async () => { await new Promise(r => setTimeout(r, 0)); "
                            "return [__attempts, __audios.length, __audios[0] ? __audios[0].plays : 0, "
                            "__contexts, __starts.slice(), __rejections.length, "
                            "document.querySelectorAll('.card').length]; })()")
    attempts, audios, plays, contexts, starts, rejections, cards = state
    assert attempts == 1 and contexts == 1 and rejections == 0 and cards == 1
    assert starts == expected, "exactly one chime must be scheduled"
    if mode == "reject":
        assert audios == 1 and plays == 1
    else:
        assert audios == 0 and plays == 0
    assert not sound_page.exceptions, sound_page.exceptions
    sound_page.eval("document.querySelector('.card').click()")
    assert ["open", f"s-{mode}-{ok}"] in sound_page.eval("__calls")


def test_notice_fallback_chime_tone_distinguishes_failure_from_success(sound_page):
    sound_page.eval("window.__playMode = 'reject'")
    show_sound(sound_page, id="ok-chime", ok=True)
    sound_page.wait_for("__contexts === 1 && __starts.length > 0")
    success_min = sound_page.eval("Math.min(...__starts.map(s => s[0]))")
    assert success_min > 0
    sound_page.eval("window.__now += 500; __starts.length = 0")
    show_sound(sound_page, id="bad-chime", ok=False)
    sound_page.wait_for("__starts.length > 0")
    failure_min = sound_page.eval("Math.min(...__starts.map(s => s[0]))")
    assert failure_min < success_min
    assert sound_page.eval("__contexts") == 1


def test_notice_respects_sound_opt_out(sound_page):
    show_sound(sound_page, sound=False)
    state = sound_page.eval("(async () => { await new Promise(r => setTimeout(r, 0)); "
                            "return [__attempts, __audios.length, __contexts, __osc.length]; })()")
    assert state == [0, 0, 0, 0]
    sound_page.eval("document.querySelector('.card').click()")
    assert ["open", "s1"] in sound_page.eval("__calls")


def test_notice_debounces_and_ignores_stale_play_rejections(sound_page):
    show_sound(sound_page, id="a")
    sound_page.wait_for("__audios.length === 1 && __audios[0].plays === 1")
    sound_page.eval("window.__now = 10100")
    show_sound(sound_page, id="b")
    state = sound_page.eval("(async () => { await new Promise(r => setTimeout(r, 0)); "
                            "return [__audios.length, __audios[0].plays]; })()")
    assert state == [1, 1], "a second notice within 100 ms must not overlap"
    sound_page.eval("window.__now = 10399")
    show_sound(sound_page, id="b2")
    state = sound_page.eval("(async () => { await new Promise(r => setTimeout(r, 0)); "
                            "return [__audios.length, __audios[0].plays]; })()")
    assert state == [1, 1], "399 ms after the last sound must still be debounced"
    sound_page.eval("window.__now = 10400")
    show_sound(sound_page, id="c")
    sound_page.wait_for("__audios.length === 2 && __audios[1].plays === 1")
    assert sound_page.eval("__audios[0].pauses") >= 1

    sound_page.eval("window.__playMode = 'manual'; window.__now = 11000")
    show_sound(sound_page, id="d")
    sound_page.wait_for("__audios.length === 3 && __audios[2].plays === 1")
    sound_page.eval("window.__now = 11500")
    show_sound(sound_page, id="e")
    sound_page.wait_for("__audios.length === 4 && __audios[3].plays === 1")
    sound_page.eval("__audios[2].reject(new Error('replaced'))")
    state = sound_page.eval("(async () => { await new Promise(r => setTimeout(r, 0)); "
                            "return [__contexts, __osc.length, __rejections.length]; })()")
    assert state == [0, 0, 0], "a replaced recording's rejection must not trigger a fallback"
    sound_page.eval("__audios[3].resolve()")
    state = sound_page.eval("(async () => { await new Promise(r => setTimeout(r, 0)); "
                            "return [__contexts, __osc.length, __rejections.length]; })()")
    assert state == [0, 0, 0]
    assert not sound_page.exceptions, sound_page.exceptions


def test_notice_page_can_load_both_recordings_from_file_under_csp(notice):
    probe = """(src) => new Promise((resolve) => {
      const audio = new Audio(src), events = [];
      let done = false;
      const finish = (ok) => { if (done) return; done = true;
        resolve({ok, events, duration: audio.duration, error: audio.error && audio.error.code}); };
      audio.addEventListener('loadedmetadata', () => events.push('loadedmetadata'));
      audio.addEventListener('canplaythrough', () => events.push('canplaythrough'));
      audio.addEventListener('error', () => { events.push('error'); finish(false); });
      audio.addEventListener('loadedmetadata', () => {
        if (Number.isFinite(audio.duration) && audio.duration > 0) finish(true);
      });
      audio.addEventListener('canplaythrough', () => {
        if (Number.isFinite(audio.duration) && audio.duration > 0) finish(true);
      });
      audio.load();
      setTimeout(() => { events.push('timeout'); finish(false); }, 10000);
    })"""
    for name in ("done.wav", "question.wav"):
        result = notice.eval(f"({probe})({json.dumps('sounds/' + name)})")
        assert result["ok"], f"{name}: {result}"
        assert "loadedmetadata" in result["events"] or "canplaythrough" in result["events"], result
        assert "error" not in result["events"] and "timeout" not in result["events"]
        assert result["duration"] > 0
