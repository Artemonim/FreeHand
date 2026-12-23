"""Chat scroll anchoring at turn end in real headless Chromium, without model calls.

Every position is measured through real DOM geometry (caretRangeFromPoint, createRange, getBoundingClientRect),
real animations (document.getAnimations), real frame callbacks and real mutations. Internal fold-anchor helpers
are never invoked directly and Element.prototype.animate is never stubbed.
"""
from __future__ import annotations

import json
import threading

import pytest

import test_web_e2e as e2e
import test_web_feel as feel
import test_web_timeline as timeline
from fakes import FakeResponses, call, say

page = timeline.page

MOTION = feel.MOTION
STILL = feel.STILL
MEDIA_PARAMS = pytest.mark.parametrize("media", [MOTION, STILL], ids=["motion", "still"])
PX_TOLERANCE = 2.0

HELPERS_JS = r"""
(() => {
  if (window.__scrollTest) return true;
  const st = {
    raf(n = 1) {
      return new Promise((resolve) => {
        const step = () => (--n <= 0 ? resolve(true) : requestAnimationFrame(step));
        requestAnimationFrame(step);
      });
    },
    delay(ms) { return new Promise((resolve) => setTimeout(resolve, ms)); },
    runningAnims(selector = ".say, .you, .note") {
      const found = [];
      for (const a of document.getAnimations()) {
        if (a.playState !== "running" || !a.effect || !a.effect.target) continue;
        const t = a.effect.target;
        if (t instanceof Element && (t.matches(selector) || t.closest(selector))) {
          found.push(a.animationName || a.transitionProperty || "animation");
        }
      }
      return found;
    },
    motionAnims(selector = ".say, .you, .note, .transport-warning") {
      const found = [];
      for (const a of document.getAnimations()) {
        if (a.playState !== "running" || !a.effect || !a.effect.target) continue;
        const t = a.effect.target;
        if (!(t instanceof Element) || !(t.matches(selector) || t.closest(selector))) continue;
        let props = [];
        try {
          props = a.effect.getKeyframes().flatMap((k) =>
            Object.keys(k).filter((p) => !["offset", "easing", "composite"].includes(p)));
        } catch (e) { props = ["transform", "opacity"]; }
        if (props.some((p) => p === "transform" || p === "opacity")) {
          found.push(a.animationName || a.transitionProperty || "transform/opacity");
        }
      }
      return found;
    },
    proseNodes(root) {
      const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
      const out = [];
      for (let n = walker.nextNode(); n; n = walker.nextNode()) {
        if (!n.parentElement.closest(".copy-all, .foot, .code-bar, .file-more")) out.push(n);
      }
      return out;
    },
    proseOffsetOf(say, node, at) {
      let total = 0;
      for (const n of st.proseNodes(say)) {
        if (n === node) return total + at;
        total += n.length;
      }
      return null;
    },
    nodeAtProseOffset(root, offset) {
      let local = offset;
      for (const n of st.proseNodes(root)) {
        if (local >= 0 && local < n.length) return { node: n, at: local };
        local -= n.length;
      }
      return null;
    },
    charPos(node, offset) {
      const range = document.createRange();
      const at = Math.min(offset, Math.max(0, node.length - 1));
      range.setStart(node, at);
      range.setEnd(node, at + 1);
      const r = range.getBoundingClientRect();
      return { top: r.top, bottom: r.bottom, height: r.height };
    },
    readingPoint(yOffset = 32) {
      const b = log.getBoundingClientRect();
      const x = Math.min(b.right - 28, b.left + Math.max(50, b.width * 0.4));
      return { x, y: b.top + yOffset, bounds: b };
    },
    anchorAtPoint(yOffset = 32) {
      const { x, y, bounds } = st.readingPoint(yOffset);
      const r = document.caretRangeFromPoint(x, y);
      if (!r || r.startContainer.nodeType !== Node.TEXT_NODE || !log.contains(r.startContainer)) return null;
      const node = r.startContainer;
      const at = Math.min(r.startOffset, node.length - 1);
      const pos = st.charPos(node, at);
      const say = node.parentElement.closest(".say");
      const topOwner = [...log.children].find((n) => n.contains(node)) || null;
      window.__anchor = {
        node, offset: at, savedTop: pos.top, say,
        proseOffset: say ? st.proseOffsetOf(say, node, at) : null,
        owner: topOwner, ownerTop: topOwner ? topOwner.getBoundingClientRect().top : null,
        logTopAtCapture: bounds.top,
      };
      return {
        top: pos.top, height: pos.height, offset: at,
        sayTag: node.parentElement.tagName, inSay: Boolean(say), inOwner: Boolean(topOwner),
      };
    },
    measureAnchor() {
      const a = window.__anchor;
      const b = log.getBoundingClientRect();
      let pos = null, mode = "node";
      if (a.node.isConnected && a.node.nodeType === Node.TEXT_NODE && a.node.length > 0) {
        pos = st.charPos(a.node, a.offset);
      } else if (a.say && a.say.isConnected && a.proseOffset !== null) {
        mode = "prose";
        const found = st.nodeAtProseOffset(a.say, a.proseOffset);
        if (found) pos = st.charPos(found.node, found.at);
      }
      if (!pos) return { connected: a.node.isConnected, top: null, height: 0, delta: null,
                         inViewport: false, mode, scrollTop: log.scrollTop };
      return {
        connected: a.node.isConnected, top: pos.top, height: pos.height,
        delta: pos.top - a.savedTop,
        inViewport: pos.height > 0 && pos.bottom > b.top && pos.top < b.bottom,
        mode, scrollTop: log.scrollTop,
      };
    },
    async anchorInElement(targetEl, yOffset = 32) {
      const walker = document.createTreeWalker(targetEl, NodeFilter.SHOW_TEXT);
      const texts = [];
      for (let n = walker.nextNode(); n; n = walker.nextNode()) {
        if (n.length > 0 && !n.parentElement.closest(".copy-all, .foot, .acts")) texts.push(n);
      }
      for (const candidate of texts) {
        for (const frac of [0.3, 0.6]) {
          const at0 = Math.min(Math.floor(candidate.length * frac), candidate.length - 1);
          const pos = st.charPos(candidate, at0);
          if (!pos.height) continue;
          const desired = log.scrollTop + (pos.top + pos.height / 2)
            - (log.getBoundingClientRect().top + yOffset);
          log.scrollTop = desired + 12;
          await st.raf(2);
          log.scrollTop = desired;
          await st.raf(3);
          const info = st.anchorAtPoint(yOffset);
          if (info && targetEl.contains(window.__anchor.node)) {
            return {
              ...info, inTarget: true,
              ownerIsTarget: window.__anchor.owner === targetEl,
              stuck: view.stuck, near: nearBottom(), fromBottom: fromBottom(),
              scrollTop: log.scrollTop, logTop: log.getBoundingClientRect().top,
              latestHidden: document.getElementById("latest").hidden,
            };
          }
        }
      }
      return null;
    },
    anchorSummary() {
      const a = window.__anchor;
      const summary = a.owner.querySelector(":scope > summary");
      const sr = summary.getBoundingClientRect();
      return {
        summaryTop: sr.top, summaryBottom: sr.bottom, summaryHeight: sr.height,
        summaryText: summary.textContent, boxOpen: a.owner.open, boxIsTurn: a.owner.matches("details.turn"),
        boxIsLive: a.owner.classList.contains("live"), logScrollTop: log.scrollTop,
      };
    },
    async streamDrip(text, chunk = 28, stepMs = 32) {
      for (let i = 0; i < text.length; i += chunk) {
        show({ type: "text", delta: text.slice(i, i + chunk) });
        await st.delay(stepMs);
      }
      return true;
    },
    snapshotSay() {
      const says = [...document.querySelectorAll("#log .say")];
      return {
        raws: says.map((n) => n.dataset.raw),
        heights: says.map((n) => Math.round(n.getBoundingClientRect().height * 100) / 100),
        turnCount: document.querySelectorAll("#log details.turn").length,
        liveTurnCount: document.querySelectorAll("#log .turn.live").length,
        footTimes: [...document.querySelectorAll("#log .say.final")].map((s) => {
          const t = s.querySelector(":scope > .foot time");
          return t ? [t.getAttribute("datetime"), t.textContent] : null;
        }),
        footCount: document.querySelectorAll("#log .say .foot").length,
        scrollHeight: log.scrollHeight,
      };
    },
  };
  window.__scrollTest = st;
  return true;
})()
"""


@pytest.fixture(autouse=True)
def _offline_model_catalog(monkeypatch):
    monkeypatch.setattr("freehand.model_catalog._fetch_models", lambda cfg: [])


@pytest.fixture()
def chrome_page(chrome_binary):
    page = e2e.CDPPage(chrome_binary)
    try:
        yield page
    finally:
        page.close()


def ensure_helpers(page):
    page.eval(HELPERS_JS)
    page.eval("document.fonts.ready.then(() => true)")


def set_media(page, media):
    page.call("Emulation.setEmulatedMedia", media)


def open_live_session(page, tmp_path):
    """Open a real empty session (no model call) and wait for its first SSE hello to settle."""
    ensure_helpers(page)
    sid = feel.session(page, tmp_path)
    page.wait_for("view.stream && view.stream.readyState === EventSource.OPEN && !view.streamReady")
    return sid


def draw_and_settle(page, events, busy=False, options=None):
    arg = "null" if options is None else json.dumps(options)
    page.eval(f"drawHistory({json.dumps(events)}, {str(busy).lower()}, {arg})")
    page.wait_for("view.replaying === false && !log.dataset.replaying", timeout=10)
    page.wait_for("!log.classList.contains('arriving')", timeout=5)


def finish_reply_pacing(page, timeout=20):
    page.eval("show({type: 'block_end'}); true")
    page.wait_for("view.paced.size === 0", timeout=timeout)
    page.wait_for("!log.querySelector('.fresh')", timeout=5)
    page.eval("__scrollTest.raf(2)")


def long_reply(paragraphs=14, tag="answer"):
    parts = []
    for i in range(paragraphs):
        words = " ".join(f"{tag}{i:02d}w{k}" for k in range(18))
        parts.append(f"{tag} paragraph {i + 1}: {words} end{i:02d}.")
    return "\n\n".join(parts)


def start_live_turn(page, n=0, text="Live question while the model works on a thorough response."):
    page.eval(f"""view.state = {{...(view.state || {{}}), busy: true, stopping: false}};
                 show({{type: "user", n: {n}, text: {json.dumps(text)}, at: 1732600000 + {n}}});
                 show({{type: "model_call", turn: 1, at: 1732600001}}); true""")


