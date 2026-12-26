"""Collapsing the prompt composer in real headless Chromium, without model calls."""
from __future__ import annotations

import json

import pytest

import browser_ui as ui
import test_web_images as images
import test_web_timeline as timeline
from fakes import FakeResponses, say
from freehand import session

page = timeline.page

MOTION = {"features": [{"name": "prefers-reduced-motion", "value": "no-preference"}]}
STILL = {"features": [{"name": "prefers-reduced-motion", "value": "reduce"}]}
FROM_BOTTOM = "(log.scrollHeight - log.scrollTop - log.clientHeight)"
OUTER = ["#latest", "#todo-progress", "#outbox", "#notice", "#session-usage", "#background-jobs"]
HIDDEN_OUTER = f"{json.dumps(OUTER)}.filter(s => !document.querySelector(s).checkVisibility())"
ONE_THUMB = ("document.querySelectorAll('#thumbs .image-thumb img').length === 1 "
             "&& document.querySelector('#thumbs img').naturalWidth > 0")
DRAFT = "\n".join(f"Draft paragraph {i:02d}: notes answering the report with enough words to wrap across lines."
                  for i in range(20))


@pytest.fixture(autouse=True)
def _offline_model_catalog(monkeypatch):
    monkeypatch.setattr("freehand.model_catalog._fetch_models", lambda cfg: [])


@pytest.fixture(autouse=True)
def model_server(page, tmp_path):
    """Open a session on a local scripted model server so a stray send never leaves the machine."""
    srv = FakeResponses([[say("Local fake reply.")]])
    session.save_setting("api_base", srv.url)
    session.set_trust(tmp_path, True)
    try:
        open_session(page, page.eval("api('/api/sessions', {}).then((made) => made.id)"))
        yield srv
    finally:
        srv.close()


def open_session(page, sid):
    page.eval(f"openSession({json.dumps(sid)}).then(() => true)")
    page.wait_for(f"view.session === {json.dumps(sid)} && view.loadingSession === null "
                  "&& view.stream && view.stream.readyState === EventSource.OPEN")


def toggle(page, expanded):
    ui.click(page, "#composer-toggle")
    flag = str(expanded).lower()
    assert page.eval(f"$('composer-toggle').getAttribute('aria-expanded') === '{flag}'")
    assert page.eval(f"$('input').checkVisibility() === {flag} && $('input-wrap').checkVisibility() === {flag}")


def is_open(page):
    return page.eval("$('composer-toggle').getAttribute('aria-expanded') === 'true' && $('input').checkVisibility()")


def frames(page):
    page.eval("new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => requestAnimationFrame(r))))")


def scroll_from_bottom(page, offset):
    page.eval(f"log.scrollTop = log.scrollHeight - log.clientHeight - {offset}; true")
    page.wait_for(f"Math.abs({FROM_BOTTOM} - {offset}) <= 2", timeout=5)
    frames(page)


def save_anchor(page):
    page.eval("(() => { const b = log.getBoundingClientRect(), n = [...log.children]"
              ".find(x => x.getBoundingClientRect().bottom > b.top + 32) || log.lastElementChild;"
              " window.__a = { n, rel: n.getBoundingClientRect().top - b.top, top: log.scrollTop }; })()")


def assert_anchor(page):
    drift = page.eval("(() => { const a = window.__a, top = log.getBoundingClientRect().top;"
                      " return [Math.abs(log.scrollTop - a.top),"
                      " Math.abs(a.n.getBoundingClientRect().top - top - a.rel)]; })()")
    assert max(drift) <= 4, drift


