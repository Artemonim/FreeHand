"use strict";
// Exercise the real desktop launcher in SMOKE mode with external Electron, CLI and DOM boundaries; no GUI or service.
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const fs = require("node:fs"), os = require("node:os"), path = require("node:path"), vm = require("node:vm");
const root = path.join(__dirname, "..", "desktop");
const realRequire = require;
const recovery = realRequire(path.join(root, "recovery.js"));
const notice = realRequire(path.join(root, "notice.js"));
const packageJson = realRequire(path.join(root, "package.json"));
const source = fs.readFileSync(path.join(root, "main.js"), "utf8");
// * Keep every scenario's profile, state and recovery files inside one temporary directory.
const hostTmp = fs.mkdtempSync(path.join(os.tmpdir(), "freehand-desktop-smoke-"));
const TOKEN = "smoke-token-7f3a";
const NEW = `http://127.0.0.1:8124/?token=${TOKEN}`;

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

function rendererContext(options) {
  const clock = { now: 0 };
  const document = {
    title: "Freehand",
    getElementById(id) {
      if (id === "app") return {};
      if (id === "about") return { textContent: "" };
      return null;
    },
    querySelectorAll(selector) {
      return selector === ".head-tools > button" ? [{}, {}] : [];
    },
    querySelector(selector) {
      return selector === ".workspace-menu.icon" ? {} : null;
    },
  };
  if (options.rendererReject) {
    Object.defineProperty(document, "title", {
      get() { throw new Error(`renderer inspection failed ${TOKEN}`); },
    });
  }
  const context = {
    window: { freehandDesktop: { pickFolder() {} } },
    document,
    location: { search: options.signedIn === false ? `?token=${TOKEN}` : "" },
    Date: { now: () => clock.now },
    setTimeout(fn, ms) {
      if (options.rendererWaitReject) throw new Error(`renderer wait failed ${TOKEN}`);
      clock.now += ms + 10001;
      fn();
      return 1;
    },
  };
  if (!options.rendererWaitReject) context.view = { overview: options.ready !== false };
  return vm.createContext(context);
}