# ----------------------------------------------------------------------------------------------------------------------
# 1. Real server -> SSE path with bash tool + held stream before turn_end


def test_turn_end_keeps_reply_fragment_when_scrolled_up_while_streaming(
        chrome_page, tmp_path, isolated_home, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    reply_text = long_reply(18, "sse")
    part1_done = threading.Event()
    release_stream = threading.Event()
    saw_request_two = threading.Event()

    def reply_stream(_body):
        message_item = say(reply_text)
        events = [
            {"type": "response.created", "response": {"id": "resp-stream", "status": "in_progress", "output": []}},
            {"type": "response.output_item.added", "output_index": 0,
             "item": {**message_item, "status": "in_progress"}},
        ]
        for i in range(0, len(reply_text), 120):
            events.append({"type": "response.output_text.delta", "output_index": 0,
                           "delta": reply_text[i:i + 120]})
        events.append({"type": "response.output_item.done", "output_index": 0, "item": message_item})
        events.append({"type": "__hold_for_reader__"})

        def generate():
            for ev in events:
                if ev["type"] == "__hold_for_reader__":
                    part1_done.set()
                    release_stream.wait(30)
                    continue
                yield ev
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp-stream", "status": "completed", "model": "fake", "output": [],
                    "usage": {"input_tokens": 200, "input_tokens_details": {"cached_tokens": 0},
                              "output_tokens": 400, "output_tokens_details": {"reasoning_tokens": 0}},
                },
            }

        return ("sse", generate())

    def on_second(_body):
        saw_request_two.set()
        return reply_stream(_body)

    srv = FakeResponses([[call("bash", 1, command="echo scroll-anchor-e2e")], on_second])
    httpd = e2e._serve_page(project, srv, chrome_page)
    try:
        page = chrome_page
        set_media(page, MOTION)
        ensure_helpers(page)
        e2e._type(page, "Run one command and write the long reply.")
        e2e._press(page, "Enter", 13)
        page.wait_for("Boolean(view.session && view.stream && view.stream.readyState === EventSource.OPEN)",
                      timeout=15)
        assert saw_request_two.wait(20), "second model call did not reach FakeResponses"
        assert part1_done.wait(20), "first reply block did not finish streaming"
        page.wait_for(
            "Boolean(view.text && view.text.raw.length === " + str(len(reply_text)) + " && view.paced.size === 0 "
            "&& document.querySelectorAll('#log > .say').length === 1 "
            "&& document.querySelector('#log > .say .copy-all'))",
            timeout=20,
        )
        page.wait_for("!log.querySelector('.fresh') && document.querySelectorAll('.turn.live').length === 1 "
                      "&& document.querySelectorAll('.turn:not(.live)').length === 0", timeout=10)

        assert page.eval("document.querySelectorAll('#log > .say > p').length >= 4")
        page.eval("""(() => {
          const ps = [...document.querySelectorAll('#log > .say > p')];
          window.__targetP = ps[Math.floor(ps.length / 4)];
          return true;
        })()""")
        placed = page.eval("__scrollTest.anchorInElement(window.__targetP)")
        assert placed and placed["inTarget"], f"anchor not in streamed reply: {placed}"
        assert placed["stuck"] is False and placed["near"] is False, placed
        assert placed["latestHidden"] is False, placed

        page.eval(r"""
          (() => {
            const a = window.__anchor;
            const st = window.__scrollTest;
            const probe = {
              frames: [], checkpoints: [], animsSeen: [], emptyFrames: 0, emptyMutations: 0,
              minChildren: log.childElementCount, sawTurnEnd: false, turnEndT: null,
              postTurnFrames: 0, done: null,
            };
            window.__sseProbe = probe;
            const mo = new MutationObserver(() => {
              probe.minChildren = Math.min(probe.minChildren, log.childElementCount);
              if (log.childElementCount === 0) probe.emptyMutations += 1;
            });
            mo.observe(log, { childList: true });
            const snap = (label, now, start) => {
              const m = st.measureAnchor();
              return {
                label, t: now - start, top: m.top, delta: m.delta, connected: m.connected,
                height: m.height, inViewport: m.inViewport, scrollTop: log.scrollTop,
                logChildCount: log.childElementCount, logHeight: log.getBoundingClientRect().height,
                anims: st.runningAnims(".say, .you, .note"),
                foldedTurn: Boolean(log.querySelector(".turn:not(.live)")),
              };
            };
            const start = performance.now();
            let at100 = null, at400 = null, post100 = null, post400 = null;
            probe.done = new Promise((resolve) => {
              const frame = (now) => {
                const t = now - start;
                const folded = Boolean(log.querySelector(".turn:not(.live)"))
                  && !document.querySelector(".turn.live");
                if (folded && !probe.sawTurnEnd) { probe.sawTurnEnd = true; probe.turnEndT = t; }
                if (probe.sawTurnEnd) probe.postTurnFrames += 1;
                const s = snap("raf", now, start);
                probe.frames.push(s);
                if (s.logChildCount === 0) probe.emptyFrames += 1;
                if (s.anims.length) probe.animsSeen.push(...s.anims);
                if (!at100 && t >= 100) { at100 = snap("100ms", now, start); probe.checkpoints.push(at100); }
                if (!at400 && t >= 400) { at400 = snap("400ms", now, start); probe.checkpoints.push(at400); }
                if (probe.sawTurnEnd && probe.turnEndT !== null) {
                  if (!post100 && t >= probe.turnEndT + 100) {
                    post100 = snap("turn+100ms", now, start); probe.checkpoints.push(post100);
                  }
                  if (!post400 && t >= probe.turnEndT + 400) {
                    post400 = snap("turn+400ms", now, start); probe.checkpoints.push(post400);
                  }
                }
                if ((probe.sawTurnEnd && t >= probe.turnEndT + 420 && post400) || t >= 5000) {
                  mo.disconnect();
                  probe.minChildren = Math.min(probe.minChildren, log.childElementCount);
                  resolve({
                    sawTurnEnd: probe.sawTurnEnd, turnEndT: probe.turnEndT,
                    postTurnFrames: probe.postTurnFrames,
                    emptyFrames: probe.emptyFrames, emptyMutations: probe.emptyMutations,
                    minChildren: probe.minChildren, animsSeen: probe.animsSeen,
                    frames: probe.frames, checkpoints: probe.checkpoints,
                    at100, at400, post100, post400,
                    final: snap("final", now, start),
                    stuckAfter: view.stuck,
                    latestHiddenAfter: document.getElementById("latest").hidden,
                  });
                  return;
                }
                requestAnimationFrame(frame);
              };
              requestAnimationFrame(frame);
            });
            return true;
          })()
        """)
        release_stream.set()
        result = page.eval("window.__sseProbe.done")
        page.wait_for("view.paced.size === 0 && !view.state?.busy", timeout=20)

        assert result["sawTurnEnd"] is True, "turn_end did not arrive inside the sampling window"
        assert result["postTurnFrames"] >= 3, f"too few frames after turn_end: {result['postTurnFrames']}"
        assert result["emptyFrames"] == 0 and result["emptyMutations"] == 0, (
            f"conversation log emptied during turn end: {result['emptyFrames']}/{result['emptyMutations']}")
        assert result["minChildren"] >= 1, result["minChildren"]
        assert result["animsSeen"] == [], f"running animations on readable content: {result['animsSeen'][:10]}"

        all_samples = list(result["frames"]) + [c for c in result["checkpoints"] if c] + [result["final"]]
        for sample in all_samples:
            assert sample["connected"] is True, f"anchor text node detached: {sample}"
            assert sample["height"] > 0 and sample["inViewport"] is True, f"anchor lost from view: {sample}"
            assert abs(sample["delta"]) <= PX_TOLERANCE, (
                f"anchor moved at {sample['label']} t={sample['t']:.1f}ms: delta={sample['delta']:.3f}px, "
                f"top={sample['top']}, scrollTop={sample['scrollTop']}, childCount={sample['logChildCount']}")
        assert placed["top"] is not None and result["at100"] and result["at400"]
        assert result["post100"] and result["post400"], "missing post-turn 100ms/400ms checkpoints"
        assert result["stuckAfter"] is False
        assert result["latestHiddenAfter"] is False

        after = page.eval("""(() => {
          const box = document.querySelector('.turn:not(.live)');
          const summary = box && box.querySelector(':scope > summary');
          const steps = box ? [...box.querySelectorAll('.step')] : [];
          const wasClosed = box ? !box.open : false;
          if (box) box.open = true;
          const stepVisible = steps.length > 0
            && steps.some(s => s.getBoundingClientRect().height > 0 && s.textContent.trim().length > 0);
          return { summaryText: summary ? summary.textContent : '', stepCount: steps.length,
                   stepVisible, wasClosed, logChildren: log.childElementCount };
        })()""")
        assert after["summaryText"].startswith("Worked"), after
        assert after["stepCount"] >= 1 and after["stepVisible"] and after["wasClosed"], after
        assert after["logChildren"] > 0
        assert page.exceptions == []
    finally:
        release_stream.set()
        httpd.shutdown()
        httpd.server_close()
        srv.close()


# ----------------------------------------------------------------------------------------------------------------------
# 2. At bottom: stick to latest


def test_turn_end_at_bottom_still_sticks_to_latest(page, tmp_path):
    open_live_session(page, tmp_path)
    set_media(page, MOTION)
    draw_and_settle(page, timeline.history(1))
    start_live_turn(page, n=1, text="Keep following at the bottom please.")
    page.eval(f"__scrollTest.streamDrip({json.dumps(long_reply(12, 'stick'))}, 36, 20)")
    finish_reply_pacing(page)
    page.eval("toBottom(); true")
    page.eval("__scrollTest.raf(3)")
    assert page.eval("view.stuck === true && nearBottom() === true && fromBottom() < 2")

    result = page.eval(r"""
      (async () => {
        const st = window.__scrollTest;
        show({ type: "turn_end", status: "replied" });
        const afterTurn = { stuck: view.stuck, fromBottom: fromBottom(),
                            latestHidden: document.getElementById("latest").hidden };
        await st.raf(3);
        show({ type: "text", delta: "More streamed words arriving after turn end to check following. " });
        let maxFromBottom = 0, stuckEveryFrame = true, frames = 0;
        const start = performance.now();
        while (performance.now() - start < 300) {
          await st.raf(1);
          frames += 1;
          maxFromBottom = Math.max(maxFromBottom, fromBottom());
          if (view.stuck !== true) stuckEveryFrame = false;
        }
        return {
          afterTurn, maxFromBottom, stuckEveryFrame, frames,
          endFromBottom: fromBottom(), endStuck: view.stuck,
          endLatestHidden: document.getElementById("latest").hidden,
        };
      })()
    """)
    assert result["afterTurn"]["stuck"] is True
    assert result["afterTurn"]["fromBottom"] < 2, result["afterTurn"]
    assert result["afterTurn"]["latestHidden"] is True
    assert result["frames"] >= 3
    assert result["stuckEveryFrame"] is True
    assert result["maxFromBottom"] < 2, result
    assert result["endFromBottom"] < 2 and result["endStuck"] is True
    assert result["endLatestHidden"] is True


