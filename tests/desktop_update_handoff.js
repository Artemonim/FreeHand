"use strict";
// Drives the real desktop/main.js in a VM for U5 update-handoff tests; no Electron, service or GUI.
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const realFs = require("node:fs");
const path = require("node:path");
const os = require("node:os");
const readline = require("node:readline");
const vm = require("node:vm");

const root = path.join(__dirname, "..", "desktop");
const mainSource = realFs.readFileSync(path.join(root, "main.js"), "utf8");

function makeBoot(options) {
  const homeDir = options.homeDir;
  const mode = options.mode || "session";
  const updateDir = path.join(homeDir, ".freehand-update");
  realFs.mkdirSync(updateDir, { recursive: true });
  const resourcesPath = path.join(homeDir, "resources");
  const bundledCli = path.join(resourcesPath, "freehand", "freehand.exe");
  realFs.mkdirSync(path.dirname(bundledCli), { recursive: true });
  realFs.writeFileSync(bundledCli, "synthetic cli stub");
  realFs.chmodSync(bundledCli, 0o755);

  const timers = [];
  const watchers = [];
  const windows = [];
  const exits = [];
  const dialogs = [];
  let quits = 0;
  let singleLockCalls = 0;
  let startupFd = null, startupClosed = false;
  let lockError = null, onLockOpen = null;

  const counters = { flush: 0, keep: 0, save: 0 };
  const deferredFlushes = [];
  const rs = {
    readyState: "complete", inert: false, dialogOpen: false, contenteditable: false,
    sending: false, sendNav: null, loadingSession: null, failedSession: null, opening: null,
    overview: { sessions: [] }, replaying: false, draftKey: "draft:synthetic",
    draftText: "draft in composer", draftImages: [], draftFiles: [], attachmentCount: 0,
    storageError: "", flushResult: true, deferFlush: false, mirrorWrite: true, missingSavedState: false,
  };
  const pingState = { pid: 777, admission: 1, busy: false, warming: false, settling: false };
  let pulseFile = path.join(updateDir, "prepare-424242");

  const localStore = new Map();
  const localStorage = {
    getItem(key) { return localStore.has(key) ? localStore.get(key) : null; },
    setItem(key, value) { localStore.set(key, String(value)); },
    removeItem(key) { localStore.delete(key); },
  };
  const document = {
    readyState: rs.readyState,
    body: { inert: false },
    querySelector(selector) {
      if (rs.dialogOpen && selector.includes("dialog[open]")) return {};
      if (rs.contenteditable && selector.includes("contenteditable")) return {};
      return null;
    },
  };
  const view = {};

  const sandboxRenderer = {
    URL, JSON, Promise, document, localStorage, view,
    input: { value: rs.draftText },
    draftKey: () => rs.draftKey,
    draftImages: [], draftFiles: [], attachmentReads: [], draftsTouched: { size: 0 },
    keepDraft() { counters.keep += 1; },
    saveDrafts() {
      counters.save += 1;
      if (rs.mirrorWrite) {
        localStorage.setItem("freehand.drafts", JSON.stringify({ [rs.draftKey]: rs.draftText }));
        localStorage.setItem("freehand.draftImages", JSON.stringify(sandboxRenderer.draftImages));
        localStorage.setItem("freehand.draftFiles", JSON.stringify(sandboxRenderer.draftFiles));
      } else {
        localStorage.setItem("freehand.drafts", JSON.stringify({ [rs.draftKey]: "stale-on-disk" }));
      }
    },
  };
  sandboxRenderer.window = sandboxRenderer;
  sandboxRenderer.window.freehandStorage = {
    flush() {
      counters.flush += 1;
      if (rs.deferFlush) return new Promise((resolve) => deferredFlushes.push(resolve));
      return Promise.resolve(rs.flushResult);
    },
    get error() { return rs.storageError; },
  };
  const rctx = vm.createContext(sandboxRenderer);

  function syncRendererState() {
    Object.assign(view, {
      overview: rs.overview, sending: rs.sending, sendNav: rs.sendNav, loadingSession: rs.loadingSession,
      failedSession: rs.failedSession, opening: rs.opening, replaying: rs.replaying,
    });
    document.readyState = rs.readyState;
    document.body.inert = rs.inert;
    sandboxRenderer.input.value = rs.draftText;
    sandboxRenderer.draftImages = JSON.parse(JSON.stringify(rs.draftImages));
    sandboxRenderer.draftFiles = JSON.parse(JSON.stringify(rs.draftFiles));
    sandboxRenderer.attachmentReads = Array.from({ length: rs.attachmentCount }, () => ({}));
    sandboxRenderer.draftsTouched = { get size() { return rs.draftsTouchedCount || 0; } };
    sandboxRenderer.window.freehandSavedState = rs.missingSavedState ? undefined : { saved: true };
    syncMirror();
  }
  function syncMirror() {
    localStorage.setItem("freehand.drafts", JSON.stringify({ [rs.draftKey]: rs.draftText }));
    localStorage.setItem("freehand.draftImages", JSON.stringify(sandboxRenderer.draftImages));
    localStorage.setItem("freehand.draftFiles", JSON.stringify(sandboxRenderer.draftFiles));
  }
  syncRendererState();

  const fsFacade = new Proxy(realFs, {
    get(target, prop) {
      if (prop === "openSync") {
        return (file, flags, modeArg) => {
          if (String(file) === path.join(updateDir, "admission.lock") && flags === "r") {
            if (onLockOpen) onLockOpen();
            if (lockError) {
              const error = new Error("simulated lock open failure");
              error.code = lockError;
              throw error;
            }
          }
          const fd = realFs.openSync(file, flags, modeArg);
          if (flags === "a+" && String(file) === path.join(updateDir, "admission.lock")) startupFd = fd;
          return fd;
        };
      }
      if (prop === "closeSync") {
        return (fd) => {
          if (fd === startupFd) startupClosed = true;
          return realFs.closeSync(fd);
        };
      }
      if (prop === "watchFile") {
        return (file, _opts, cb) => {
          watchers.push({ file, cb });
          return {};
        };
      }
      return target[prop];
    },
  });

  class FakeWindow extends EventEmitter {
    constructor() {
      super();
      this.enabled = true;
      this.enabledCalls = [];
      this.visible = false;
      this.destroyed = false;
      this.sent = [];
      this.loadingFlag = false;
      const self = this;
      this.webContents = new EventEmitter();
      Object.assign(this.webContents, {
        setWindowOpenHandler() {},
        getURL: () => self._url || "",
        isDestroyed: () => self.destroyed,
        isLoadingMainFrame: () => self.loadingFlag,
        send: (...args) => { self.sent.push(args); },
        executeJavaScript: (code) => Promise.resolve(vm.runInContext(code, rctx, { timeout: 2000 })),
      });
      windows.push(this);
    }
    isFullScreen() { return false; }
    getNormalBounds() { return {}; }
    isMinimized() { return false; }
    isEnabled() { return this.enabled; }
    setEnabled(value) { this.enabled = value; this.enabledCalls.push(value); }
    isDestroyed() { return this.destroyed; }
    restore() {}
    show() { this.visible = true; }
    hide() { this.visible = false; }
    focus() {}
    flashFrame() {}
    loadURL(url) { this._url = url; return Promise.resolve(); }
  }

  class FakeTray extends EventEmitter {
    setToolTip() {}
    setContextMenu() {}
  }

  const app = new EventEmitter();
  Object.assign(app, {
    isPackaged: true, isQuitting: false,
    getPath: (name) => path.join(homeDir, name),
    setPath() {}, getVersion: () => "0.0.0",
    requestSingleInstanceLock() { singleLockCalls += 1; return options.singleLock !== false; },
    exit(code) { exits.push(code); },
    quit() { quits += 1; app.isQuitting = true; app.emit("before-quit"); },
    whenReady: () => Promise.resolve(),
  });

  const serverUrl = "http://127.0.0.1:8123/?token=synthetic-token";
  function fakeSpawn() {
    const child = new EventEmitter();
    child.stdout = new EventEmitter();
    child.stderr = new EventEmitter();
    child.kill = () => {};
    setImmediate(() => {
      if ((options.spawnCode || 0) === 0) {
        child.stdout.emit("data", Buffer.from(JSON.stringify({ url: serverUrl, stale: false }) + "\n"));
      }
      child.emit("close", options.spawnCode || 0);
    });
    return child;
  }

  function fakeTimer(kind, fn, ms) {
    const handle = { kind, fn, ms, cleared: false };
    timers.push(handle);
    return handle;
  }

  const context = vm.createContext({
    __dirname: root, console, URL, Buffer, AbortSignal, JSON, Promise,
    setTimeout: (fn, ms) => fakeTimer("timeout", fn, ms),
    setInterval: (fn, ms) => fakeTimer("interval", fn, ms),
    clearTimeout: (handle) => { if (handle) handle.cleared = true; },
    clearInterval: (handle) => { if (handle) handle.cleared = true; },
    process: {
      env: {}, platform: "win32", pid: 424242, resourcesPath,
      argv: options.argv || ["electron"],
      on() {}, exit() {},
    },
    fetch: async (url) => {
      if (!String(url).endsWith("/api/ping")) throw new Error("Unexpected service request: " + String(url));
      return { ok: true, json: async () => ({ ...pingState }) };
    },
    require(name) {
      if (name === "electron") {
        return {
          app, BrowserWindow: FakeWindow, Tray: FakeTray,
          Menu: { buildFromTemplate: (items) => items, setApplicationMenu() {} },
          dialog: {
            showMessageBox: async (...args) => { dialogs.push(args); return { response: 4, canceled: true }; },
            showOpenDialog: async () => ({ canceled: true, filePaths: [] }),
            showSaveDialog: async () => ({ canceled: true }),
          },
          ipcMain: { on() {}, handle() {} },
          shell: { openExternal() {}, openPath: async () => "" },
          nativeImage: { createFromPath: () => ({ resize: () => ({}) }) },
          nativeTheme: { shouldUseDarkColors: false }, screen: {},
        };
      }
      if (name === "node:fs" || name === "fs") return fsFacade;
      if (name === "node:path" || name === "path") return path;
      if (name === "node:os" || name === "os") return { ...os, homedir: () => homeDir };
      if (name === "node:child_process") return { spawn: fakeSpawn };
      if (name === "./package.json") return { version: "0.0.0" };
      if (name === "./recovery") return { read: () => ({}), save() {}, ack() {} };
      if (name === "./notice") {
        return { createNotices: () => ({ clear() {}, close() {}, show() {}, resized() {}, clicked() {} }) };
      }
      throw new Error("Unexpected main.js dependency: " + name);
    },
  });

  async function settle(turns = 15) {
    for (let index = 0; index < turns; index++) {
      await new Promise((resolve) => setImmediate(resolve));
    }
  }

  function pulse() {
    return realFs.existsSync(pulseFile) ? realFs.readFileSync(pulseFile, "utf8") : null;
  }

  function snapshot() {
    const win = windows[0];
    return {
      enabled: win ? win.isEnabled() : null,
      enabledCalls: win ? [...win.enabledCalls] : [],
      quits, exits: [...exits], singleLockCalls, dialogCount: dialogs.length,
      dialogDetail: dialogs.length ? String(dialogs[dialogs.length - 1][0]?.detail || "") : "",
      pulse: pulse(), flushCalls: counters.flush, keepCalls: counters.keep, saveCalls: counters.save,
      inputValue: sandboxRenderer.input.value,
      watchers: watchers.length,
    };
  }

  async function boot() {
    vm.runInContext(mainSource, context, { timeout: 3000, filename: path.join(root, "main.js") });
    if (mode === "session") {
      for (let i = 0; i < 200 && !startupClosed; i++) {
        await new Promise((resolve) => setImmediate(resolve));
      }
      assert.equal(startupClosed, true, "Desktop startup finished admission handoff");
    } else {
      await settle(20);
    }
    return snapshot();
  }

  async function command(msg) {
    switch (msg.cmd) {
      case "inspect": return snapshot();
      case "set_renderer":
        Object.assign(rs, msg.values || {});
        syncRendererState();
        return snapshot();
      case "set_ping":
        Object.assign(pingState, msg.values || {});
        return snapshot();
      case "write_pulse":
        realFs.rmSync(pulseFile, { force: true });
        realFs.writeFileSync(pulseFile, msg.content, "utf8");
        return snapshot();
      case "append_pulse":
        realFs.appendFileSync(pulseFile, msg.suffix, "utf8");
        return snapshot();
      case "delete_pulse":
        realFs.rmSync(pulseFile, { force: true });
        return snapshot();
      case "poll":
        for (const watcher of watchers) watcher.cb();
        await settle();
        return snapshot();
      case "fire_hold_timeout": {
        const active = timers.filter((t) => !t.cleared && t.kind === "timeout" && t.ms === 120000);
        assert.ok(active.length > 0, "an active hold timeout exists");
        for (const timer of active) {
          timer.cleared = true;
          timer.fn();
        }
        await settle();
        return snapshot();
      }
      case "renderer_event":
        if (msg.event === "did-start-loading") windows[0].loadingFlag = true;
        windows[0].webContents.emit(msg.event);
        await settle();
        return snapshot();
      case "resolve_flushes": {
        const pending = deferredFlushes.splice(0);
        for (const resolve of pending) resolve(msg.value !== undefined ? msg.value : true);
        await settle();
        return snapshot();
      }
      case "lock_error":
        lockError = msg.code || null;
        onLockOpen = msg.mutatePulse ? () => realFs.appendFileSync(pulseFile, " corrupt", "utf8") : null;
        return snapshot();
      default:
        throw new Error("Unknown command " + msg.cmd);
    }
  }

  return { boot, command };
}

async function main() {
  const kind = process.argv[2];
  if (kind === "startup") {
    const homeDir = process.argv[3];
    const mode = process.argv[4] || "gate";
    const boot = makeBoot({
      homeDir, mode: "startup", singleLock: mode !== "single-lock-deny",
      spawnCode: mode === "restart-fail" ? 1 : 0,
      argv: mode === "restart-fail" ? ["electron", "--freehand-update-restart"] : ["electron"],
    });
    const state = await boot.boot();
    process.stdout.write(JSON.stringify(state) + "\n");
    return;
  }
  assert.equal(kind, "session");
  const homeDir = process.argv[3];
  const boot = makeBoot({ homeDir });
  const initial = await boot.boot();
  process.stdout.write(JSON.stringify({ ready: true, state: initial }) + "\n");
  const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
  for await (const line of rl) {
    if (!line.trim()) continue;
    let response;
    try {
      const result = await boot.command(JSON.parse(line));
      response = { ok: true, result };
    } catch (error) {
      response = { ok: false, error: String(error && error.stack || error) };
    }
    process.stdout.write(JSON.stringify(response) + "\n");
  }
}

main().catch((error) => {
  process.stderr.write(String(error && error.stack || error) + "\n");
  process.exit(1);
});
