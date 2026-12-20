"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = fs.readFileSync(process.argv[3], "utf8");
const tick = () => new Promise((resolve) => setImmediate(resolve));
const flush = async (n = 6) => { for (let i = 0; i < n; i++) await tick(); };
const startApp = (b) => vm.runInContext(app.slice(app.indexOf("(async function start()")), b.context);

function browser(render = false) {
  const requests = [], streams = [], shown = [];
  const stored = new Map();
  const localStorage = {
    getItem(key) { const k = String(key); return stored.has(k) ? stored.get(k) : null; },
    setItem(key, value) { stored.set(String(key), String(value)); },
    removeItem(key) { stored.delete(String(key)); },
  };
  // Same tool-card map the page creates in app.js. Extracted show/drawHistory call it before any event.
  const view = { session: null, cwd: "/work", images: [], files: [], commands: [], unfolded: new Set(), state: null,
                 stream: null, overview: null, text: null, tool: null, tools: new Map(),
                 loadingSession: null, failedSession: null, replaying: false, partialLog: false, sentPics: null };
  let visible = [], hash = "";
  const input = { value: "", disabled: false, focus() {} };
  const classList = { add() {}, remove() {}, toggle() {} };   // the page marks what just arrived, for the motion
  const node = { focus() {}, classList, dataset: {}, textContent: "", isContentEditable: false, scrollTop: 0,
                 contains() { return false; }, querySelectorAll() { return []; },
                 setAttribute(k, v) { this[k] = v; }, removeAttribute(k) { delete this[k]; } };
  const context = vm.createContext({
    view, input, console, setTimeout, clearTimeout, AbortController, localStorage,
    queueMicrotask: (fn) => Promise.resolve().then(fn), Event: class { constructor(type) { this.type = type; } },
    dispatchEvent() {}, prefetchModels() {},
    window: {freehandAuthHeaders: () => ({})},
    authURL: (path) => `${path}?ticket=test-ticket`, scheduleAssetTicket() {},
    $: (id) => id === "input" ? input : node,
    api(url, body, options) {
      return new Promise((resolve, reject) => {
        const entry = { url, body, options, signal: options?.signal, resolve, reject, done: false,
                        aborted: false };
        options?.signal?.addEventListener("abort", () => { entry.aborted = true; });
        requests.push(entry);
      });
    },
    fetch() { return Promise.resolve({}); },
    EventSource: class {
      constructor(url) { this.url = url; this.closed = false; streams.push(this); }
      close() { this.closed = true; }
      // A callback already queued by the browser can arrive after close().
      emit(event) { this.onmessage({ data: JSON.stringify(event) }); }
    },
    history: { replaceState(_a, _b, path) { hash = path; }, pushState(_a, _b, path) { hash = path; } },
    location: { pathname: "/" },
    log: { classList, dataset: {}, inert: false, replaceChildren(...nodes) { visible = nodes; },
           append(...nodes) { visible.push(...nodes); }, querySelector() { return null; },
           querySelectorAll() { return []; }, setAttribute(k, v) { this[k] = v; },
           removeAttribute(k) { delete this[k]; }, getAttribute(k) { return this[k]; } },
    welcome: () => "welcome", drawThumbs() {}, grow() {}, setWorking() {}, closeDrawer() {}, hidePopup() {},
    markSeen() {}, drawSessions() {}, refreshChanged() {}, applyTheme() {}, drawModel() {}, drawRetry() {},
    atWork: (state) => Boolean(state && (state.busy || state.elsewhere)), URLSearchParams,
    closeBlocks() {}, endGroup() {}, foldTurn() {}, toBottom() {}, ensureLive() {}, foldLive() {},
    nearBottom: () => true, syncLatest() {}, syncOutbox() {}, removeWaiting() {}, pendingAttachments: () => [],
    add(node) { visible.push(node); return node; },
    userNode(event) { return { ...event, dataset: {}, classList }; },
    setState(state) { view.state = state; }, syncModels() {},
    setChanges(data) { view.changes = data; },
    setStopping(on) { if (view.state) view.state = { ...view.state, stopping: Boolean(on && view.state.busy) }; },
    drawHistory(events) { visible = Array.from(events); },
    show(event) { shown.push(event); visible.push(event); if (event.state) view.state = event.state; },
    getComputedStyle: () => ({ colorScheme: "light" }),
    document: { hidden: false, hasFocus: () => true, activeElement: undefined,
                documentElement: { dataset: {}, lang: "en", classList },
                querySelector() { return null; }, getElementById() { return null; },
                querySelectorAll() { return []; } },   // no menu is open over the page
    dialog: { open: false }, notice() {}, guard: (fn) => (...args) => fn(...args),
    addEventListener() {}, backlog: { at: -1 },
    // the page's motion, which this stand-in for it does without
    clipTitle: (text) => String(text || "").split("\n")[0], freshly() {}, settle: (change) => change(),
  });
  vm.runInContext(app.slice(app.indexOf("const recall ="), app.indexOf("view.folded =")), context);
  vm.runInContext(app.slice(app.indexOf("async function loadOverview("), app.indexOf("const SHOWN =")), context);
  vm.runInContext(app.slice(app.indexOf("function hasDraft("), app.indexOf("// Status takes precedence")), context);
  // The sidebar poll reads the page's warming state and refreshes it beside the overview.
  vm.runInContext(app.slice(app.indexOf("let warmRows = new Map()"),
                            app.indexOf("function sessionRow(")), context);
  vm.runInContext(app.slice(app.indexOf("const at ="), app.indexOf("const withTicket")), context);
  vm.runInContext(app.slice(app.indexOf("const keepAliveMoney ="),
                            app.indexOf('window.addEventListener("pagehide"')), context);
  vm.runInContext(app.slice(app.indexOf("// ---- sessions"), app.indexOf("// ---- the composer")), context);
  if (render) {
    const end = app.indexOf("// ---- state: the header");
    assert.ok(end > 0, "the end of the rendering code is not where it was");   // a slice to -1 ran the whole file
    vm.runInContext(app.slice(app.indexOf("const FOLDS_LIVE ="), end), context);
  }

  function request(url) {
    const r = requests.find((entry) => entry.url === url && !entry.done);
    assert.ok(r, `missing request: ${url}`);
    r.done = true;
    r.rejectWith = (err) => r.reject(err);
    return r;
  }
  const data = (id, cwd = "/work", busy = false) => ({ state: { id, cwd, busy }, history: render ? [] : [id],
                                                       asset_ticket: "test-ticket" });
  async function answer(id, cwd = "/work", busy = false) {
    request(`/api/sessions/${id}`).resolve(data(id, cwd, busy));
    await tick();
  }
  function greet(stream, id, busy = false) {
    stream.emit({ type: "hello", state: { id, cwd: "/work", busy } });
  }
  async function open(id, busy = false) {
    const pending = context.openSession(id);
    await answer(id, "/work", busy);
    greet(streams.at(-1), id, busy);
    await pending;
    return streams.at(-1);
  }
  return { context, view, requests, streams, shown, request, answer, greet, open, data,
           visible: () => visible, users: () => visible.filter((node) => node.type === "user"), hash: () => hash };
}