# ----------------------------------------------------------------------------------------------------------------------
# 3. Reading earlier messages: neither earlier .you nor earlier .say shifts


@MEDIA_PARAMS
def test_turn_end_while_reading_earlier_messages_does_not_shift_history(page, tmp_path, media):
    open_live_session(page, tmp_path)
    set_media(page, media)
    still = media is STILL

    for kind in ("you", "say"):
        draw_and_settle(page, timeline.history(4))
        start_live_turn(page, n=4, text="A new turn starts while I read an earlier message.")
        page.eval("""show({type: "tool_start", name: "bash", call_id: "c3", args: {command: "echo earlier"}});
                     show({type: "tool_end", name: "bash", call_id: "c3", ok: true, status: "0.1s",
                           output: "done line\\n".repeat(40)}); true""")
        if still:
            page.eval(f"show({{type: 'text', delta: {json.dumps(long_reply(12, 'live3'))}}}); true")
        else:
            page.eval(f"__scrollTest.streamDrip({json.dumps(long_reply(12, 'live3'))}, 32, 30)")
        finish_reply_pacing(page)
        page.eval("toBottom(); true")
        page.eval("__scrollTest.raf(2)")

        selector = "#log > .you" if kind == "you" else "#log > .say"
        index = 1 if kind == "you" else 1
        page.eval(f"window.__targetEl = document.querySelectorAll({json.dumps(selector)})[{index}]; true")
        placed = page.eval("__scrollTest.anchorInElement(window.__targetEl)")
        assert placed and placed["inTarget"] and placed["ownerIsTarget"], (kind, placed)
        assert placed["stuck"] is False and placed["near"] is False, placed

        outcome = page.eval(r"""
          (async () => {
            const st = window.__scrollTest;
            const scrollBefore = log.scrollTop;
            show({ type: "turn_end", status: "replied" });
            const immediate = st.measureAnchor();
            const anims = [...st.runningAnims(".say, .you, .note")];
            await st.raf(2);
            const after2 = st.measureAnchor();
            anims.push(...st.runningAnims(".say, .you, .note"));
            const start = performance.now();
            let maxAbsDelta = Math.abs(immediate.delta), max2Raf = Math.abs(after2.delta);
            while (performance.now() - start < 400) {
              await st.raf(1);
              const m = st.measureAnchor();
              maxAbsDelta = Math.max(maxAbsDelta, Math.abs(m.delta));
              anims.push(...st.runningAnims(".say, .you, .note"));
            }
            const at400 = st.measureAnchor();
            return { immediate, after2, at400, maxAbsDelta, max2Raf, anims,
                     scrollBefore, scrollAfter: log.scrollTop, stuck: view.stuck };
          })()
        """)
        for label, snap in (("immediate", outcome["immediate"]), ("after2", outcome["after2"]),
                            ("at400", outcome["at400"])):
            assert snap["inViewport"] is True and snap["height"] > 0, (kind, label, snap)
            assert abs(snap["delta"]) <= PX_TOLERANCE, (kind, label, snap)
        assert outcome["maxAbsDelta"] <= PX_TOLERANCE, (kind, outcome["maxAbsDelta"])
        assert outcome["anims"] == [], (kind, outcome["anims"][:5])
        assert outcome["stuck"] is False
        assert abs(outcome["scrollAfter"] - outcome["scrollBefore"]) <= PX_TOLERANCE, outcome


# ----------------------------------------------------------------------------------------------------------------------
# 4. F1: open turn body clipping falls back to summary


def test_open_turn_body_clipping_falls_back_to_summary_not_jump(page, tmp_path):
    open_live_session(page, tmp_path)
    set_media(page, MOTION)
    draw_and_settle(page, timeline.history(2))
    start_live_turn(page, n=2, text="Open the work block and read an intermediate note.")

    # Two open steps make the first work group taller than the 320 px .body max-height.
    for k in (1, 2):
        cid = f"f1-tool-{k}"
        out_text = "\n".join(f"f1-{k} line {i}" for i in range(80))
        page.eval(f"""show({{type: "tool_start", name: "bash", call_id: {json.dumps(cid)},
                          args: {{command: "echo f1-{k}"}}}});
                      show({{type: "tool_output", call_id: {json.dumps(cid)},
                             delta: {json.dumps(out_text + chr(10))}}});
                      show({{type: "tool_end", name: "bash", call_id: {json.dumps(cid)}, ok: true,
                             status: "0.1s", output: {json.dumps(out_text)}}}); true""")
    page.eval("""(() => {
      const live = document.querySelector('.turn.live');
      live.open = true;
      for (const s of live.querySelectorAll('.step')) s.open = true;
      return true;
    })()""")

    mid_text = long_reply(5, "mid")
    page.eval(f"show({{type: 'text', delta: {json.dumps(mid_text)}}}); true")
    if page.eval("Boolean(view.text)"):
        finish_reply_pacing(page)
    # Re-open live box after text/tool activity and ensure first group is above a second group inside .body.
    page.eval("""(() => {
      const live = document.querySelector('.turn.live');
      live.open = true;
      for (const s of live.querySelectorAll('.step')) s.open = true;
      return true;
    })()""")
    cid2 = "f1-tool-3"
    page.eval(f"""show({{type: "tool_start", name: "bash", call_id: {json.dumps(cid2)},
                      args: {{command: "echo f1-later"}}}});
                  show({{type: "tool_end", name: "bash", call_id: {json.dumps(cid2)}, ok: true,
                         status: "0.1s", output: "later output"}}); true""")
    page.eval(f"show({{type: 'text', delta: {json.dumps(long_reply(3, 'tail'))}}}); true")
    finish_reply_pacing(page)
    page.eval("""(() => {
      const live = document.querySelector('.turn.live');
      live.open = true;
      for (const s of live.querySelectorAll('.step')) s.open = true;
      live.querySelector('.body').scrollTop = 0;
      return true;
    })()""")

    # Anchor inside the intermediate .say between the first and second work groups (a direct child of #log).
    page.eval("""(() => {
      const says = [...document.querySelectorAll('#log > .say')];
      window.__midSay = says.find(s => s.dataset.raw && s.dataset.raw.startsWith('mid paragraph')) || says[0];
      return true;
    })()""")
    assert page.eval("Boolean(window.__midSay && window.__midSay.parentNode === log)")
    placed = page.eval("__scrollTest.anchorInElement(window.__midSay)")
    assert placed and placed["inTarget"] and placed["ownerIsTarget"], placed
    assert placed["stuck"] is False and placed["near"] is False, placed

    outcome = page.eval(r"""
      (async () => {
        const st = window.__scrollTest;
        const a = window.__anchor;
        const scrollBefore = log.scrollTop;
        const sayBefore = a.say.getBoundingClientRect().top;
        const logBefore = log.getBoundingClientRect();
        show({ type: "turn_end", status: "replied" });
        const measureState = () => {
          const pos = st.charPos(a.node, a.offset);
          const body = log.querySelector('details.turn > .body');
          const bodyRect = body.getBoundingClientRect();
          const br = log.getBoundingClientRect();
          const box = a.say.closest('details.turn') || document.querySelector('details.turn');
          const summary = box.querySelector(':scope > summary');
          const sr = summary.getBoundingClientRect();
          const clipped = pos.bottom <= bodyRect.top + 1 || pos.top >= bodyRect.bottom - 1;
          return {
            nodeConnected: a.node.isConnected, nodeInsideBody: body.contains(a.node),
            posTop: pos.top, posBottom: pos.bottom, posHeight: pos.height,
            bodyTop: bodyRect.top, bodyBottom: bodyRect.bottom, bodyClient: body.clientHeight,
            bodyScroll: body.scrollHeight, clipped,
            summaryTop: sr.top, summaryBottom: sr.bottom, summaryText: summary.textContent,
            logTop: br.top, logBottom: br.bottom, scrollTop: log.scrollTop,
            boxOpen: box.open, boxIsLive: box.classList.contains('live'),
            anims: st.runningAnims(".say, .you, .note"),
          };
        };
        const immediate = measureState();
        await st.raf(2);
        const after2 = measureState();
        await st.delay(300);
        const atEnd = measureState();
        return { immediate, after2, atEnd, scrollBefore, sayBefore, logTopBefore: logBefore.top, stuck: view.stuck };
      })()
    """)
    imm = outcome["immediate"]
    assert imm["nodeConnected"] is True, f"expected live text node to survive: {imm}"
    assert imm["nodeInsideBody"] is True, f"intermediate .say did not move into .body: {imm}"
    assert outcome["immediate"]["boxOpen"] is True and imm["boxIsLive"] is False
    assert imm["bodyScroll"] > imm["bodyClient"] and imm["bodyClient"] <= 320.5
    assert imm["clipped"] is True, (
        f"clipped branch was not exercised (non-glass precondition failed): "
        f"pos=[{imm['posTop']:.2f}, {imm['posBottom']:.2f}], body=[{imm['bodyTop']:.2f}, {imm['bodyBottom']:.2f}]")
    for label, snap in (("immediate", imm), ("after2", outcome["after2"]), ("end", outcome["atEnd"])):
        assert snap["summaryTop"] >= snap["logTop"] and snap["summaryBottom"] <= snap["logBottom"], (label, snap)
        assert abs(snap["scrollTop"] - outcome["scrollBefore"]) < page.eval("log.clientHeight"), (label, snap)
        assert snap["anims"] == [], (label, snap["anims"])
    assert outcome["stuck"] is False


# ----------------------------------------------------------------------------------------------------------------------
# 5. F2: reduced motion final block renders once, keeping reader's text node