def test_collapse_preserves_draft_selection_undo_images_and_feed_height(page):
    page.set_viewport(1280, 860)
    timeline.draw(page, timeline.history(8))
    page.wait_for("!log.classList.contains('arriving')")
    assert is_open(page)
    ui.click(page, "#input")
    ui.key(page, "/")
    page.wait_for("$('popup').checkVisibility() && $('popup').children.length > 0")
    toggle(page, False)
    assert page.eval("!$('popup').checkVisibility() && !$('composer-shortcuts').checkVisibility()")
    assert page.eval("$('input-wrap').getBoundingClientRect().height === 0")
    toggle(page, True)

    images.attach_images(page, [(960, 540, "report-a.png"), (600, 800, "chart-b.png"), (400, 400, "icon-c.png")])
    page.eval(f"setInput({json.dumps(DRAFT)})")
    ui.key(page, "x")
    frames(page)
    page.eval("input.setSelectionRange(40, 95)")
    input_h = page.eval("input.getBoundingClientRect().height")
    composer_h, log_h = page.eval("[$('composer').getBoundingClientRect().height, log.getBoundingClientRect().height]")
    label = page.eval("$('composer-toggle').getAttribute('aria-label')")
    assert input_h >= 220 and page.eval("input.selectionStart === 40 && input.selectionEnd === 95")

    toggle(page, False)
    assert page.eval("$('composer').getBoundingClientRect().height") < composer_h * 0.45
    assert page.eval("log.getBoundingClientRect().height") > log_h + 150
    collapsed_label = page.eval("$('composer-toggle').getAttribute('aria-label')")
    assert collapsed_label and collapsed_label != label
    assert page.eval("!$('thumbs').checkVisibility() && document.querySelectorAll('#thumbs .image-thumb').length === 3")
    assert page.eval("(() => { const ys = [...$('composer').querySelectorAll('.bar > button')]"
                     ".filter(n => n.checkVisibility()).map(n => Math.round(n.getBoundingClientRect().bottom));"
                     " return ys.length > 1 && Math.max(...ys) - Math.min(...ys) <= 2; })()")
    ui.review_screenshots(page, "composer-collapsed-draft")

    toggle(page, True)
    assert page.eval("input.value") == DRAFT + "x"
    assert page.eval("input.selectionStart === 40 && input.selectionEnd === 95 && document.activeElement === input")
    assert abs(page.eval("input.getBoundingClientRect().height") - input_h) <= 2
    assert abs(page.eval("$('composer').getBoundingClientRect().height") - composer_h) <= 4
    assert page.eval("$('composer-toggle').getAttribute('aria-label')") == label
    assert page.eval("[...$('thumbs').querySelectorAll('img')]"
                     ".filter(i => i.checkVisibility() && i.complete && i.naturalWidth > 0).length") == 3
    ui.review_screenshots(page, "composer-expanded-draft")
    # * Ctrl+Z proves the browser editing stack survived hiding and re-showing the textarea.
    ui.key(page, "z", modifiers=2)
    assert page.eval("input.value") == DRAFT


def test_collapsed_draft_cannot_send_stop_and_outer_elements_survive(page, model_server):
    page.set_viewport(1280, 860)
    page.eval("(() => { window.__sent = []; const realFetch = window.fetch.bind(window);"
              " window.fetch = (u, o = {}) => { window.__sent.push(String(u)); return realFetch(u, o); }; })()")
    sent_msgs = "window.__sent.filter(u => u.endsWith('/message')).length"
    # * Busy with an empty input: Stop stays visible and clickable in the collapsed bar.
    page.eval("setState({ ...view.state, busy: true, steer: true, stopping: false })")
    assert page.eval("$('send').checkVisibility() && !$('send').disabled")
    toggle(page, False)
    assert page.eval("$('send').checkVisibility() && !$('send').disabled"
                     " && $('send').getBoundingClientRect().width > 0")
    ui.click(page, "#send")
    page.wait_for("window.__sent.some(u => u.includes('/interrupt'))")
    assert page.eval(sent_msgs) == 0 and model_server.requests == [] and not is_open(page)
    page.eval("setState({ ...view.state, busy: false, stopping: false })")
    toggle(page, True)

    timeline.draw(page, timeline.history(20))
    job = {"job_id": "bjob_0123456789abcdef0123456789abcdef", "parent_turn": 1, "parent_call_id": "call_bg_1",
           "background": True, "state": "running", "revision": 1, "route": "fake-model",
           "args": {"description": "Review"}}
    page.eval(f"""setState({{
        ...view.state, busy: false,
        todos: [{{ id: 't1', title: 'Review the plan', status: 'in_progress' }}],
        queued_messages: [{{ id: 'q1', text: 'Queued follow-up', mode: 'queue', images: [] }}],
      }});
      show({{ type: 'tool_start', name: 'subagent', call_id: 'call_bg_1', parent_turn: 1,
              args: {{ description: 'Background review', prompt: 'Review' }}, jobs: [{json.dumps(job)}] }});
      notice('Attachment read finished'); log.scrollTop = 0; true""")
    page.wait_for("$('latest').checkVisibility()")
    assert page.eval(HIDDEN_OUTER) == []

    page.eval(f"setInput({json.dumps(DRAFT)})")
    images.attach_images(page, [(320, 200, "draft-attachment.png")])
    toggle(page, False)
    assert page.eval("!$('send').checkVisibility() && $('send').disabled"
                     " && $('send').getBoundingClientRect().width === 0"
                     " && $('send').getBoundingClientRect().height === 0"), "send must have no geometry"

    # * Public form submission and keyboard activation must neither steer nor queue while collapsed.
    page.eval("$('composer').requestSubmit(); true")
    ui.key(page, "Enter")  # * Focus is on the toggle after clicking it: Enter activates the toggle, not send.
    assert is_open(page)
    toggle(page, False)
    page.eval("document.activeElement.blur(); true")
    ui.key(page, "Enter")
    ui.key(page, "Enter", modifiers=2)
    page.eval("api('/api/sessions/' + view.session).then(() => true)")  # * Event-loop yield without a sleep.
    assert page.eval(sent_msgs) == 0 and model_server.requests == []
    assert page.eval("input.value") == DRAFT and not is_open(page)
    assert page.eval(HIDDEN_OUTER) == []