function scenario(options = {}) {
  const h = {
    stdout: [], stderr: [], dialogs: [], shells: [], starts: [], loads: [], windows: [],
    menus: [], trays: [], requests: [], code: undefined, quit: 0,
  };
  const exit = deferred();
  h.exit = exit.promise;
  const renderer = rendererContext(options);
  let userData = path.join(hostTmp, "unused");
  const app = {
    isPackaged: true,
    getPath(name) { assert.equal(name, "userData"); return userData; },
    setPath(name, value) { assert.equal(name, "userData"); userData = value; h.profile = value; },
    requestSingleInstanceLock() { return true; },
    whenReady() { return Promise.resolve(); },
    on() {},
    quit() { h.quit += 1; exit.resolve(); },
    exit(code) { h.code = code; exit.resolve(); },
  };
  class FakeWindow extends EventEmitter {
    constructor(opts) {
      super();
      h.windows.push(opts);
      this.webContents = new EventEmitter();
      this.webContents.setWindowOpenHandler = (handler) => { h.openHandler = handler; };
      this.webContents.executeJavaScript = async (script) => vm.runInContext(script, renderer);
    }
    show() { h.shown = (h.shown || 0) + 1; }
    focus() { h.focused = (h.focused || 0) + 1; }
    async loadURL(url) {
      h.loads.push(url);
      if (options.loadReject) throw new Error(`ERR_LOAD_FAILED ${url}`);
      if (options.negotiate) {
        h.openResult = h.openHandler({ url: `https://example.com/?token=${TOKEN}` });
        h.navigationPrevented = false;
        this.webContents.emit("will-navigate",
          { preventDefault() { h.navigationPrevented = true; } }, `https://example.com/?token=${TOKEN}`);
      }
      queueMicrotask(() => {
        if (options.loadFail) {
          this.webContents.emit("did-fail-load", {}, -105, `ERR_NAME_NOT_RESOLVED ${url}`, url, true);
        } else {
          this.webContents.emit("did-finish-load");
        }
      });
    }
  }
  const electron = {
    app, BrowserWindow: FakeWindow, screen: {}, nativeTheme: { shouldUseDarkColors: false },
    dialog: {
      async showMessageBox(...args) {
        h.dialogs.push({ name: "showMessageBox", args });
        return options.dialogResponse || { response: 4 };
      },
      async showOpenDialog(...args) {
        h.dialogs.push({ name: "showOpenDialog", args });
        return { canceled: true, filePaths: [] };
      },
      async showSaveDialog(...args) {
        h.dialogs.push({ name: "showSaveDialog", args });
        return { canceled: true };
      },
    },
    shell: {
      openExternal(...args) { h.shells.push({ name: "openExternal", args }); },
      openPath(...args) { h.shells.push({ name: "openPath", args }); return true; },
    },
    Menu: {
      buildFromTemplate(template) { h.menus.push(template); return template; },
      setApplicationMenu() {},
    },
    Tray: class FakeTray extends EventEmitter {
      constructor() { super(); h.trays.push(this); }
      setToolTip() {}
      setContextMenu() {}
    },
    nativeImage: { createFromPath: () => ({ resize: () => ({}) }) },
    ipcMain: { on() {}, handle() {} },
  };
  const osFake = { homedir: () => "/home", tmpdir: () => hostTmp };
  // * Model a machine without an installed CLI on any search path without touching real files.
  const fsBoundary = options.missingCli ? new Proxy(fs, {
    get(target, property) {
      if (property !== "accessSync") return Reflect.get(target, property);
      return (candidate, mode) => {
        if ((mode & fs.constants.X_OK) === fs.constants.X_OK) {
          const error = new Error(`ENOENT: no such file or directory, access '${candidate}'`);
          error.code = "ENOENT";
          throw error;
        }
        return target.accessSync(candidate, mode);
      };
    },
  }) : fs;
  const proc = new EventEmitter();
  proc.platform = process.platform;
  const envValues = options.smoke === false ? { ...options.env } : { FREEHAND_DESKTOP_SMOKE: "1", ...options.env };
  proc.env = Object.fromEntries(Object.entries(envValues).filter(([, value]) => value !== undefined));
  h.process = proc;
  const childProcess = {
    spawn(bin, args, opts) {
      h.starts.push({ bin, args: Array.from(args), options: opts });
      const answer = options.spawn || { url: NEW };
      const child = new EventEmitter();
      child.stdout = new EventEmitter();
      child.stderr = new EventEmitter();
      queueMicrotask(() => {
        if (answer.spawnError) {
          child.emit("error", new Error(answer.spawnError));
          return;
        }
        let code = 0;
        if (answer.error) {
          child.stderr.emit("data", answer.stderr || "failed");
          code = 1;
        } else {
          child.stdout.emit("data", JSON.stringify({ url: answer.url, stale: answer.stale }) + "\n");
        }
        child.emit("close", code, null);
      });
      return child;
    },
  };
  const context = vm.createContext({
    __dirname: root, URL, AbortSignal, Buffer, process: proc,
    console: {
      log: (...args) => h.stdout.push(args.join(" ")),
      error: (...args) => h.stderr.push(args.join(" ")),
    },
    setTimeout() { return 1; },
    clearTimeout() {},
    setInterval() { return 1; },
    clearInterval() {},
    async fetch(url, init) {
      h.requests.push({ url, init });
      const route = new URL(url).pathname;
      assert.ok(route === "/api/workbench/state" || route === "/api/shutdown", `unexpected request ${route}`);
      return { ok: true, json: async () => ({}) };
    },
    require(name) {
      if (name === "electron") return electron;
      if (name === "node:child_process") return childProcess;
      if (name === "node:fs") return fsBoundary;
      if (name === "node:os") return osFake;
      if (name === "node:path") return path;
      if (name === "./recovery") return recovery;
      if (name === "./notice") return notice;
      if (name === "./package.json") return packageJson;
      throw new Error(`Unexpected dependency: ${name}`);
    },
  });
  vm.runInContext(source, context, { timeout: 1000 });
  return h;
}