def calibrate_para1(page, expected_extra_lines):
    """Find a plain paragraph 1 whose line count with .copy-all exceeds hidden by expected_extra_lines."""
    script = r"""
      ((expectedExtra) => {
        const say = document.querySelector('#log .say');
        const refP = say.querySelector('p');
        const refCopy = say.querySelector(':scope > .copy-all');
        const cs = getComputedStyle(refP);
        const holder = document.createElement('div');
        holder.className = 'say';
        holder.style.cssText = 'position:fixed;left:-10000px;top:0;visibility:hidden;pointer-events:none;'
          + 'width:' + refP.getBoundingClientRect().width + 'px;margin:0;';
        const p = document.createElement('p');
        p.style.cssText = 'margin:0;padding:0;border:0;'
          + 'font-family:' + cs.fontFamily + ';font-size:' + cs.fontSize + ';'
          + 'line-height:' + cs.lineHeight + ';letter-spacing:' + cs.letterSpacing + ';';
        const btn = refCopy.cloneNode(true);
        holder.append(btn, p);
        document.body.append(holder);
        const lineHeight = parseFloat(cs.lineHeight);
        let chosen = null, linesWith = 0, linesWithout = 0;
        const words = 'anchor wrap calibration phrase'.split(' ');
        for (let n = 4; n <= 90; n++) {
          let text = '';
          for (let k = 0; k < n; k++) text += (k ? ' ' : '') + words[k % words.length] + (k + 1) + '.';
          p.textContent = text;
          btn.style.display = '';
          const hWith = p.getBoundingClientRect().height;
          btn.style.display = 'none';
          const hWithout = p.getBoundingClientRect().height;
          if (Math.round(hWith / lineHeight) - Math.round(hWithout / lineHeight) === expectedExtra
              && hWith > hWithout) {
            chosen = text;
            linesWith = Math.round(hWith / lineHeight);
            linesWithout = Math.round(hWithout / lineHeight);
            break;
          }
        }
        holder.remove();
        return chosen ? { text: chosen, linesWith, linesWithout, lineHeight } : null;
      })(__EXTRA__)
    """.replace("__EXTRA__", json.dumps(expected_extra_lines))
    return page.eval(script)


def build_single_say_turn(page, reply_text, n_base=0):
    """Several .you messages give scroll room above one sole .say (keeping global .copy-all count at 1)."""
    page.eval("drawHistory([]); true")
    for i in range(4):
        body = " ".join(f"earlier user message {i} token {k}" for k in range(14))
        ev = json.dumps({"type": "user", "n": n_base + i, "text": body, "at": 1732610000 + n_base + i})
        page.eval(f"show({ev}); true")
    page.eval("view.state = {...(view.state || {}), busy: true, stopping: false}; show({type: 'model_call'}); true")
    page.eval(f"show({{type: 'text', delta: {json.dumps(reply_text)}}}); true")


def test_reduced_motion_final_block_renders_once_keeping_reader_text_node(page, tmp_path):
    open_live_session(page, tmp_path)
    para2 = long_reply(8, "f2tail")
    draw_and_settle(page, timeline.history(1))
    cal = calibrate_para1(page, 1)
    assert cal is not None, "could not find a paragraph 1 whose wrap changes by one line with .copy-all"
    expected_para1 = cal["text"]

    for media, label in ((STILL, "still"), (MOTION, "motion")):
        set_media(page, media)
        build_single_say_turn(page, expected_para1 + "\n\n" + para2, n_base=20 if label == "still" else 60)
        page.eval("show({type: 'block_end'}); true")
        page.wait_for("view.paced.size === 0 && Boolean(log.querySelector('.say .copy-all'))", timeout=20)
        page.wait_for("!log.querySelector('.fresh')", timeout=5)
        assert page.eval("view.paced.size") == 0

        line_info = page.eval("""(() => {
          const p = document.querySelector('#log .say > p');
          const h = p.getBoundingClientRect().height;
          const lineHeight = parseFloat(getComputedStyle(p).lineHeight);
          return { h, lineHeight, lines: Math.round(h / lineHeight) };
        })()""")
        assert line_info["lines"] == cal["linesWith"], (label, line_info, cal)

        # Place the first line of paragraph 2 right on the reading point so paragraph 1's reflow would push it.
        page.eval("""window.__p2 = document.querySelectorAll('#log .say > p')[1];
                     window.__targetEl = window.__p2; true""")
        placed = page.eval("__scrollTest.anchorInElement(window.__p2)")
        assert placed and placed["inTarget"] and placed["inSay"], (label, placed)
        assert placed["stuck"] is False and placed["near"] is False, placed

        setup = page.eval("""(() => {
          const r = window.__scrollTest.charPos(window.__anchor.node, window.__anchor.offset);
          const caret = document.caretRangeFromPoint(
            window.__scrollTest.readingPoint(32).x, window.__scrollTest.readingPoint(32).y);
          window.__readerText = caret && caret.startContainer.nodeType === Node.TEXT_NODE ? caret.startContainer
            : window.__anchor.node;
          const sameNode = caret && caret.startContainer === window.__readerText;
          const rawOffset = sameNode ? caret.startOffset : window.__anchor.offset;
          window.__readerOffset = Math.min(rawOffset, window.__readerText.length - 1);
          return {
            copyCount: document.querySelectorAll('.say .copy-all').length,
            copyDisplay: getComputedStyle(document.querySelector('.say .copy-all')).display,
            readerConnectedBefore: window.__readerText.isConnected,
            paraHeightBefore: window.__p2.previousElementSibling.getBoundingClientRect().height,
          };
        })()""")
        assert setup["copyCount"] == 1 and setup["readerConnectedBefore"] is True, setup
        assert setup["copyDisplay"] != "none", setup

        outcome = page.eval(r"""
          (async () => {
            const st = window.__scrollTest;
            const measureReader = () => {
              const node = window.__readerText;
              if (!node.isConnected) return { connected: false, delta: null, inViewport: false };
              const range = document.createRange();
              const at = Math.min(window.__readerOffset, node.length - 1);
              range.setStart(node, at); range.setEnd(node, at + 1);
              const rect = range.getBoundingClientRect();
              const b = log.getBoundingClientRect();
              return { connected: true, top: rect.top, height: rect.height,
                       delta: rect.top - window.__readerSavedTop,
                       inViewport: rect.height > 0 && rect.bottom > b.top && rect.top < b.bottom };
            };
            // Record exact screen top of __readerText's character right before turn_end.
            const preRange = document.createRange();
            const preAt = Math.min(window.__readerOffset, window.__readerText.length - 1);
            preRange.setStart(window.__readerText, preAt); preRange.setEnd(window.__readerText, preAt + 1);
            window.__readerSavedTop = preRange.getBoundingClientRect().top;

            show({ type: "turn_end", status: "replied" });
            const immediate = measureReader();
            const anims = [...st.runningAnims(".say, .you, .note")];
            await st.raf(2);
            const after2 = measureReader();
            anims.push(...st.runningAnims(".say, .you, .note"));
            await st.delay(350);
            const atEnd = measureReader();
            anims.push(...st.runningAnims(".say, .you, .note"));
            const p1 = window.__p2.previousElementSibling;
            const lineHeight = parseFloat(getComputedStyle(p1).lineHeight);
            return {
              immediate, after2, atEnd, anims,
              readerConnected: window.__readerText.isConnected,
              copyCountAfter: document.querySelectorAll('.say .copy-all').length,
              copyDisplayAfter: getComputedStyle(document.querySelector('.say .copy-all')).display,
              finalClass: document.querySelector('#log .say').classList.contains('final'),
              pacedSize: view.paced.size, stuck: view.stuck,
              p1LinesAfter: Math.round(p1.getBoundingClientRect().height / lineHeight),
            };
          })()
        """)
        assert outcome["readerConnected"] is True, f"[{label}] reader text node detached: {outcome}"
        assert outcome["copyCountAfter"] == 1, outcome
        assert outcome["copyDisplayAfter"] == "none" and outcome["finalClass"] is True, outcome
        assert line_info["lines"] - outcome["p1LinesAfter"] == 1, (
            f"[{label}] paragraph 1 did not unwrap by one line: before={line_info}, after={outcome['p1LinesAfter']}")
        for key in ("immediate", "after2", "atEnd"):
            m = outcome[key]
            assert m["connected"] is True and m["inViewport"] is True, (label, key, m)
            assert abs(m["delta"]) <= PX_TOLERANCE, (label, key, m["delta"])
        assert outcome["anims"] == [], (label, outcome["anims"][:5])
        assert outcome["pacedSize"] == 0
        assert outcome["stuck"] is False


# ----------------------------------------------------------------------------------------------------------------------
# 6. F3: resumed block interrupt keeps paragraph position across copy-all unwrap


@MEDIA_PARAMS
def test_resumed_block_interrupt_keeps_paragraph_position_across_copy_all_unwrap(page, tmp_path, media):
    open_live_session(page, tmp_path)
    set_media(page, media)
    para2_base = long_reply(6, "f3para2")

    draw_and_settle(page, timeline.history(1))
    cal = calibrate_para1(page, 1)
    assert cal is not None
    expected_para1 = cal["text"]
    build_single_say_turn(page, expected_para1 + "\n\n" + para2_base, n_base=120)
    page.eval("show({type: 'block_end'}); true")
    page.wait_for("view.paced.size === 0 && Boolean(log.querySelector('.say .copy-all'))", timeout=20)
    page.wait_for("!log.querySelector('.fresh')", timeout=5)

    lines_before = page.eval("""(() => {
      const p = document.querySelector('#log .say > p');
      const lh = parseFloat(getComputedStyle(p).lineHeight);
      return Math.round(p.getBoundingClientRect().height / lh);
    })()""")
    assert lines_before == cal["linesWith"]

    resumed_extra = " Resumed continuation of paragraph two " + " ".join(f"moretoken{k}" for k in range(40)) + "."
    page.eval(f"show({{type: 'text', delta: {json.dumps(resumed_extra)}}}); true")
    page.wait_for("view.text && view.text.drawn === view.text.raw.length && view.text.shown === view.text.raw.length",
                  timeout=20)
    page.eval("__scrollTest.raf(3)")
    assert page.eval("view.text.drawn === view.text.raw.length && view.text.shown === view.text.raw.length")
    assert page.eval("document.querySelectorAll('#log .say').length") == 1

    page.eval("window.__targetEl = document.querySelectorAll('#log .say > p')[1]; true")
    placed = page.eval("__scrollTest.anchorInElement(window.__targetEl)")
    assert placed and placed["inTarget"] and placed["inSay"], placed
    assert placed["stuck"] is False and placed["near"] is False, placed

    outcome = page.eval(r"""
      (async () => {
        const st = window.__scrollTest;
        const a = window.__anchor;
        show({ type: "turn_end", status: "interrupted", kept: true });
        const m0 = st.measureAnchor();
        const anims = [...st.runningAnims(".say, .you, .note")];
        await st.raf(2);
        const m2 = st.measureAnchor();
        anims.push(...st.runningAnims(".say, .you, .note"));
        let maxAbsDelta = Math.max(Math.abs(m0.delta), Math.abs(m2.delta));
        const start = performance.now();
        while (performance.now() - start < 300) {
          await st.raf(1);
          const m = st.measureAnchor();
          maxAbsDelta = Math.max(maxAbsDelta, Math.abs(m.delta));
          anims.push(...st.runningAnims(".say, .you, .note"));
        }
        const mEnd = st.measureAnchor();
        const cut = document.querySelector('.say.cut');
        const note = cut && cut.nextElementSibling && cut.nextElementSibling.matches('.note')
          ? cut.nextElementSibling : null;
        const p1 = document.querySelector('.say.cut > p');
        const lh = parseFloat(getComputedStyle(p1).lineHeight);
        return {
          m0, m2, mEnd, maxAbsDelta, anims, stuck: view.stuck, pacedSize: view.paced.size,
          cutExists: Boolean(cut), noteExists: Boolean(note),
          noteStartsStopped: note ? note.textContent.startsWith("Stopped mid-reply") : false,
          p1LinesAfter: Math.round(p1.getBoundingClientRect().height / lh),
        };
      })()
    """)
    assert outcome["cutExists"] is True and outcome["noteExists"] and outcome["noteStartsStopped"], outcome
    assert outcome["p1LinesAfter"] == lines_before - 1, (
        f"paragraph 1 did not unwrap one line on interrupt: before={lines_before}, after={outcome['p1LinesAfter']}")
    for key in ("m0", "m2", "mEnd"):
        m = outcome[key]
        assert m["inViewport"] is True and m["height"] > 0, (key, m)
        assert abs(m["delta"]) <= PX_TOLERANCE, f"{key}: delta={m['delta']}, detail={m}"
    assert outcome["maxAbsDelta"] <= PX_TOLERANCE, f"max delta over 300ms: {outcome['maxAbsDelta']}"
    assert outcome["anims"] == [], outcome["anims"][:5]
    assert outcome["stuck"] is False
    assert outcome["pacedSize"] == 0