def test_typing_drop_and_returned_draft_expand_before_landing(page):
    page.set_viewport(1280, 860)
    assert is_open(page)
    toggle(page, False)
    assert page.eval("document.activeElement === $('composer-toggle')")
    ui.key(page, "Q")
    assert is_open(page) and page.eval("document.activeElement === input && input.value === 'Q'"
                                      " && input.selectionStart === 1")
    toggle(page, False)
    page.eval("document.activeElement.blur()")
    ui.key(page, "Z")
    assert is_open(page) and page.eval("input.value") == "QZ"

    toggle(page, False)
    dropped = page.eval("""(async () => {
      const canvas = document.createElement('canvas');
      canvas.width = 64; canvas.height = 40;
      canvas.getContext('2d').fillRect(0, 0, 64, 40);
      const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/png'));
      const transfer = new DataTransfer();
      transfer.items.add(new File([blob], 'dropped-shot.png', { type: 'image/png' }));
      const event = new DragEvent('drop', { dataTransfer: transfer, bubbles: true, cancelable: true });
      log.dispatchEvent(event);
      return event.defaultPrevented;
    })()""")
    assert dropped, "window drop handler must accept the file drop"
    page.wait_for(f"$('input').checkVisibility() && {ONE_THUMB}")
    assert is_open(page) and page.eval("document.activeElement === input && input.value === 'QZ'"
                                      " && $('thumbs').checkVisibility()")

    toggle(page, False)
    page.eval("show({ type: 'returned', texts: ['Unsent follow-up'], images: [] }); true")
    assert is_open(page) and page.eval("document.activeElement === input")
    returned = page.eval("input.value")
    assert "Unsent follow-up" in returned and "QZ" in returned