function cleanSmoke(h) {
  assert.equal(h.dialogs.length, 0, "smoke checks must not open dialogs");
  assert.equal(h.shells.length, 0, "smoke checks must not open external targets");
  assert.equal(h.menus.length, 0, "smoke checks do not build a normal menu");
  assert.equal(h.trays.length, 0, "smoke checks do not create a tray icon");
  assert.equal(h.quit, 0, "smoke checks end through app.exit");
  assert.equal(h.shown || 0, 0, "the smoke window stays hidden");
  assert.equal(h.focused || 0, 0);
  if (h.windows.length) {
    assert.equal(h.windows[0].show, false);
    assert.equal(h.windows[0].webPreferences.disableDialogs, true);
    assert.equal(h.windows[0].webPreferences.sandbox, true);
  }
}

function assertFailed(h, message) {
  assert.equal(h.code, 1, message);
  assert.ok(h.stderr.join("\n").trim(), "a failed smoke reports a diagnostic without secrets");
  cleanSmoke(h);
}

function noSecrets(h, values) {
  const text = [...h.stdout, ...h.stderr].join("\n");
  for (const value of values) assert.ok(!text.includes(value), "output must not include URLs or tokens");
}

function checkIdleLimit(env) {
  const idle = Number(env.FREEHAND_WEB_IDLE_S);
  assert.ok(Number.isFinite(idle) && idle > 0 && idle < 600, "own smoke service has a short bounded idle limit");
}

async function run(options) {
  const h = scenario(options);
  await h.exit;
  return h;
}