# ----------------------------------------------------------------------------------------------------------------------
# 7. Interrupt mid-reply and error rollback


def test_interrupt_and_error_turn_end_keep_reader_place(page, tmp_path):
    open_live_session(page, tmp_path)
    set_media(page, STILL)

    # (a) interrupted mid-reply without block_end
    draw_and_settle(page, timeline.history(2))
    start_live_turn(page, n=2, text="Please work and start replying before interruption.")
    page.eval("""show({type: "tool_start", name: "bash", call_id: "c7a", args: {command: "echo seven"}});
                 show({type: "tool_end", name: "bash", call_id: "c7a", ok: true, status: "0.1s",
                       output: "seven"}); true""")
    partial = long_reply(12, "cut7")
    page.eval(f"show({{type: 'text', delta: {json.dumps(partial)}}}); true")
    page.wait_for("view.text && view.text.drawn === view.text.raw.length", timeout=10)
    page.wait_for("!log.querySelector('.fresh')", timeout=5)
    page.eval("__scrollTest.raf(3)")

    page.eval("window.__targetEl = [...document.querySelectorAll('#log > .say')].pop(); true")
    placed = page.eval("__scrollTest.anchorInElement(window.__targetEl)")
    assert placed and placed["inTarget"] and placed["inSay"], placed
    assert placed["stuck"] is False and placed["latestHidden"] is False, placed

    out_a = page.eval(r"""
      (async () => {
        const st = window.__scrollTest;
        show({ type: "turn_end", status: "interrupted", kept: true });
        const m0 = st.measureAnchor();
        const anims = [...st.runningAnims(".say, .you, .note")];
        await st.raf(2);
        const m2 = st.measureAnchor();
        await st.delay(250);
        const mEnd = st.measureAnchor();
        anims.push(...st.runningAnims(".say, .you, .note"));
        const cut = document.querySelector('.say.cut');
        const note = cut ? cut.nextElementSibling : null;
        return { m0, m2, mEnd, anims, stuck: view.stuck,
                 latestHidden: document.getElementById('latest').hidden,
                 cutExists: Boolean(cut), noteAfterCut: Boolean(note && note.matches('.note')),
                 noteText: note ? note.textContent : '' };
      })()
    """)
    assert out_a["cutExists"] and out_a["noteAfterCut"] and out_a["noteText"].startswith("Stopped mid-reply"), out_a
    for key in ("m0", "m2", "mEnd"):
        assert abs(out_a[key]["delta"]) <= PX_TOLERANCE and out_a[key]["inViewport"], (key, out_a[key])
    assert out_a["anims"] == []
    assert out_a["stuck"] is False and out_a["latestHidden"] is False

    # (b) error rollback removes the .say the reader was reading; adjacent surviving sibling keeps its top.
    draw_and_settle(page, timeline.history(5))
    start_live_turn(page, n=5, text="This turn will fail and roll back its partial answer.")
    partial_b = long_reply(12, "err7")
    page.eval(f"show({{type: 'text', delta: {json.dumps(partial_b)}}}); true")
    page.wait_for("view.text && view.text.drawn === view.text.raw.length", timeout=10)
    survivor_text = long_reply(5, "surv7")
    page.eval(f"show({{type: 'assistant', text: {json.dumps(survivor_text)}, at: 1732600500}}); true")
    for q in range(4):
        qtext = " ".join(f"queued followup {q} detail token {k}" for k in range(36))
        page.eval(f"showEvent({{type: 'user', text: {json.dumps(qtext)}, queued: true}}); true")
    page.wait_for("!log.querySelector('.fresh')", timeout=5)
    page.eval("__scrollTest.raf(3)")

    positioned_b = page.eval(r"""
      (async () => {
        const st = window.__scrollTest;
        const says = [...document.querySelectorAll('#log > .say')];
        const doomed = says.find((n) => n.dataset.raw && n.dataset.raw.includes('err7 paragraph'));
        const survivor = says.find((n) => n.dataset.raw && n.dataset.raw.includes('surv7 paragraph'));
        window.__survivor = survivor;
        window.__doomed = doomed;
        if (!doomed || !survivor) return null;
        log.scrollTop += survivor.getBoundingClientRect().top - (log.getBoundingClientRect().top + 120);
        await st.raf(2);
        log.scrollTop -= 4;
        await st.raf(2);
        log.scrollTop += 4;
        await st.raf(3);
        const a = st.anchorAtPoint(32);
        return {
          hasAnchor: Boolean(a), anchorInDoomed: Boolean(a && window.__anchor.say === doomed),
          ownerIsDoomed: Boolean(a && window.__anchor.owner === doomed),
          survivorTop: survivor.getBoundingClientRect().top,
          stuck: view.stuck, near: nearBottom(), fromBottom: fromBottom(),
          adjacent: doomed.nextElementSibling === survivor,
        };
      })()
    """)
    assert positioned_b and positioned_b["hasAnchor"] and positioned_b["anchorInDoomed"], positioned_b
    assert positioned_b["adjacent"] and positioned_b["ownerIsDoomed"], positioned_b
    assert positioned_b["stuck"] is False and positioned_b["near"] is False, positioned_b

    out_b = page.eval(r"""
      (async () => {
        const st = window.__scrollTest;
        const survivor = window.__survivor;
        const doomed = window.__doomed;
        const survivorTop = survivor.getBoundingClientRect().top;
        const survivorText = survivor.dataset.raw;

        show({ type: "turn_end", status: "error", summary: "Simulated provider failure for rollback check" });
        const measureSurvivor = () => {
          const r = survivor.getBoundingClientRect();
          return { top: r.top, height: r.height, delta: r.top - survivorTop, scrollTop: log.scrollTop,
                   fromBottom: fromBottom(), stuck: view.stuck };
        };
        const s0 = measureSurvivor();
        const anims = [...st.runningAnims(".say, .you, .note, .receipt")];
        await st.raf(2);
        const s2 = measureSurvivor();
        anims.push(...st.runningAnims(".say, .you, .note, .receipt"));
        await st.delay(300);
        const sEnd = measureSurvivor();
        anims.push(...st.runningAnims(".say, .you, .note, .receipt"));
        const receipts = [...log.querySelectorAll(':scope > .receipt')].map(n => ({
          text: n.textContent, cls: n.className, isLastArea: Boolean(n.parentNode === log),
        }));
        return {
          s0, s2, sEnd, anims, stuck: view.stuck, survivorConnected: survivor.isConnected,
          removedSayGone: !doomed.isConnected, receipts,
          survivorHasText: survivor.textContent.includes(survivorText.slice(0, 20)),
        };
      })()
    """)
    assert out_b["removedSayGone"] is True, "precondition: the reader's .say should be rolled back"
    assert out_b["survivorConnected"] is True and out_b["survivorHasText"] is True
    for key in ("s0", "s2", "sEnd"):
        snap = out_b[key]
        assert abs(snap["delta"]) <= PX_TOLERANCE, f"survivor {key}: {snap}"
        assert snap["stuck"] is False and snap["fromBottom"] > 20, (key, snap)
    assert any("Simulated provider failure for rollback check" in r["text"] and "err" in r["cls"]
               for r in out_b["receipts"]), out_b["receipts"]
    assert out_b["stuck"] is False and out_b["sEnd"]["fromBottom"] > 20, out_b
    assert out_b["anims"] == [], out_b["anims"][:5]


# ----------------------------------------------------------------------------------------------------------------------
# 8. Reply-only turn removes .turn.live without moving the reply


def test_reply_only_turn_removes_live_line_without_moving_reply(page, tmp_path):
    open_live_session(page, tmp_path)
    set_media(page, MOTION)
    draw_and_settle(page, timeline.history(3))
    page.eval("view.state = {busy: true, stopping: false}; "
              "show({type: 'user', n: 3, text: 'Reply only please.'}); true")
    page.eval("ensureLive(); show({type: 'text', delta: 'First words of the answer. '}); true")
    page.eval(f"__scrollTest.streamDrip({json.dumps(long_reply(10, 'replyonly'))}, 30, 30)")
    assert page.eval("document.querySelectorAll('.turn.live').length") == 1
    assert page.eval("view.text.node.parentNode === log") is True
    finish_reply_pacing(page)

    page.eval("window.__liveSay = view.text.node; window.__targetEl = window.__liveSay.querySelector('p'); true")
    placed = page.eval("__scrollTest.anchorInElement(window.__targetEl)")
    assert placed and placed["inTarget"] and placed["inSay"], placed
    assert placed["stuck"] is False and placed["near"] is False and placed["latestHidden"] is False, placed

    outcome = page.eval(r"""
      (async () => {
        const st = window.__scrollTest;
        show({ type: "turn_end", status: "replied" });
        const m0 = st.measureAnchor();
        const anims = [...st.runningAnims(".say, .you, .note")];
        await st.raf(2);
        const m2 = st.measureAnchor();
        anims.push(...st.runningAnims(".say, .you, .note"));
        return {
          m0, m2, anims, stuck: view.stuck,
          liveCount: document.querySelectorAll('.turn.live').length,
          detailsTurnCount: document.querySelectorAll('details.turn').length,
          latestHidden: document.getElementById('latest').hidden,
        };
      })()
    """)
    assert outcome["liveCount"] == 0 and outcome["detailsTurnCount"] == 0, outcome
    for key in ("m0", "m2"):
        assert abs(outcome[key]["delta"]) <= PX_TOLERANCE and outcome[key]["inViewport"], (key, outcome[key])
    assert outcome["anims"] == []
    assert outcome["stuck"] is False and outcome["latestHidden"] is False