def test_clamped_collapse_preserves_reading_and_latest_restores_bottom_with_motion(page):
    page.set_viewport(1280, 800)
    page.call("Emulation.setEmulatedMedia", MOTION)
    timeline.draw(page, timeline.history(40))
    page.wait_for("!log.classList.contains('arriving') && log.scrollHeight > log.clientHeight * 3")
    page.eval(f"setInput({json.dumps(DRAFT)})")
    ui.key(page, "x")  # * A real input event runs auto-grow after setInput.
    frames(page)
    assert page.eval("input.getBoundingClientRect().height >= 240")

    # * R1: 150px from the bottom, collapsing grows the log enough to clamp scrollTop to the physical bottom.
    for offset in (0, 150):
        scroll_from_bottom(page, offset)
    page.wait_for("$('latest').checkVisibility()")
    top_before, log_client = page.eval("[log.scrollTop, log.clientHeight]")
    save_anchor(page)
    toggle(page, False)
    page.wait_for(f"{FROM_BOTTOM} < 2", timeout=5)
    assert page.eval("log.clientHeight") > log_client + 120 and page.eval("log.scrollTop") < top_before - 20

    # * Without clicking Back to latest, expanding restores the reading position rather than staying at bottom.
    toggle(page, True)
    frames(page)
    assert_anchor(page)
    assert page.eval("$('latest').checkVisibility()")

    # * Reading far above the bottom also survives collapse and expand unchanged.
    scroll_from_bottom(page, 1400)
    save_anchor(page)
    for state in (False, True):
        toggle(page, state)
    frames(page)
    assert_anchor(page)
    assert page.eval(f"{FROM_BOTTOM} > 1200 && $('latest').checkVisibility()")

    # * R2: at the collapsed physical clamp, an explicit Latest click overrides the saved reading place.
    for offset in (0, 150):
        scroll_from_bottom(page, offset)
    page.wait_for("$('latest').checkVisibility()")
    top_r2 = page.eval("log.scrollTop")
    toggle(page, False)
    page.wait_for(f"{FROM_BOTTOM} < 2", timeout=5)
    assert page.eval(f"$('latest').checkVisibility() && log.scrollTop < {top_r2}")
    ui.click(page, "#latest")
    assert page.eval(f"{FROM_BOTTOM} < 2 && !$('latest').checkVisibility()")
    toggle(page, True)
    frames(page)
    assert page.eval(f"{FROM_BOTTOM} < 2 && log.scrollTop > {top_r2 + 50} && !$('latest').checkVisibility()")

    # * Reduced motion keeps the reading place on collapse/expand and makes a real-distance Latest jump at once.
    page.call("Emulation.setEmulatedMedia", STILL)
    scroll_from_bottom(page, 150)
    save_anchor(page)
    toggle(page, False)
    page.wait_for(f"{FROM_BOTTOM} < 2", timeout=5)
    toggle(page, True)
    frames(page)
    assert_anchor(page)
    scroll_from_bottom(page, 600)
    page.wait_for("$('latest').checkVisibility()")
    ui.click(page, "#latest")
    assert page.eval(f"{FROM_BOTTOM} < 2 && !$('latest').checkVisibility()")


def test_navigation_reopens_with_draft_and_narrow_localized_toggle(page):
    page.set_viewport(1280, 860)
    sid_a = page.eval("view.session")
    draft_a = "Draft for conversation A\nSecond line kept while collapsed"
    draft_b = "Draft for conversation B"
    page.eval(f"setInput({json.dumps(draft_a)})")
    images.attach_images(page, [(320, 200, "draft-a.png")])
    sid_b = page.eval("api('/api/sessions', {}).then((made) => made.id)")
    open_session(page, sid_b)
    page.eval(f"setInput({json.dumps(draft_b)})")
    toggle(page, False)

    open_session(page, sid_a)
    page.wait_for(f"input.value === {json.dumps(draft_a)}")
    page.wait_for(ONE_THUMB)
    assert is_open(page) and page.eval("$('thumbs').checkVisibility()")

    open_session(page, sid_b)
    page.wait_for(f"input.value === {json.dumps(draft_b)}")
    assert is_open(page)
    toggle(page, False)
    ui.click(page, "#new")
    page.wait_for("Boolean(document.querySelector('#log .welcome'))")
    assert is_open(page)

    # * Reload starts open: collapsed is a transient state of the current view, not a stored preference.
    open_session(page, sid_a)
    toggle(page, False)
    page.call("Page.reload")
    page.wait_for("typeof view !== 'undefined' && Boolean(view.overview) "
                  "&& document.querySelector('#composer-toggle') !== null "
                  "&& view.loadingSession === null && view.stream && view.stream.readyState === EventSource.OPEN")
    assert is_open(page)

    open_session(page, sid_a)
    toggle(page, False)
    for width in (360, 320):
        page.set_viewport(width, 640)
        assert page.eval("$('composer-toggle').checkVisibility() && !$('input').checkVisibility()")
        fits = page.eval("""(() => {
          const t = $('composer-toggle').getBoundingClientRect(), c = $('composer').getBoundingClientRect();
          return t.left >= 0 && t.right <= innerWidth && t.left >= c.left - 1 && t.right <= c.right + 1
            && t.width > 0 && $('composer').querySelector('.bar').getBoundingClientRect().height < 60
            && document.documentElement.scrollWidth <= innerWidth;
        })()""")
        assert fits, width
        label = page.eval("$('composer-toggle').getAttribute('aria-label')")
        assert label
        ui.review_screenshots(page, f"composer-collapsed-narrow-{width}")

    page.eval("freehandLanguage('zh')")
    zh_label = page.eval("$('composer-toggle').getAttribute('aria-label')")
    assert zh_label and zh_label != label and page.eval("$('composer-toggle').title") == zh_label
    assert not is_open(page)
    toggle(page, True)