const overviewOf = (cwd, sessions = [], extra = {}) => ({
  cwd, projects: [{ path: cwd, name: "Project", count: sessions.length, sessions }], ...extra,
});

const cases = {
  async overview_stale_passive() {
    const b = browser();
    const state = (cwd, extra = {}) => ({ cwd, projects: [], ...extra });
    const toA = b.context.loadOverview("/A");
    b.request("/api/state?cwd=%2FA").resolve(state("/A"));
    await toA;
    assert.equal(b.view.cwd, "/A");
    assert.equal(b.context.localStorage.getItem("freehand.cwd"), "/A");

    // A no-argument refresh started in A is still in flight when the person moves to B.
    const stalePassive = b.context.loadOverview();
    const passiveA = b.request("/api/state?cwd=%2FA");
    const toB = b.context.loadOverview("/B");
    b.request("/api/state?cwd=%2FB").resolve(state("/B"));
    await toB;
    assert.equal(b.view.cwd, "/B");
    assert.equal(b.context.localStorage.getItem("freehand.cwd"), "/B");

    passiveA.resolve(state("/A"));
    await stalePassive;
    assert.equal(b.view.cwd, "/B", "a stale passive refresh must not move the folder back to A");
    assert.equal(b.view.overview.cwd, "/B");
    assert.equal(b.context.localStorage.getItem("freehand.cwd"), "/B");

    // An older explicit lookup of A arriving after explicit B cannot replace B either.
    const olderA = b.context.loadOverview("/A");
    const explicitA = b.request("/api/state?cwd=%2FA");
    const newerB = b.context.loadOverview("/B");
    b.request("/api/state?cwd=%2FB").resolve(state("/B", { newer: true }));
    await newerB;
    assert.equal(b.view.cwd, "/B");
    explicitA.resolve(state("/A"));
    await olderA;
    assert.equal(b.view.cwd, "/B", "an older explicit lookup must not replace the confirmed folder");
    assert.equal(b.view.overview.newer, true);
    assert.equal(b.context.localStorage.getItem("freehand.cwd"), "/B");
  },
  async overview_passive_queued() {
    const b = browser();
    const state = (cwd, extra = {}) => ({ cwd, projects: [], ...extra });
    const toA = b.context.loadOverview("/A");
    b.request("/api/state?cwd=%2FA").resolve(state("/A"));
    await toA;
    const stateCalls = () => b.requests.filter((r) => r.url.startsWith("/api/state")).map((r) => r.url);
    const before = stateCalls().length;

    const toB = b.context.loadOverview("/B");
    const pendingB = b.request("/api/state?cwd=%2FB");
    const first = b.context.loadOverview();
    const second = b.context.loadOverview();
    await flush();
    assert.deepEqual(stateCalls().slice(before), ["/api/state?cwd=%2FB"],
      "passive refreshes must not fetch the old folder while B is pending");

    pendingB.resolve(state("/B"));
    await toB;
    await flush();
    const trailing = state("/B", { trailing: true });
    b.request("/api/state?cwd=%2FB").resolve(trailing);
    const results = await Promise.all([first, second]);
    assert.equal(results[0], results[1], "concurrent passive refreshes share one trailing request");
    assert.equal(results[0].trailing, true);
    assert.equal(b.view.cwd, "/B");
    assert.equal(b.view.overview.trailing, true);
    assert.equal(stateCalls().filter((url) => url === "/api/state?cwd=%2FA").length, 1);
    assert.equal(stateCalls().filter((url) => url === "/api/state?cwd=%2FB").length, 2);
  },
  async overview_poll_single_flight() {
    const b = browser();
    Object.assign(b.context, { desktop: { lastFolder: async () => "/A", rememberFolder() {} },
                               withCwd: (path) => path });
    b.context.location.hash = "";
    let poll = null;
    b.context.setInterval = (fn) => { poll = fn; return 0; };
    const startup = startApp(b);
    await flush();
    b.request("/api/state?cwd=%2FA").resolve(overviewOf("/A",
      [{ id: "X", title: "Worker", busy: true, updated: 1 }], { marker: "initial" }));
    await flush();
    b.request("/api/settings").resolve({ values: {} });
    await startup;
    await flush();
    assert.ok(poll, "the page installs its sidebar poll");
    assert.equal(b.view.cwd, "/A");
    assert.equal(b.context.localStorage.getItem("freehand.cwd"), "/A");

    const stateCalls = () => b.requests.filter((r) => r.url.startsWith("/api/state"));
    const before = stateCalls().length;
    poll();
    await flush();
    assert.equal(stateCalls().length, before + 1, "a due poll opens one background GET");
    const held = b.request("/api/state?cwd=%2FA");
    assert.ok(held.signal instanceof AbortSignal);
    for (let i = 0; i < 14; i++) { poll(); await tick(); }
    await flush();
    assert.equal(stateCalls().length, before + 1,
      "ticks during a slow background GET are skipped instead of stacking requests");
    held.resolve(overviewOf("/A", [{ id: "X", title: "Worker", busy: true, updated: 2 }],
                            { marker: "polled" }));
    await flush();
    assert.equal(b.view.overview.marker, "polled", "the polled overview is applied");
    assert.equal(stateCalls().length, before + 1, "settling a poll does not by itself repeat the request");
    assert.equal(b.context.localStorage.getItem("freehand.cwd"), "/A");
    poll();
    await flush();
    assert.equal(stateCalls().length, before + 2, "the next tick polls again once the slot is free");
    b.request("/api/state?cwd=%2FA").resolve(overviewOf("/A",
      [{ id: "X", title: "Worker", busy: true, updated: 3 }], { marker: "next" }));
    await flush();
    assert.equal(b.view.overview.marker, "next");
  },
  async overview_events_coalesce() {
    const b = browser(true);
    const stream = await b.open("A");
    const stateCalls = () => b.requests.filter((r) => r.url.startsWith("/api/state")).map((r) => r.url);
    b.view.projectsShown = 2;
    stream.emit({ type: "title", title: "Renamed" });
    assert.equal(b.view.state.title, "Renamed", "the title event takes effect immediately");
    await flush();
    assert.deepEqual(stateCalls(), ["/api/state?cwd=%2Fwork&projects=2"]);
    const active = b.request("/api/state?cwd=%2Fwork&projects=2");
    stream.emit({ type: "idle", state: { id: "A", cwd: "/work", busy: false, title: "Renamed" } });
    assert.equal(b.view.state.busy, false, "the idle event takes effect immediately");
    await flush();
    assert.equal(stateCalls().length, 1, "a burst during a pending GET does not add a concurrent request");
    b.view.projectsShown = 5;
    stream.emit({ type: "idle", state: { id: "A", cwd: "/work", busy: false, title: "Renamed" } });
    await flush();
    assert.equal(stateCalls().length, 1);
    active.resolve({ cwd: "/work", projects: [], marker: "active" });
    await flush();
    assert.deepEqual(stateCalls(),
      ["/api/state?cwd=%2Fwork&projects=2", "/api/state?cwd=%2Fwork&projects=5"],
      "the burst settles as one trailing GET built from the current query parameters");
    b.request("/api/state?cwd=%2Fwork&projects=5")
      .resolve({ cwd: "/work", projects: [], marker: "trailing" });
    await flush();
    assert.equal(b.view.overview.marker, "trailing", "the trailing response is applied");
    assert.equal(stateCalls().length, 2, "no request follows the single trailing GET");
  },
  async overview_navigation_late() {
    const b = browser(true);
    vm.runInContext(app.slice(app.indexOf("let folderLoad = 0;"), app.indexOf("const newConversation =")),
                    b.context);
    const notes = [];
    b.context.desktop = { notify: (title, body, id) => notes.push({ title, body, id }),
                          attention() {}, rememberFolder() {} };
    b.view.notify = "system";
    b.context.document.hidden = true;
    b.context.document.hasFocus = () => false;
    const openingA = vm.runInContext('openFolder("/A")', b.context);
    await flush();
    b.request("/api/state?cwd=%2FA").resolve(overviewOf("/A",
      [{ id: "X", title: "Background worker", busy: true, updated: 1 }], { marker: "A0" }));
    await openingA;
    assert.equal(b.view.cwd, "/A");
    assert.equal(b.context.localStorage.getItem("freehand.cwd"), "/A");

    const pendingS = b.context.openSession("S");
    b.request("/api/sessions/S").resolve({ state: { id: "S", cwd: "/A", busy: false }, history: [],
                                           asset_ticket: "test-ticket" });
    await flush();
    const stream = b.streams.at(-1);
    stream.emit({ type: "hello", state: { id: "S", cwd: "/A", busy: false } });
    await pendingS;
    stream.emit({ type: "idle", state: { id: "S", cwd: "/A", busy: false } });
    await flush();
    const stateCalls = () => b.requests.filter((r) => r.url.startsWith("/api/state"));
    assert.equal(stateCalls().length, 2, "the idle event starts one background refresh in A");
    const held = b.request("/api/state?cwd=%2FA");
    stream.emit({ type: "title", title: "Still A" });
    await flush();
    assert.equal(stateCalls().length, 2, "an event during the pending refresh queues one trailing read");
    assert.equal(b.view.state.title, "Still A");

    const openingB = vm.runInContext('openFolder("/B")', b.context);
    await flush();
    assert.equal(stateCalls().length, 3, "opening B requests its own overview without waiting for A's GET");
    const wantedB = b.request("/api/state?cwd=%2FB");
    wantedB.resolve(overviewOf("/B", [{ id: "S", title: "Open", busy: false, updated: 2 }], { marker: "B0" }));
    await openingB;
    await flush();
    assert.equal(b.view.cwd, "/B");
    assert.equal(b.view.overview.marker, "B0");
    assert.equal(b.context.localStorage.getItem("freehand.cwd"), "/B");

    held.resolve(overviewOf("/A", [{ id: "X", title: "Background worker", busy: false, updated: 3 }],
                            { marker: "late-A" }));
    await flush();
    assert.equal(b.view.cwd, "/B", "a late answer from A must not move the folder back");
    assert.equal(b.view.overview.marker, "B0");
    assert.equal(b.context.localStorage.getItem("freehand.cwd"), "/B");
    assert.equal(notes.length, 0, "a late answer from A must not announce the end of its busy session");
    assert.deepEqual(stateCalls().map((r) => r.url),
      ["/api/state?cwd=%2FA", "/api/state?cwd=%2FA", "/api/state?cwd=%2FB", "/api/state?cwd=%2FB"],
      "the queued trailing read follows the newly opened folder");
    b.request("/api/state?cwd=%2FB")
      .resolve(overviewOf("/B", [{ id: "S", title: "Open", busy: false, updated: 3 }], { marker: "B-trailing" }));
    await flush();
    assert.equal(b.view.overview.marker, "B-trailing");
    assert.equal(b.view.cwd, "/B");
    assert.equal(b.context.localStorage.getItem("freehand.cwd"), "/B");
    assert.equal(notes.length, 0);
  },
  async overview_timeout_recovery() {
    const b = browser(true);
    const timers = new Map();
    let count = 0;
    b.context.setTimeout = (fn, ms) => { const id = ++count; timers.set(id, { fn, ms }); return id; };
    b.context.clearTimeout = (id) => { timers.delete(id); };
    const notes = [];
    b.context.desktop = { notify: (...args) => notes.push(args), attention() {}, rememberFolder() {} };
    b.view.notify = "system";
    b.context.document.hidden = true;
    b.context.document.hasFocus = () => false;
    const pending = b.context.openSession("S");
    b.request("/api/sessions/S").resolve({ state: { id: "S", cwd: "/work", busy: false }, history: [],
                                           asset_ticket: "test-ticket" });
    await flush();
    const stream = b.streams.at(-1);
    stream.emit({ type: "hello", state: { id: "S", cwd: "/work", busy: false } });
    await pending;
    const initial = b.context.loadOverview("/work");
    b.request("/api/state?cwd=%2Fwork").resolve(overviewOf("/work",
      [{ id: "X", title: "Worker", busy: true, updated: 1 }], { marker: "initial" }));
    await initial;
    const stateCalls = () => b.requests.filter((r) => r.url.startsWith("/api/state"));
    assert.equal(b.view.cwd, "/work");

    stream.emit({ type: "idle", state: { id: "S", cwd: "/work", busy: false } });
    await flush();
    assert.equal(stateCalls().length, 2);
    const first = b.request("/api/state?cwd=%2Fwork");
    assert.equal(timers.size, 1, "a background refresh runs under one timer");
    const firstTimer = [...timers.values()][0];
    assert.ok(Number.isFinite(firstTimer.ms) && firstTimer.ms > 0, "the refresh timeout is finite");
    firstTimer.fn();
    assert.equal(first.aborted, true, "the timeout aborts the in-flight background GET");
    await flush();
    assert.equal(timers.size, 0, "the timeout is cleared after it fires");

    stream.emit({ type: "idle", state: { id: "S", cwd: "/work", busy: false } });
    await flush();
    assert.equal(stateCalls().length, 3, "the next event starts a fresh refresh after the timeout");
    const second = b.request("/api/state?cwd=%2Fwork");
    assert.equal(timers.size, 1);
    first.resolve(overviewOf("/work", [{ id: "X", title: "Worker", busy: false, updated: 2 }],
                            { marker: "late-aborted" }));
    await flush();
    assert.equal(b.view.overview.marker, "initial", "a late answer from the aborted GET is ignored");
    assert.equal(b.context.localStorage.getItem("freehand.cwd"), "/work");
    assert.equal(notes.length, 0, "a late answer must not announce a finished session");
    assert.equal(timers.size, 1, "the newer refresh keeps its own timer");
    second.resolve(overviewOf("/work", [{ id: "X", title: "Worker", busy: true, updated: 3 }],
                              { marker: "recovered" }));
    await flush();
    assert.equal(b.view.overview.marker, "recovered");
    assert.equal(timers.size, 0, "the timer is cleared after a successful refresh");

    stream.emit({ type: "idle", state: { id: "S", cwd: "/work", busy: false } });
    await flush();
    const third = b.request("/api/state?cwd=%2Fwork");
    assert.equal(timers.size, 1);
    third.reject(Object.assign(new Error("Aborted"), { name: "AbortError" }));
    await flush();
    assert.equal(timers.size, 0, "the timer is cleared after an aborted refresh fails");
    assert.equal(b.view.overview.marker, "recovered");
    assert.equal(notes.length, 0);
    stream.emit({ type: "idle", state: { id: "S", cwd: "/work", busy: false } });
    await flush();
    assert.equal(stateCalls().length, 5, "a failed refresh releases the slot for the next one");
    b.request("/api/state?cwd=%2Fwork").resolve(overviewOf("/work",
      [{ id: "X", title: "Worker", busy: true, updated: 4 }], { marker: "after-abort" }));
    await flush();
    assert.equal(b.view.overview.marker, "after-abort");
    assert.equal(timers.size, 0, "no timer is left after settling");

    stream.emit({ type: "idle", state: { id: "S", cwd: "/work", busy: false } });
    await flush();
    assert.equal(stateCalls().length, 6);
    const timedOut = b.request("/api/state?cwd=%2Fwork");
    assert.equal(timers.size, 1);
    const timeoutTimer = [...timers.values()][0];
    timeoutTimer.fn();
    assert.equal(timedOut.aborted, true);
    await flush();
    assert.equal(timers.size, 0);
    timedOut.resolve(overviewOf("/work", [{ id: "X", title: "Worker", busy: false, updated: 5 }],
                                { marker: "late-before-next" }));
    await flush();
    assert.equal(b.view.overview.marker, "after-abort",
      "a late answer settling before the next GET is ignored by the aborted request's guard");
    assert.equal(b.context.localStorage.getItem("freehand.cwd"), "/work");
    assert.equal(notes.length, 0, "the late answer must not announce a finished session");
    assert.equal(timers.size, 0, "no timer remains pending after the ignored late answer");

    stream.emit({ type: "idle", state: { id: "S", cwd: "/work", busy: false } });
    await flush();
    assert.equal(stateCalls().length, 7, "the slot stays free after the ignored late answer");
    const applied = b.request("/api/state?cwd=%2Fwork");
    assert.equal(timers.size, 1);
    applied.resolve(overviewOf("/work", [{ id: "X", title: "Worker", busy: false, updated: 6 }],
                               { marker: "actual-idle" }));
    await flush();
    assert.equal(b.view.overview.marker, "actual-idle");
    assert.equal(timers.size, 0);
    assert.equal(notes.length, 1, "the applied busy-to-idle snapshot notifies once");
    assert.equal(notes[0][2], "X", "the notification names the session that finished");
    assert.equal(notes[0][0], "Worker");
    assert.equal(notes[0][3].ok, true);
  },
  async overview_error_keeps_trailing() {
    const b = browser(true);
    const stream = await b.open("A");
    const stateCalls = () => b.requests.filter((r) => r.url.startsWith("/api/state"));
    stream.emit({ type: "idle", state: { id: "A", cwd: "/work", busy: false } });
    await flush();
    assert.equal(stateCalls().length, 1);
    const failed = b.request("/api/state?cwd=%2Fwork");
    stream.emit({ type: "title", title: "Burst title" });
    stream.emit({ type: "idle", state: { id: "A", cwd: "/work", busy: false } });
    await flush();
    assert.equal(stateCalls().length, 1, "events during a pending refresh do not open parallel requests");
    failed.reject(Object.assign(new Error("Failed to fetch"), { name: "TypeError" }));
    await flush();
    assert.deepEqual(stateCalls().map((r) => r.url),
      ["/api/state?cwd=%2Fwork", "/api/state?cwd=%2Fwork"],
      "a failed refresh keeps its one trailing refresh");
    const trailing = b.request("/api/state?cwd=%2Fwork");
    trailing.resolve({ cwd: "/work", projects: [], marker: "trailing-after-error" });
    await flush();
    assert.equal(b.view.overview.marker, "trailing-after-error");
    stream.emit({ type: "idle", state: { id: "A", cwd: "/work", busy: false } });
    await flush();
    assert.equal(stateCalls().length, 3, "later events keep refreshing after an error");
    const later = b.request("/api/state?cwd=%2Fwork");
    later.resolve({ cwd: "/work", projects: [], marker: "later" });
    await flush();
    assert.equal(b.view.overview.marker, "later");
  },
  async startup_overview_keep_and_user_navigation() {
    const fresh = (desktop = null) => {
      const b = browser();
      Object.assign(b.view, { cwd: undefined, overview: null, session: null });
      b.context.desktop = desktop;
      b.context.withCwd = (path) => path;
      b.context.setInterval = () => 0;
      b.context.location.hash = "";
      return b;
    };
    const resolveSettings = (b) => b.request("/api/settings").resolve({ values: {} });
    const loadOpenFolder = (b) => vm.runInContext(
      app.slice(app.indexOf("let folderLoad = 0;"), app.indexOf("const newConversation =")), b.context);

    // (a) clearSession while the initial Desktop no-project state request is held.
    {
      const b = fresh({ lastFolder: async () => null, rememberFolder() {} });
      b.context.localStorage.setItem("freehand.lastSession", JSON.stringify("OLDER"));
      const startup = startApp(b);
      await flush();
      const initial = b.request("/api/state?no_project=1");
      b.context.clearSession();
      initial.resolve({ cwd: null, projects: [], no_project: { path: null, name: "No project", sessions: [] } });
      await flush();
      assert.equal(b.view.session, null, "clearSession during startup must not reopen the remembered session");
      assert.equal(b.view.cwd, null);
      assert.equal(b.view.overview.cwd, null);
      resolveSettings(b);
      await startup;
      assert.equal(b.streams.length, 0);
      assert.equal(b.requests.filter((r) => r.url.startsWith("/api/sessions/")).length, 0);
    }

    // (b) clearSession while desktop.lastFolder() is still pending: the initial overview still runs.
    {
      let releaseFolder;
      const folder = new Promise((resolve) => { releaseFolder = resolve; });
      const b = fresh({ lastFolder: () => folder, rememberFolder() {} });
      const startup = startApp(b);
      await flush();
      b.context.clearSession();
      releaseFolder(null);
      await flush();
      const initial = b.request("/api/state?no_project=1");
      initial.resolve({ cwd: null, projects: [] });
      await flush();
      assert.equal(b.view.session, null);
      assert.equal(b.view.cwd, null);
      assert.notEqual(b.view.overview, null, "the initial overview still loads after clearSession during lastFolder");
      resolveSettings(b);
      await startup;
    }

    // (c) clearSession during the initial request, then the server rejects it (a moved/gone folder):
    // the Desktop fallback still loads No project.
    {
      const b = fresh({ lastFolder: async () => "/saved", rememberFolder() {} });
      const startup = startApp(b);
      await flush();
      const initial = b.request("/api/state?cwd=%2Fsaved");
      b.context.clearSession();
      initial.reject(Object.assign(new Error("That folder is gone"), { httpStatus: 400 }));
      await flush();
      const fallback = b.request("/api/state?no_project=1");
      fallback.resolve({ cwd: null, projects: [] });
      await flush();
      assert.equal(b.view.session, null);
      assert.equal(b.view.cwd, null, "the Desktop fallback still loads No project after clearSession");
      assert.notEqual(b.view.overview, null);
      resolveSettings(b);
      await startup;
    }

    // (d1) openFolder during the held initial overview wins over the remembered folder.
    {
      const b = fresh({ lastFolder: async () => "/A", rememberFolder() {} });
      loadOpenFolder(b);
      const startup = startApp(b);
      await flush();
      const stale = b.request("/api/state?cwd=%2FA");
      const openingB = vm.runInContext('openFolder("/B")', b.context);
      await flush();
      const wantedB = b.request("/api/state?cwd=%2FB");
      stale.resolve({ cwd: "/A", projects: [] });
      await flush();
      assert.equal(b.view.cwd, undefined, "a stale initial overview must not apply while B is pending");
      wantedB.resolve({ cwd: "/B", projects: [] });
      await openingB;
      await flush();
      assert.equal(b.view.cwd, "/B");
      assert.equal(b.view.overview.cwd, "/B");
      assert.equal(b.context.localStorage.getItem("freehand.cwd"), "/B");
      assert.equal(b.requests.filter((r) => r.url === "/api/state?no_project=1").length, 0);
      resolveSettings(b);
      await startup;
      assert.equal(b.view.cwd, "/B");
      assert.equal(b.view.overview.cwd, "/B");
    }

    // (d2) openFolder while desktop.lastFolder() is still pending wins over the remembered folder.
    {
      let releaseFolder;
      const folder = new Promise((resolve) => { releaseFolder = resolve; });
      const b = fresh({ lastFolder: () => folder, rememberFolder() {} });
      loadOpenFolder(b);
      const startup = startApp(b);
      await flush();
      const openingB = vm.runInContext('openFolder("/B")', b.context);
      await flush();
      const wantedB = b.request("/api/state?cwd=%2FB");
      releaseFolder("/A");
      await flush();
      assert.equal(b.requests.some((r) => r.url === "/api/state?cwd=%2FA"), false,
        "startup must not load the remembered folder after the person chose B");
      wantedB.resolve({ cwd: "/B", projects: [] });
      await openingB;
      await flush();
      assert.equal(b.view.cwd, "/B");
      assert.equal(b.view.overview.cwd, "/B");
      resolveSettings(b);
      await startup;
      assert.equal(b.view.cwd, "/B");
    }
  },
  async status_order() {
    const context = vm.createContext({
      localStorage: { getItem() { return null; }, setItem() {} },
      view: { session: null }, document: { hidden: false },
      drafts: { draft: "unfinished", working2: "next turn", fresh: "follow up", spaces: "   " },
      draftImages: { image: [{}] }, draftFiles: { file: [{}] },
    });
    vm.runInContext(app.slice(app.indexOf("const SHOWN ="), app.indexOf("function sessionRow(")), context);
    vm.runInContext(`
      const rows = ["quiet", "draft", "working1", "fresh", "spaces", "working2", "image", "file", "new"]
        .map((id) => ({ id, updated: 100, busy: id.startsWith("working") }));
      seen.fresh = 0;
      const ids = () => orderSessions(rows).map((s) => s.id).join(",");
    `, context);
    const ids = () => vm.runInContext("ids()", context);
    assert.equal(ids(), "working1,working2,fresh,draft,image,file,quiet,spaces,new");
    // Sorting is a view operation, not a mutation of the overview returned by the server.
    assert.equal(vm.runInContext("rows[0].id", context), "quiet");
    vm.runInContext('rows[2].busy = false; seen.working1 = 0', context);
    assert.equal(ids(), "working2,working1,fresh,draft,image,file,quiet,spaces,new");
    vm.runInContext('markSeen("working1", 100)', context);
    assert.equal(ids(), "working2,fresh,draft,image,file,quiet,working1,spaces,new");
    vm.runInContext('view.session = "fresh"', context);
    assert.equal(ids(), "working2,draft,fresh,image,file,quiet,working1,spaces,new");
    vm.runInContext('document.hidden = true', context);
    assert.equal(ids(), "working2,fresh,draft,image,file,quiet,working1,spaces,new");
    vm.runInContext('rows[0].pinned = true; rows[7].pinned = true', context);
    assert.equal(ids(), "working2,fresh,file,draft,image,quiet,working1,spaces,new");
    vm.runInContext('rows[2].busy = true', context);
    assert.equal(ids(), "working1,working2,fresh,file,draft,image,quiet,spaces,new");
  },
  async startup_navigation() {
    const b = browser();
    b.context.location.hash = "";
    let overview;
    Object.assign(b.context, {desktop: null, loadOverview: () => new Promise(resolve => { overview = resolve; }),
      withCwd: (path) => path,
      setInterval() {}});
    const startup = vm.runInContext(app.slice(app.indexOf("(async function start()")), b.context);
    await tick();
    const opening = b.context.openSession("A");
    overview();
    await tick();
    b.request("/api/settings").resolve({values: {}});
    await startup;
    await b.answer("A");
    assert.equal(b.streams.length, 1, "startup must not cancel the conversation the person is opening");
    b.greet(b.streams[0], "A");
    assert.equal(await opening, true);
    assert.equal(b.view.session, "A");
    assert.equal(b.visible().length, 2);
    assert.equal(b.visible()[0], "A");
    assert.equal(b.visible()[1].type, "hello");
  },
  async startup_menu() {
    const b = browser();
    b.context.location.hash = "";
    let dismissed = 0;
    Object.assign(b.context, {desktop: null, loadOverview: async () => {}, withCwd: (path) => path,
      setInterval() {}, hidePopup() { dismissed += 1; }});
    const startup = vm.runInContext(app.slice(app.indexOf("(async function start()")), b.context);
    await tick();
    // The model chip is visible after the overview; settings may still be loading when it is opened.
    dismissed = 0;
    b.context.input.value = "half a message";
    b.request("/api/settings").resolve({values: {}});
    await startup;
    assert.equal(dismissed, 0, "finishing settings must not dismiss a menu opened after the page was ready");
    assert.equal(b.context.input.value, "half a message");
  },
  async parallel_user_echo() {
    const b = browser(true);
    const first = b.context.openSession("A");
    const second = b.context.openSession("A");
    await b.answer("A");
    await b.answer("A");
    for (const stream of b.streams) b.greet(stream, "A");
    await Promise.all([first, second]);
    // One backend event is broadcast once to each connection that the page left open.
    const message = { type: "user", text: "Show me directly.", n: 1, seq: 10 };
    for (const stream of b.streams.filter((s) => !s.closed)) stream.emit(message);
    assert.equal(b.users().length, 1);
    assert.equal(b.streams.filter((s) => !s.closed).length, 1);
  },
  async duplicate_user_event() {
    const b = browser(true);
    const stream = await b.open("A");
    const message = { type: "user", text: "Show me directly.", n: 0, seq: 10 };
    stream.emit(message);
    stream.emit(message);
    assert.equal(b.users().length, 1, "one message delivered twice must produce one bubble");
    stream.emit({ ...message, n: 1, seq: 11 });
    assert.equal(b.users().length, 2, "sending identical text in another turn is a distinct message");
    const queued = { type: "user", text: message.text, queued: true, seq: 12 };
    stream.emit(queued);
    stream.emit(queued);
    assert.equal(b.users().length, 3, "a repeated queued-message event must not add another bubble");
    stream.emit({ ...queued, seq: 13 });
    assert.equal(b.users().length, 4, "two queued messages with identical text must both be kept");
  },
  async user_history_overlap() {
    const b = browser(true);
    const message = { type: "user", text: "Show me directly.", n: 0 };
    const pending = b.context.openSession("A");
    b.request("/api/sessions/A").resolve({ ...b.data("A"), history: [message] });
    await tick();
    const stream = b.streams.at(-1);
    b.greet(stream, "A");
    await pending;
    stream.emit({ ...message, seq: 10 });
    assert.equal(b.users().length, 1, "history and the live echo must share one bubble");
    stream.emit({ ...message, n: 1, seq: 11 });
    assert.equal(b.users().length, 2);
    b.context.drawHistory([message]);
    stream.emit({ ...message, n: 1, seq: 12 });
    assert.equal(b.users().length, 2, "rewinding must allow the new message at that turn index");
    const next = await b.open("B");
    next.emit({ ...message, seq: 10 });
    assert.equal(b.users().length, 1, "message identities belong to their own session");
  },
  async superseded_abort() {
    const b = browser();
    await b.open("A");
    const pendingB = b.context.openSession("B");
    const reqB = b.request("/api/sessions/B");
    assert.ok(reqB.signal instanceof AbortSignal);
    assert.equal(reqB.signal.aborted, false);
    const pendingC = b.context.openSession("C");
    assert.equal(reqB.signal.aborted, true, "switching away must abort the superseded fetch");
    assert.equal(reqB.aborted, true);
    await b.answer("C");
    b.greet(b.streams.at(-1), "C");
    await pendingC;
    reqB.reject(Object.assign(new Error("Aborted"), { name: "AbortError" }));
    assert.equal(await pendingB, false);
    assert.equal(b.view.session, "C");
    assert.equal(b.hash(), "#C");
    assert.equal(b.visible()[0], "C");
    assert.equal(b.streams.length, 2);          // * A closed, C open; B never gets a stream
    assert.equal(b.streams.filter((stream) => !stream.closed).length, 1);
    // * A late response from a superseded request cannot overwrite the chosen session either.
    const pendingD = b.context.openSession("D");
    const reqD = b.request("/api/sessions/D");
    const pendingE = b.context.openSession("E");
    assert.equal(reqD.signal.aborted, true);
    await b.answer("E");
    b.greet(b.streams.at(-1), "E");
    await pendingE;
    reqD.resolve(b.data("D", "/other", true));
    assert.equal(await pendingD, false);
    assert.equal(b.view.session, "E");
    assert.equal(b.hash(), "#E");
    assert.equal(b.view.state.busy, false);
    assert.equal(b.visible()[0], "E");
    assert.equal(b.streams.filter((stream) => !stream.closed).length, 1);
  },
  async chunked_replay_cancel() {
    const b = browser(true);
    const events = Array.from({ length: 96 }, (_, i) => ({ type: "user", n: i, text: `turn ${i}`, at: i + 1 }));
    const replay = b.context.drawHistory(events, false, { chunked: true, chunkMs: -1 });
    assert.equal(b.view.replaying, true);
    assert.equal(b.context.log.dataset.replaying, "1");
    assert.equal(b.context.log.inert, true);
    b.context.cancelHistoryReplay();
    assert.equal(await replay, false);
    const stopped = b.visible().length;
    assert.ok(stopped > 0 && stopped < events.length,
      "the synchronous slice stops partway before the replay completes");
    assert.equal(b.view.replaying, false);
    await tick();
    assert.equal(b.visible().length, stopped, "a canceled replay must not append more chunks");
  },
  async failed_load_recovery() {
    const b = browser();
    await b.open("A");
    b.context.input.value = "draft in A";
    b.context.keepDraft();
    const failed = b.context.openSession("B").catch((err) => err);
    const reqB = b.request("/api/sessions/B");
    reqB.reject(Object.assign(new Error("B failed"), { httpStatus: 500 }));
    const outcome = await failed;
    assert.equal(outcome.message, "B failed");
    assert.equal(b.view.loadingSession, null);
    assert.equal(b.view.failedSession, "B");
    assert.equal(b.view.session, null);
    assert.equal(b.streams.filter((stream) => !stream.closed).length, 0);
    const retry = b.context.openSession("B");
    await b.answer("B");
    b.greet(b.streams.at(-1), "B");
    assert.equal(await retry, true);
    assert.equal(b.view.session, "B");
    assert.equal(b.view.failedSession, null);
    assert.equal(b.view.loadingSession, null);
    assert.equal(b.streams.filter((stream) => !stream.closed).length, 1);
    await b.open("A");
    assert.equal(b.context.input.value, "draft in A", "the draft of the original session survives a failure");
    assert.equal(b.view.session, "A");
  },
  async sent_pics_leaks() {
    const b = browser(true);
    await b.open("A");
    b.view.sentPics = ["data:image/png;base64,AAA"];
    await b.open("B");
    assert.equal(b.view.sentPics, null, "a non-carry switch clears the pending sent pictures");
    let stream = b.streams.at(-1);
    stream.emit({ type: "user", n: 0, text: "plain in B", seq: 20 });
    assert.equal(b.users().length, 1);
    assert.equal(b.users()[0].pics, undefined);
    b.view.sentPics = ["data:image/png;base64,BBB"];
    stream.emit({ type: "user", n: 0, text: "plain in B", seq: 20 });
    assert.equal(b.view.sentPics, null, "a duplicate user echo consumes pending sent pictures");
    stream.emit({ type: "user", n: 1, text: "text only after duplicate", seq: 21 });
    assert.equal(b.users().length, 2);
    assert.equal(b.users()[1].pics, undefined);
    const pendingC = b.context.openSession("C");
    b.request("/api/sessions/C").resolve({ ...b.data("C"), job_seq: 10 });
    await tick();
    stream = b.streams.at(-1);
    stream.emit({ type: "hello", state: { id: "C", cwd: "/work", busy: false }, jobs_resync: true, seq: 10 });
    await tick();
    const snap = b.request("/api/sessions/C");
    stream.emit({ type: "user", n: 0, text: "dup during resync", seq: 10 });
    b.view.sentPics = ["data:image/png;base64,CCC"];
    snap.resolve({ ...b.data("C"), job_seq: 10,
                   history: [{ type: "user", n: 0, text: "dup during resync", at: 1 }] });
    await pendingC;
    assert.equal(b.view.sentPics, null, "a duplicate drained after resync clears pending sent pictures");
    stream.emit({ type: "user", n: 1, text: "text only after resync", seq: 11 });
    assert.equal(b.users().length, 2);
    assert.equal(b.users()[1].text, "text only after resync");
    assert.equal(b.users()[1].pics, undefined);
  },
  async jobs_resync_pending_drain() {
    const b = browser(true);
    const pending = b.context.openSession("A");
    b.request("/api/sessions/A").resolve({ ...b.data("A"), job_seq: 12 });
    await tick();
    assert.equal(b.view.session, "A");
    b.context.input.value = "draft kept";
    b.context.keepDraft();
    const stream = b.streams.at(-1);
    stream.emit({ type: "hello", state: { id: "A", cwd: "/work", busy: false }, jobs_resync: true, seq: 12 });
    await tick();
    const snapshot = b.request("/api/sessions/A");
    stream.emit({ type: "user", n: 0, text: "history one", seq: 12 });
    stream.emit({ type: "user", queued: true, text: "already queued", seq: 12 });
    stream.emit({ type: "user", n: 2, text: "live after", seq: 13 });
    stream.emit({ type: "user", queued: true, text: "live queued", seq: 14 });
    stream.emit({ type: "user", queued: true, text: "live queued", seq: 14 });
    stream.emit({ type: "idle", state: { id: "A", cwd: "/work", busy: false, title: "Live title" }, seq: 15 });
    b.view.sentPics = ["data:image/png;base64,AAA"];
    snapshot.resolve({ state: { id: "A", cwd: "/work", busy: false, title: "Snapshot" },
                       history: [{ type: "user", n: 0, text: "history one", at: 1 },
                                 { type: "user", n: 1, text: "history two", at: 2 }],
                       asset_ticket: "test-ticket", job_seq: 12 });
    assert.equal(await pending, true);
    assert.deepEqual(b.users().map((node) => node.text),
                     ["history one", "history two", "live after", "live queued"]);
    assert.equal(b.view.state.title, "Live title");
    assert.equal(b.view.sentPics, null);
    assert.equal(b.context.input.value, "draft kept");
    assert.equal(b.view.replaying, false);
    assert.equal(b.view.partialLog, false);
    assert.equal(b.view.loadingSession, null);
    assert.equal(b.context.log.dataset.replaying, undefined);
    assert.equal(b.context.log.inert, false);
    stream.emit({ type: "user", n: 3, text: "plain later", seq: 16 });
    assert.equal(b.users().at(-1).pics, undefined);
  },
  async history_race() {
    const b = browser();
    const first = b.context.openSession("A");
    const second = b.context.openSession("B");
    await b.answer("B");
    b.greet(b.streams.at(-1), "B");
    await second;
    await b.answer("A");
    assert.equal(b.view.session, "B", "late history must not replace the chosen session");
    assert.equal(b.hash(), "#B");
    assert.equal(b.visible()[0], "B");
    assert.equal(b.streams.length, 1, "late history must not attach an orphan event stream");
    await first;
  },
  async project_race() {
    const b = browser();
    const first = b.context.openSession("A");
    await b.answer("A", "/other");
    await b.open("B");
    b.request("/api/state?cwd=%2Fother").resolve({ cwd: "/other" });
    await tick();
    assert.equal(b.view.cwd, "/work", "a stale project lookup must not move the sidebar");
    assert.equal(b.streams.length, 1, "a lookup completed after switching must not attach A's stream");
    assert.equal(b.view.session, "B");
    await first;
  },
  async same_session_race() {
    const b = browser();
    const first = b.context.openSession("A");
    const older = b.request("/api/sessions/A");
    await b.open("A");
    older.resolve(b.data("A", "/work", true));
    await tick();
    assert.equal(b.view.state.busy, false, "an older load of the same session must not revive its busy state");
    assert.equal(b.streams.length, 1);
    await first;
  },
  async stale_events() {
    const b = browser();
    const old = await b.open("A", true);
    const pending = b.context.openSession("B");
    old.emit({ type: "tool_start", args: { command: "from A while B loads" } });
    assert.equal(b.shown.length, 1, "old events must be ignored as soon as switching starts");
    await b.answer("B");
    b.greet(b.streams.at(-1), "B");
    await pending;
    const count = b.shown.length;
    for (const event of [
      { type: "tool_start", args: { command: "from A" } },
      { type: "context_edit", state: { id: "A", busy: true } },
      { type: "idle", state: { id: "A", busy: false } },
      { type: "hello", state: { id: "A", busy: true } },
    ]) old.emit(event);
    assert.equal(b.shown.length, count, "A's commands and state must never enter B's conversation");
    assert.equal(b.view.state.id, "B");
    // (the slash commands of a session opened are asked for alongside it)
    assert.equal(b.requests.filter((r) => !r.url.startsWith("/api/commands")).length, 2,
                 "an old reconnect must not reopen A");
    assert.equal(old.closed, true);
  },
  async clear_history() {
    const b = browser();
    const pending = b.context.openSession("A");
    b.context.clearSession();
    await b.answer("A");
    assert.equal(b.view.session, null, "late history must not replace the new-session screen");
    assert.equal(b.visible()[0], "welcome");
    assert.equal(b.streams.length, 0);
    await pending;
  },
  async clear_stream() {
    const b = browser();
    let settled = false;
    const pending = b.context.openSession("A").then(() => { settled = true; });
    await b.answer("A");
    const old = b.streams.at(-1);
    b.context.clearSession();
    await tick();
    assert.equal(settled, true, "leaving before hello must release callers waiting for the stream");
    old.emit({ type: "hello", state: { id: "A", busy: true } });
    assert.equal(b.view.state, null);
    assert.equal(b.shown.length, 0);
    assert.equal(old.closed, true);
    await pending;
  },
  async stale_failure() {
    const b = browser();
    let failure = null;
    const pending = b.context.openSession("A").catch((err) => { failure = err; });
    await b.open("B");
    b.request("/api/sessions/A").reject(new Error("A no longer exists"));
    await pending;
    assert.equal(failure, null, "an obsolete request must not show an error over the current session");
    assert.equal(b.view.session, "B");
  },
  async reconnect() {
    const b = browser();
    const old = await b.open("A", true);
    b.greet(old, "A", true);
    await b.answer("A");
    assert.equal(old.closed, true);
    assert.equal(b.streams.length, 2);
    const current = b.streams.at(-1);
    b.greet(current, "A");
    await tick();
    current.emit({ type: "assistant", text: "finished while disconnected" });
    assert.equal(b.view.state.busy, false);
    assert.equal(b.visible().at(-1).text, "finished while disconnected");
    assert.equal(b.streams.filter((s) => !s.closed).length, 1);
  },
  async stopping_feedback() {
    const b = browser(true);
    const stream = await b.open("A", true);
    assert.equal(b.view.state.busy, true);
    stream.emit({ type: "stopping" });
    assert.equal(b.view.state.stopping, true, "stopping event must mark state as stopping immediately");
    stream.emit({ type: "idle", state: { id: "A", cwd: "/work", busy: false, stopping: false } });
    assert.equal(b.view.state.busy, false);
    assert.equal(b.view.state.stopping, false);
  },
};

cases[process.argv[2]]().then(() => console.log("ok"))
  .catch((err) => { console.error(err); process.exitCode = 1; });