# ----------------------------------------------------------------------------------------------------------------------
# 9. Queued follow-up + transport warning: no sweep, summary fallback, two segments


def build_queued_segments(page, n0=0):
    """Two segments separated by a .you.queued, with transport warning and work groups outside .turn.live.

    showEvent drives the real per-event renderer directly so foldLive (which folds work continuously while
    streaming) does not collapse segment 1's work group into segment 2's live box before turn_end.
    """
    huge_b = long_reply(11, "segB")
    comment_a = "Comment A before the first tool call."
    final_c = "Short final answer after queued follow-up."
    cmd1 = "echo segment-one " + " ".join(f"arg{k}" for k in range(16))

    page.eval("view.state = {busy: true, stopping: false, queued_messages: []}; true")
    page.eval(f"show({{type: 'user', n: {n0}, text: 'Initial request for queued segment test'}}); true")
    page.eval("showEvent({type: 'model_call'}); true")
    page.eval(f"show({{type: 'text', delta: {json.dumps(comment_a)}}}); showEvent({{type: 'block_end'}}); true")
    page.wait_for("view.paced.size === 0", timeout=20)

    tool_start_1 = {"type": "tool_start", "name": "bash", "call_id": "q-tool-1",
                    "args": {"command": cmd1}}
    tool_out_1 = {"type": "tool_output", "call_id": "q-tool-1",
                  "delta": "\n".join(f"q1 output line {i}" for i in range(40)) + "\n"}
    tool_end_1 = {"type": "tool_end", "name": "bash", "call_id": "q-tool-1", "ok": True,
                  "status": "0.2s", "output": "segment one output"}
    for ev in (tool_start_1, tool_out_1, tool_end_1):
        page.eval(f"showEvent({json.dumps(ev)}); true")
    page.eval("showEvent({type: 'user', text: 'Queued follow-up while model worked', queued: true}); true")
    page.eval("""showEvent({type: "transport_fallback", message: "Switched to non-streaming response",
                            detail: "stream stalled before completion"}); true""")

    page.eval(f"__scrollTest.streamDrip({json.dumps(huge_b)}, 34, 26)")
    page.eval("showEvent({type: 'block_end'}); true")
    page.wait_for("view.paced.size === 0", timeout=25)

    tool_start_2 = {"type": "tool_start", "name": "bash", "call_id": "q-tool-2",
                    "args": {"command": "echo segment-two"}}
    tool_end_2 = {"type": "tool_end", "name": "bash", "call_id": "q-tool-2", "ok": True,
                  "status": "0.2s", "output": "segment two output"}
    page.eval(f"showEvent({json.dumps(tool_start_2)}); showEvent({json.dumps(tool_end_2)}); true")
    page.eval(f"show({{type: 'text', delta: {json.dumps(final_c)}}}); showEvent({{type: 'block_end'}}); true")
    page.wait_for("view.paced.size === 0", timeout=20)
    page.wait_for("!log.querySelector('.fresh')", timeout=5)
    page.eval("__scrollTest.raf(3)")

    pre = page.eval("""(() => {
      const worksAtTop = [...log.children].filter(n => n.matches('.work.cmds')).length;
      const queued = log.querySelector(':scope > .you.queued');
      const warn = log.querySelector(':scope > .note.transport-warning');
      const liveBodyKids = document.querySelector('.turn.live > .body').childElementCount;
      return { worksAtTop, hasQueued: Boolean(queued), hasWarn: Boolean(warn),
               liveBodyKids, scrollHeight: log.scrollHeight, clientHeight: log.clientHeight };
    })()""")
    assert pre["worksAtTop"] == 2 and pre["hasQueued"] and pre["hasWarn"] and pre["liveBodyKids"] == 0, pre
    return {"huge_b": huge_b}


def test_queued_followup_and_transport_warning_have_no_sweep_and_anchor_summary(page, tmp_path):
    open_live_session(page, tmp_path)
    set_media(page, MOTION)
    draw_and_settle(page, timeline.history(1))

    # (a) At bottom: follow to bottom, zero transform/opacity animations, two details.turn boxes.
    build_queued_segments(page, n0=1)
    page.eval("toBottom(); true")
    page.eval("__scrollTest.raf(3)")
    assert page.eval("nearBottom() === true && view.stuck === true && fromBottom() < 2")

    out_a = page.eval(r"""
      (async () => {
        const st = window.__scrollTest;
        show({ type: "turn_end", status: "replied" });
        let maxFromBottom = fromBottom(), stuckAll = view.stuck === true;
        const motionAnims = [], allTargetAnims = [];
        let frames = 0;
        const start = performance.now();
        while (performance.now() - start < 400) {
          await st.raf(1);
          frames += 1;
          maxFromBottom = Math.max(maxFromBottom, fromBottom());
          if (view.stuck !== true) stuckAll = false;
          motionAnims.push(...st.motionAnims(".say, .you, .note, .transport-warning"));
          allTargetAnims.push(...st.runningAnims(".say, .you, .note, .transport-warning"));
        }
        return {
          frames, maxFromBottom, stuckAll, motionAnims, allTargetAnims,
          fromBottomEnd: fromBottom(), stuckEnd: view.stuck,
          turnCount: document.querySelectorAll('details.turn').length,
          topTurnCount: [...log.children].filter(n => n.matches('details.turn')).length,
          queuedAtTop: Boolean(log.querySelector(':scope > .you.queued')),
          warnAtTop: Boolean(log.querySelector(':scope > .note.transport-warning')),
        };
      })()
    """)
    assert out_a["frames"] >= 5, out_a
    assert out_a["motionAnims"] == [], out_a["motionAnims"][:10]
    assert out_a["allTargetAnims"] == [], out_a["allTargetAnims"][:10]
    assert out_a["maxFromBottom"] < 2 and out_a["fromBottomEnd"] < 2, out_a
    assert out_a["stuckAll"] is True and out_a["stuckEnd"] is True
    assert out_a["turnCount"] == 2 and out_a["topTurnCount"] == 2, out_a
    assert out_a["queuedAtTop"] is True and out_a["warnAtTop"] is True

    # (b) Scrolled into first segment's work output: summary clamped in view, no sweep, stays unstuck.
    draw_and_settle(page, timeline.history(1))
    build_queued_segments(page, n0=5)
    page.eval("""(() => {
      const work = [...log.children].find(n => n.matches('.work.cmds'));
      work.open = true;
      for (const s of work.querySelectorAll('.step')) s.open = true;
      window.__workSummary = work.querySelector('.step > summary');
      window.__queuedEl = log.querySelector(':scope > .you.queued');
      window.__warnEl = log.querySelector(':scope > .note.transport-warning');
      return true;
    })()""")
    assert page.eval("Boolean(window.__workSummary && window.__workSummary.getBoundingClientRect().height > 0)")

    y_offset = page.eval("Math.min(420, Math.round(log.clientHeight * 0.62))")
    placed = page.eval(f"__scrollTest.anchorInElement(window.__workSummary, {y_offset})")
    assert placed and placed["inTarget"], placed
    assert placed["stuck"] is False and placed["near"] is False, placed

    out_b = page.eval(r"""
      (async () => {
        const st = window.__scrollTest;
        const warn = window.__warnEl;
        const warnBefore = warn.getBoundingClientRect();
        const b0 = log.getBoundingClientRect();
        const warnVisibleBefore = warnBefore.bottom > b0.top && warnBefore.top < b0.bottom;
        const warnTopBefore = warnBefore.top;

        show({ type: "turn_end", status: "replied" });
        const measureState = () => {
          const kids = [...log.children];
          const qIdx = kids.indexOf(window.__queuedEl);
          const boxA = kids.slice(0, qIdx).find((n) => n.matches('details.turn'));
          const br = log.getBoundingClientRect();
          const summary = boxA ? boxA.querySelector(':scope > summary') : null;
          const sr = summary ? summary.getBoundingClientRect() : null;
          const wr = warn.getBoundingClientRect();
          return {
            hasBoxA: Boolean(boxA), summaryTop: sr ? sr.top : null, summaryBottom: sr ? sr.bottom : null,
            summaryText: summary ? summary.textContent : '',
            logTop: br.top, logBottom: br.bottom, clientHeight: log.clientHeight,
            warnConnected: warn.isConnected && warn.parentNode === log,
            warnDelta: wr.top - warnTopBefore,
            warnVisibleNow: wr.bottom > br.top && wr.top < br.bottom,
            anims: st.runningAnims(".say, .you, .note, .transport-warning"),
            motionAnims: st.motionAnims(".say, .you, .note, .transport-warning"),
            stuck: view.stuck, near: nearBottom(),
          };
        };
        const m0 = measureState();
        const allAnims = [...m0.anims];
        await st.raf(2);
        const m2 = measureState();
        allAnims.push(...m2.anims);
        const start = performance.now();
        const motionList = [...m0.motionAnims, ...m2.motionAnims];
        while (performance.now() - start < 400) {
          await st.raf(1);
          allAnims.push(...st.runningAnims(".say, .you, .note, .transport-warning"));
          motionList.push(...st.motionAnims(".say, .you, .note, .transport-warning"));
        }
        const mEnd = measureState();
        return {
          m0, m2, mEnd, allAnims, motionList, stuck: view.stuck, near: nearBottom(),
          warnVisibleBefore, warnVisibleAfter: mEnd.warnVisibleNow, warnDeltaEnd: mEnd.warnDelta,
          turnCount: document.querySelectorAll('details.turn').length,
        };
      })()
    """)
    assert out_b["turnCount"] == 2, out_b
    assert out_b["allAnims"] == [] and out_b["motionList"] == [], (
        f"sweep animations seen: {out_b['allAnims'][:5]} / {out_b['motionList'][:5]}")
    assert out_b["stuck"] is False and out_b["near"] is False
    for label, snap in (("immediate", out_b["m0"]), ("after2", out_b["m2"]), ("end", out_b["mEnd"])):
        assert snap["hasBoxA"] is True, (label, snap)
        assert snap["summaryTop"] >= snap["logTop"] and snap["summaryBottom"] <= snap["logBottom"], (
            f"{label}: summary outside log viewport: {snap}")
        assert snap["summaryText"].startswith("Worked"), (label, snap)
        assert snap["warnConnected"] is True and snap["stuck"] is False and snap["near"] is False, (label, snap)