async function check() {
  try {
    const secrets = ["OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GH_TOKEN", "GITHUB_TOKEN", "COPILOT_GITHUB_TOKEN"];
    const foreign = path.join(hostTmp, "foreign-home");
    {
      const secret = "personal-secret-token";
      const env = { PATH: path.join(hostTmp, "no-bin"), FREEHAND_HOME: foreign,
                    ...Object.fromEntries(secrets.map((name) => [name, secret])) };
      const h = await run({ env, missingCli: true });
      assertFailed(h, "a missing CLI fails smoke");
      assert.equal(h.starts.length, 0);
      assert.equal(h.windows.length, 0);
      assert.equal(h.loads.length, 0);
      assert.ok(h.profile, "smoke chooses a fresh profile");
      assert.equal(path.dirname(h.profile), hostTmp);
      assert.ok(fs.statSync(h.profile).isDirectory(), "the smoke profile lives under the temporary directory");
      assert.equal(h.process.env.FREEHAND_HOME, path.join(h.profile, "home"));
      assert.notEqual(h.process.env.FREEHAND_HOME, foreign, "own smoke isolates a foreign FREEHAND_HOME");
      assert.ok(!fs.existsSync(foreign), "smoke never touches the operator's home");
      checkIdleLimit(h.process.env);
      for (const name of secrets) assert.equal(h.process.env[name], undefined);
      noSecrets(h, [secret]);
    }
    for (const failure of [{ error: true, stderr: `bad http://127.0.0.1:9999/?token=${TOKEN}` },
                           { spawnError: "ENOENT" }]) {
      const h = await run({ env: { FREEHAND_BIN: "/fake/freehand" }, spawn: failure });
      assertFailed(h, "a failed service fails smoke");
      assert.equal(h.windows.length, 0);
      assert.equal(h.starts.length, 1);
      assert.equal(h.starts[0].bin, "/fake/freehand");
      assert.deepEqual(h.starts[0].args, ["web", "--background"]);
      assert.equal(h.starts[0].options.cwd, h.profile);
      assert.equal(h.starts[0].options.windowsHide, true);
      noSecrets(h, [TOKEN, "127.0.0.1:9999"]);
    }
    for (const failure of [{ loadFail: true }, { loadReject: true }, { rendererWaitReject: true },
                           { rendererReject: true }]) {
      const h = await run({ env: { FREEHAND_BIN: "/fake/freehand" }, spawn: { url: NEW }, ...failure });
      assertFailed(h, "a renderer failure fails smoke");
      assert.equal(h.windows.length, 1);
      assert.equal(h.requests.length, 0);
      noSecrets(h, [TOKEN, NEW]);
    }
    for (const report of [{ ready: false }, { signedIn: false }]) {
      const h = await run({ env: { FREEHAND_BIN: "/fake/freehand" }, spawn: { url: NEW }, ...report });
      assertFailed(h, "an invalid renderer report fails smoke");
      assert.equal(h.windows.length, 1);
      assert.equal(h.requests.length, 1, "an own isolated service is shut down even for an invalid report");
      assert.equal(new URL(h.requests[0].url).pathname, "/api/shutdown");
      noSecrets(h, [TOKEN, NEW]);
    }
    {
      const env = { FREEHAND_BIN: "/fake/freehand", FREEHAND_HOME: foreign,
                    ...Object.fromEntries(secrets.map((name) => [name, "secret"])) };
      const h = await run({ env, spawn: { url: NEW }, negotiate: true });
      assert.equal(h.code, 0);
      assert.equal(h.windows.length, 1);
      assert.equal(h.openResult.action, "deny");
      assert.equal(h.navigationPrevented, true);
      assert.equal(h.loads.length, 1);
      assert.equal(h.loads[0], NEW);
      assert.equal(h.requests.length, 1, "an own smoke service is shut down after a valid report");
      assert.equal(new URL(h.requests[0].url).pathname, "/api/shutdown");
      assert.equal(h.requests[0].init.method, "POST");
      assert.equal(h.requests[0].init.headers.Authorization, `Bearer ${TOKEN}`);
      assert.equal(h.requests[0].init.body, "{}");
      assert.equal(h.process.env.FREEHAND_HOME, path.join(h.profile, "home"));
      assert.notEqual(h.process.env.FREEHAND_HOME, foreign, "own smoke isolates a foreign FREEHAND_HOME");
      assert.ok(!fs.existsSync(foreign), "smoke never touches the operator's home");
      checkIdleLimit(h.process.env);
      for (const name of secrets) assert.equal(h.process.env[name], undefined);
      cleanSmoke(h);
      assert.equal(h.stderr.length, 0, "a successful smoke check reports no diagnostics");
      noSecrets(h, [TOKEN, NEW]);
      const printed = JSON.parse(h.stdout.join("\n").trim());
      assert.equal(printed.bridge, "function");
      assert.equal(printed.signedIn, true);
      assert.equal(printed.ready, true);
      assert.equal(printed.page, true);
    }
    {
      const shared = path.join(hostTmp, "shared-home");
      const h = await run({ env: { FREEHAND_BIN: "/fake/freehand", FREEHAND_HOME: foreign,
                                   FREEHAND_DESKTOP_SMOKE_HOME: shared }, spawn: { url: NEW } });
      assert.equal(h.code, 0);
      assert.equal(h.requests.length, 0, "a shared smoke home leaves its service running");
      assert.equal(h.process.env.FREEHAND_HOME, shared);
      assert.equal(h.process.env.FREEHAND_WEB_IDLE_S, undefined);
      assert.ok(h.profile && h.profile !== shared, "the Electron profile stays isolated");
      assert.equal(path.dirname(h.profile), hostTmp);
      cleanSmoke(h);
    }
    {
      const h = await run({ smoke: false, env: { FREEHAND_BIN: "/fake/freehand" },
                            spawn: { error: true, stderr: "Startup failed" }, dialogResponse: { response: 4 } });
      assert.equal(h.code, undefined);
      assert.equal(h.quit, 1, "non-smoke recovery keeps its dialog flow");
      assert.equal(h.dialogs.length, 1);
      assert.equal(h.dialogs[0].name, "showMessageBox");
      assert.equal(h.windows.length, 0);
      assert.equal(h.menus.length, 1);
      assert.equal(h.shells.length, 0);
      assert.equal(h.requests.length, 0);
      assert.equal(h.starts.length, 1);
    }
  } finally {
    fs.rmSync(hostTmp, { recursive: true, force: true });
  }
}

let completed = false;
process.on("beforeExit", () => {
  if (!completed) {
    console.error("desktop_smoke scenario ended before completing");
    process.exitCode = 1;
  }
});
check().then(() => {
  completed = true;
  console.log("ok");
}, (error) => {
  completed = true;
  console.error(error);
  process.exitCode = 1;
});