# ----------------------------------------------------------------------------------------------------------------------
# 10. History replay layout and scroll unchanged


def work_turns_history(count=3):
    events = []
    for i in range(count):
        at = 1732500000 + i * 180
        events.extend([
            {"type": "user", "n": i, "at": at, "text": f"Question {i + 1} about the project"},
            {"type": "assistant", "at": at + 1, "text": f"Checking {i + 1} before running tools."},
            {"type": "tool", "name": "bash", "args": {"command": f"echo step {i + 1}"},
             "ok": True, "status": "0.1s", "output": f"result {i + 1}", "at": at + 2},
            {"type": "assistant", "at": at + 3, "text": f"Final answer {i + 1} with details."},
            {"type": "turn_end", "at": at + 4, "status": "done"},
        ])
    return events


@MEDIA_PARAMS
def test_history_replay_layout_and_scroll_unchanged(page, tmp_path, media):
    open_live_session(page, tmp_path)
    set_media(page, media)
    events = work_turns_history(3)
    expected_raws = [e["text"] for e in events if e["type"] == "assistant"]

    # Non-deferred replay: lands at bottom, settles flags, then re-replay is idempotent.
    draw_and_settle(page, events, False, {"deferScroll": False})
    first = page.eval("__scrollTest.snapshotSay()")
    assert first["raws"] == expected_raws, first["raws"]
    assert first["turnCount"] == 3 and first["liveTurnCount"] == 0, first
    assert len(first["footTimes"]) == 3 and all(t and t[0] for t in first["footTimes"]), first["footTimes"]
    assert first["footCount"] == 3
    flags1 = page.eval("({ replaying: view.replaying, ds: log.dataset.replaying ?? null, stuck: view.stuck, "
                       "fromBottom: fromBottom(), anims: __scrollTest.runningAnims('.say, .you, .note') })")
    assert flags1["replaying"] is False and flags1["ds"] is None, flags1
    assert flags1["stuck"] is True and flags1["fromBottom"] < 2 and flags1["anims"] == [], flags1

    draw_and_settle(page, events, False, {"deferScroll": False})
    second = page.eval("__scrollTest.snapshotSay()")
    assert second["raws"] == expected_raws and second["raws"] == first["raws"]
    assert second["turnCount"] == first["turnCount"] and second["heights"] == first["heights"]
    assert second["footTimes"] == first["footTimes"] and second["footCount"] == 3
    flags2 = page.eval("({ replaying: view.replaying, ds: log.dataset.replaying ?? null, "
                       "anims: __scrollTest.runningAnims('.say, .you, .note') })")
    assert flags2 == {"replaying": False, "ds": None, "anims": []}, flags2

    # Deferred replay: must not jump to bottom synchronously or over subsequent frames.
    page.eval("view.stuck = false; true")
    page.eval("log.scrollTop = Math.min(200, log.scrollHeight - log.clientHeight); true")
    page.eval("__scrollTest.raf(3)")
    page.eval("view.stuck = false; true")
    deferred = page.eval(r"""
      (async () => {
        const st = window.__scrollTest;
        drawHistory(__EVENTS__, false, { deferScroll: true });
        const immediateTop = log.scrollTop;
        const snapImmediate = st.snapshotSay();
        await st.raf(3);
        const after2 = log.scrollTop;
        await st.delay(300);
        return {
          immediateTop, after2, after300: log.scrollTop,
          snapImmediate, snapLater: st.snapshotSay(),
          stuck: view.stuck, replaying: view.replaying, ds: log.dataset.replaying ?? null,
          anims: st.runningAnims('.say, .you, .note'),
        };
      })()
    """.replace("__EVENTS__", json.dumps(events)))
    assert deferred["replaying"] is False and deferred["ds"] is None and deferred["stuck"] is False
    assert deferred["snapImmediate"]["raws"] == expected_raws
    assert deferred["snapImmediate"]["turnCount"] == 3 and deferred["snapImmediate"]["footCount"] == 3
    assert deferred["snapLater"]["heights"] == deferred["snapImmediate"]["heights"]
    assert abs(deferred["after2"] - deferred["immediateTop"]) <= 1
    assert abs(deferred["after300"] - deferred["immediateTop"]) <= 1, (
        f"deferred replay drifted scroll: {deferred['immediateTop']} -> {deferred['after2']} -> {deferred['after300']}")
    assert deferred["anims"] == []

    # Replay while a turn is still busy: live line present, re-replay idempotent, flags clean.
    busy_events = events[:9] + [
        {"type": "user", "n": 3, "at": 1732501000, "text": "Busy turn still running"},
        {"type": "assistant", "at": 1732501001, "text": "Partial busy answer before more work."},
        {"type": "tool", "name": "bash", "args": {"command": "echo active"}, "ok": True,
         "output": "active output", "active": True, "at": 1732501002, "call_id": "busy-tool-1"},
    ]
    expected_busy_raws = [e["text"] for e in busy_events if e["type"] == "assistant"]
    draw_and_settle(page, busy_events, True, {"deferScroll": False})
    busy1 = page.eval("__scrollTest.snapshotSay()")
    assert busy1["raws"] == expected_busy_raws and busy1["liveTurnCount"] == 1, busy1
    draw_and_settle(page, busy_events, True, {"deferScroll": False})
    busy2 = page.eval("__scrollTest.snapshotSay()")
    assert busy2["raws"] == expected_busy_raws and busy2["raws"] == busy1["raws"]
    assert busy2["turnCount"] == busy1["turnCount"] and busy2["liveTurnCount"] == 1
    bflags = page.eval("({ replaying: view.replaying, ds: log.dataset.replaying ?? null, "
                       "paced: view.paced.size, anims: __scrollTest.runningAnims('.say, .you, .note') })")
    assert bflags == {"replaying": False, "ds": None, "paced": 0, "anims": []}, bflags


# ----------------------------------------------------------------------------------------------------------------------
# 11. No FLIP animation and constant scrollTop over 450 ms after turn_end handler returns


@MEDIA_PARAMS
def test_turn_end_no_flip_animation_and_constant_scrolltop_over_450ms(page, tmp_path, media):
    open_live_session(page, tmp_path)
    set_media(page, media)
    draw_and_settle(page, timeline.history(3))
    start_live_turn(page, n=3, text="Segmented work then final answer.")

    comment_a = long_reply(4, "pre11")
    page.eval(f"show({{type: 'text', delta: {json.dumps(comment_a)}}}); true")
    finish_reply_pacing(page)
    page.eval("""show({type: "tool_start", name: "bash", call_id: "c11", args: {command: "echo eleven"}});
                 show({type: "tool_end", name: "bash", call_id: "c11", ok: true, status: "0.1s",
                       output: "eleven out"}); true""")
    final_b = long_reply(10, "post11")
    page.eval(f"__scrollTest.streamDrip({json.dumps(final_b)}, 32, 28)")
    finish_reply_pacing(page)

    page.eval("window.__targetEl = [...document.querySelectorAll('#log > .say')].pop(); true")
    placed = page.eval("__scrollTest.anchorInElement(window.__targetEl)")
    assert placed and placed["inTarget"] and placed["inSay"], placed
    assert placed["stuck"] is False and placed["near"] is False, placed

    outcome = page.eval(r"""
      (async () => {
        const st = window.__scrollTest;
        const scrollBefore = log.scrollTop;
        show({ type: "turn_end", status: "replied" });
        const afterHandler = log.scrollTop;
        let maxScrollDiff = 0, maxAnims = 0, maxAnchorDelta = 0;
        const anims = [];
        let frames = 0;
        const start = performance.now();
        while (performance.now() - start < 450) {
          await st.raf(1);
          frames += 1;
          maxScrollDiff = Math.max(maxScrollDiff, Math.abs(log.scrollTop - afterHandler));
          const running = st.runningAnims(".you, .say, .note");
          maxAnims = Math.max(maxAnims, running.length);
          if (running.length) anims.push(...running);
          const m = st.measureAnchor();
          if (m.delta !== null) maxAnchorDelta = Math.max(maxAnchorDelta, Math.abs(m.delta));
        }
        return { scrollBefore, afterHandler, maxScrollDiff, maxAnims, anims, frames, maxAnchorDelta,
                 stuck: view.stuck };
      })()
    """)
    assert outcome["frames"] >= 5, outcome
    assert abs(outcome["afterHandler"] - outcome["scrollBefore"]) > 10, (
        f"expected handler to adjust scrollTop for non-vacuous test: {outcome}")
    assert outcome["maxScrollDiff"] <= 0.01, f"scrollTop drifted after handler: {outcome}"
    assert outcome["maxAnims"] == 0 and outcome["anims"] == [], outcome["anims"][:5]
    assert outcome["maxAnchorDelta"] <= PX_TOLERANCE, outcome
    assert outcome["stuck"] is False


# ----------------------------------------------------------------------------------------------------------------------
# Probing zones from Audit: mobile overflow-anchor, live summary text node detach, whitespace gap


def test_mobile_viewport_large_work_above_answer_keeps_position(page, tmp_path):
    open_live_session(page, tmp_path)
    set_media(page, STILL)
    page.set_viewport(390, 460)
    try:
        draw_and_settle(page, timeline.history(3))
        start_live_turn(page, n=3, text="Mobile turn with tall intermediate work then answer.")
        cid = "m-tool-1"
        out = chr(10).join(f"mobile output line {i}" for i in range(90))
        page.eval(f"""show({{type: "tool_start", name: "bash", call_id: "{cid}", args: {{command: "echo mob"}}}});
                      show({{type: "tool_output", call_id: "{cid}", delta: {json.dumps(out + chr(10))}}});
                      show({{type: "tool_end", name: "bash", call_id: "{cid}", ok: true, status: "0.2s",
                             output: {json.dumps(out)}}}); true""")
        page.eval(f"show({{type: 'text', delta: {json.dumps(long_reply(9, 'mobmid'))}}}); true")
        page.eval("show({type: 'block_end'}); true")
        page.wait_for("view.paced.size === 0", timeout=10)
        page.eval("""show({type: "tool_start", name: "bash", call_id: "m-tool-2", args: {command: "echo mob2"}});
                     show({type: "tool_end", name: "bash", call_id: "m-tool-2", ok: true, status: "0.1s",
                           output: "mob2 done"}); true""")
        final_text = long_reply(9, "mobfinal")
        page.eval(f"show({{type: 'text', delta: {json.dumps(final_text)}}}); show({{type: 'block_end'}}); true")
        page.wait_for("view.paced.size === 0 && !log.querySelector('.fresh')", timeout=10)
        page.eval("__scrollTest.raf(3)")

        assert page.eval("innerWidth") == 390 and page.eval("log.clientHeight") > 60
        page.eval("""window.__targetEl = [...document.querySelectorAll('#log > .say')]
                     .find(s => s.dataset.raw && s.dataset.raw.includes('mobfinal')); true""")
        assert page.eval("Boolean(window.__targetEl)")
        placed = page.eval("__scrollTest.anchorInElement(window.__targetEl)")
        assert placed and placed["inTarget"] and placed["inSay"], placed
        assert placed["stuck"] is False and placed["near"] is False, placed

        outcome = page.eval(r"""
          (async () => {
            const st = window.__scrollTest;
            show({ type: "turn_end", status: "replied" });
            const m0 = st.measureAnchor();
            await st.raf(2);
            const m2 = st.measureAnchor();
            let maxAbs = Math.max(Math.abs(m0.delta), Math.abs(m2.delta));
            const start = performance.now();
            while (performance.now() - start < 300) {
              await st.raf(1);
              const m = st.measureAnchor();
              if (m.delta !== null) maxAbs = Math.max(maxAbs, Math.abs(m.delta));
            }
            const mEnd = st.measureAnchor();
            return { m0, m2, mEnd, maxAbs, stuck: view.stuck, anims: st.runningAnims(".say, .you, .note") };
          })()
        """)
        for key in ("m0", "m2", "mEnd"):
            m = outcome[key]
            assert m["inViewport"] is True and m["height"] > 0, (key, m)
            assert abs(m["delta"]) <= PX_TOLERANCE, f"mobile {key}: {m}"
        assert outcome["maxAbs"] <= PX_TOLERANCE, f"mobile max delta over 300ms: {outcome['maxAbs']}"
        assert outcome["stuck"] is False and outcome["anims"] == []
    finally:
        page.set_viewport(1280, 860)


def test_reading_live_summary_text_node_detached_by_fold(page, tmp_path):
    open_live_session(page, tmp_path)
    set_media(page, STILL)
    ensure_helpers(page)
    # Shrink #log height so an open .turn.live's summary can sit at log.top + 32 with content (.body) below it.
    chrome_h = page.eval("innerHeight - log.clientHeight")
    target_inner_h = int(round(150 + chrome_h))
    page.set_viewport(1100, target_inner_h)
    try:
        draw_and_settle(page, timeline.history(3))
        start_live_turn(page, n=3, text="Read the working summary itself.")
        desc = ("Tracing the work summary text so it reaches across the reading column "
                "for anchor verification purposes")
        body_out = "\n".join(f"summary body line {i}" for i in range(80)) + "\n"
        page.eval(f"""show({{type: "tool_start", name: "bash", call_id: "sum-1",
                          args: {{command: "echo summary-anchor", description: {json.dumps(desc)}}}}});
                      show({{type: "tool_output", call_id: "sum-1",
                             delta: {json.dumps(body_out)}}});
                      show({{type: "tool_start", name: "bash", call_id: "sum-2",
                          args: {{command: "echo summary-anchor-two"}}}});
                      show({{type: "tool_output", call_id: "sum-2",
                             delta: {json.dumps(body_out)}}}); true""")
        page.eval("""(() => {
          const live = document.querySelector('.turn.live');
          live.open = true;
          for (const s of live.querySelectorAll('.step')) s.open = true;
          const body = live.querySelector(':scope > .body');
          body.scrollTop = 0;
          return true;
        })()""")
        assert page.eval("document.querySelector('.turn.live > .body').clientHeight > 80")
        assert page.eval("document.querySelector('.turn.live > .body').scrollHeight > "
                         "document.querySelector('.turn.live > .body').clientHeight")

        page.eval("window.__targetEl = document.querySelector('.turn.live > summary'); true")
        placed = page.eval("__scrollTest.anchorInElement(window.__targetEl)")
        assert placed and placed["inTarget"], f"did not anchor inside live summary: {placed}"
        assert page.eval("window.__anchor.node.parentElement.closest('summary') === window.__targetEl")
        assert placed["stuck"] is False and placed["near"] is False, placed

        outcome = page.eval(r"""
          (async () => {
            const st = window.__scrollTest;
            const summary = window.__targetEl;
            const box = summary.parentElement;
            const ownerTop = box.getBoundingClientRect().top;
            const textNode = window.__anchor.node;
            show({ type: "turn_end", status: "replied" });
            const measureSummary = () => {
              const sr = summary.getBoundingClientRect();
              const b = log.getBoundingClientRect();
              return { top: sr.top, height: sr.height, deltaFromOwnerTop: sr.top - ownerTop,
                       deltaFromSummarySaved: sr.top - window.__summarySavedTop,
                       inLogViewport: sr.height > 0 && sr.top >= b.top && sr.bottom <= b.bottom,
                       textNodeConnected: textNode.isConnected, scrollTop: log.scrollTop };
            };
            window.__summarySavedTop = summary.getBoundingClientRect().top;
            const s0 = measureSummary();
            await st.raf(2);
            const s2 = measureSummary();
            await st.delay(300);
            const sEnd = measureSummary();
            return { s0, s2, sEnd, stuck: view.stuck, boxIsTurn: box.matches('details.turn:not(.live)'),
                     summaryText: summary.textContent, anims: st.runningAnims(".say, .you, .note") };
          })()
        """)
        assert outcome["boxIsTurn"] is True, outcome
        assert outcome["s0"]["textNodeConnected"] is False, (
            "precondition failed: summary text node should be detached by head.replaceChildren")
        for key in ("s0", "s2", "sEnd"):
            s = outcome[key]
            assert s["inLogViewport"] is True and s["height"] > 0, (key, s)
            assert abs(s["deltaFromOwnerTop"]) <= PX_TOLERANCE, (
                f"{key}: summary shifted from ownerTop by {s['deltaFromOwnerTop']:.3f}px (top={s['top']})")
        assert outcome["stuck"] is False and outcome["anims"] == []
    finally:
        page.set_viewport(1280, 860)


def test_whitespace_gap_at_reading_point_falls_back_to_element_anchor(page, tmp_path):
    open_live_session(page, tmp_path)
    set_media(page, STILL)
    draw_and_settle(page, timeline.history(2))
    start_live_turn(page, n=2, text="Reply containing a horizontal rule gap to land on.")
    page.eval("""show({type: "tool_start", name: "bash", call_id: "hr-tool",
                      args: {command: "echo hr-work"}});
                 show({type: "tool_end", name: "bash", call_id: "hr-tool", ok: true, status: "0.1s",
                       output: "hr work output"}); true""")

    para_a = "Opening paragraph before the rule. " + " ".join(f"alpha{k}" for k in range(18)) + "."
    para_tail = long_reply(10, "afterhr")
    reply_with_hr = para_a + "\n\n---\n\n" + para_tail
    page.eval(f"show({{type: 'text', delta: {json.dumps(reply_with_hr)}}}); show({{type: 'block_end'}}); true")
    page.wait_for("view.paced.size === 0 && !log.querySelector('.fresh')", timeout=10)
    page.eval("__scrollTest.raf(3)")
    assert page.eval("Boolean(log.querySelector('#log > .say hr, .say hr'))")

    # Position <hr> under (readingX, log.top + 32) until caretRangeFromPoint hits a non-text container.
    positioned = page.eval(r"""
      (async () => {
        const st = window.__scrollTest;
        const hr = document.querySelector('#log .say hr') || document.querySelector('.say hr');
        const { x, y } = st.readingPoint(32);
        for (let attempt = 0; attempt < 30; attempt++) {
          const r = hr.getBoundingClientRect();
          const center = (r.top + r.bottom) / 2;
          log.scrollTop += (center - (log.getBoundingClientRect().top + 32)) + (attempt % 3 - 1);
          await st.raf(3);
          const hit = document.caretRangeFromPoint(x, y);
          if (hit && hit.startContainer.nodeType !== Node.TEXT_NODE) {
            // Independent element fallback: first #log child with bottom > bounds.top + 4.
            const bounds = log.getBoundingClientRect();
            const el = [...log.children].find((n) => n.getBoundingClientRect().bottom > bounds.top + 4);
            return {
              found: true, attempt, containerType: hit.startContainer.nodeType,
              containerTag: hit.startContainer.tagName || '',
              fallbackTag: el ? el.tagName : null, fallbackCls: el ? el.className : null,
              fallbackIsSay: Boolean(el && el.classList.contains('say')),
              savedElTop: el ? el.getBoundingClientRect().top : null,
              scrollTop: log.scrollTop, fromBottom: fromBottom(), stuck: view.stuck,
            };
          }
        }
        return { found: false };
      })()
    """)
    assert positioned["found"] is True, f"could not land non-text caret hit on <hr> gap: {positioned}"
    assert positioned["fallbackIsSay"] is True, f"element fallback did not resolve to .say: {positioned}"

    outcome = page.eval(r"""
      (async () => {
        const st = window.__scrollTest;
        const targetEl = [...log.children].find(
          (n) => n.getBoundingClientRect().bottom > log.getBoundingClientRect().top + 4);
        const savedElTop = targetEl.getBoundingClientRect().top;
        const scrollBefore = log.scrollTop;
        show({ type: "turn_end", status: "replied" });
        const m = () => {
          const r = targetEl.getBoundingClientRect();
          const b = log.getBoundingClientRect();
          return { top: r.top, height: r.height, delta: r.top - savedElTop,
                   stillInViewport: r.bottom > b.top && r.top < b.bottom, scrollTop: log.scrollTop };
        };
        const m0 = m();
        const anims = [...st.runningAnims(".say, .you, .note")];
        await st.raf(2);
        const m2 = m();
        anims.push(...st.runningAnims(".say, .you, .note"));
        await st.delay(300);
        const mEnd = m();
        anims.push(...st.runningAnims(".say, .you, .note"));
        return { m0, m2, mEnd, scrollBefore, scrollAfter: log.scrollTop, anims, stuck: view.stuck };
      })()
    """)
    for key in ("m0", "m2", "mEnd"):
        m = outcome[key]
        assert m["height"] > 0 and m["stillInViewport"] is True, (key, m)
        assert abs(m["delta"]) <= PX_TOLERANCE, f"element fallback {key}: delta={m['delta']}, {m}"
    assert abs(outcome["scrollAfter"] - outcome["scrollBefore"]) > 5, (
        f"expected non-zero scroll correction on element fallback: {outcome}")
    assert outcome["anims"] == [] and outcome["stuck"] is False
