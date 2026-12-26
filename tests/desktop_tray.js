"use strict";
// The Windows notification-area icon, with the real main.js and a mocked Electron: no GUI, service or model API.
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const fs = require("node:fs"), path = require("node:path"), vm = require("node:vm");
const root = path.join(__dirname, "..", "desktop");
const platform = process.argv[2];
assert.ok(["darwin", "linux", "win32"].includes(platform));
const trays = [];
let window, quits = 0;

class FakeWindow extends EventEmitter {
  constructor() {
    super();
    window = this;
    this.visible = true;
    this.focused = false;
    this.minimized = false;
    this.webContents = new EventEmitter();
    this.webContents.setWindowOpenHandler = () => {};
  }
  isFullScreen() { return false; }
  getNormalBounds() { return {}; }
  isMinimized() { return this.minimized; }
  restore() { this.minimized = false; }
  show() { this.visible = true; }
  hide() { this.visible = false; this.focused = false; }
  focus() { this.focused = true; }
  loadURL() {}
  isDestroyed() { return false; }
}
class FakeTray extends EventEmitter {
  constructor(image) { super(); this.image = image; trays.push(this); }
  setToolTip(text) { this.tip = text; }
  setContextMenu(menu) { this.menu = menu; }
}
const app = { isPackaged: true, getPath: () => "/unused", requestSingleInstanceLock: () => false,
  quit() { quits++; } };
const image = { resize: (size) => ({ size }) };
const context = vm.createContext({
  __dirname: root, URL, process: { env: {}, platform },
  require(name) {
    if (name === "electron") return {
      app, BrowserWindow: FakeWindow, Tray: FakeTray, Menu: { buildFromTemplate: (items) => items },
      nativeImage: { createFromPath: (file) => (assert.ok(file.endsWith("icon.png")), image) },
      ipcMain: { on() {}, handle() {} },
    };
    if (name === "node:fs") return { readFileSync() { throw new Error("No saved state"); }, mkdirSync() {},
      openSync: () => 3, writeFileSync() {} };
    if (name === "node:path" || name === "node:os") return require(name);
    if (name === "./package.json") return {};
    if (name === "./recovery") return {};
    if (name === "./notice") return { createNotices: () => ({}) };
    if (name === "node:child_process") return { spawn() { throw new Error("Must not start a service"); } };
    throw new Error(`Unexpected dependency: ${name}`);
  },
});
vm.runInContext(fs.readFileSync(path.join(root, "main.js"), "utf8"), context, { timeout: 1000 });

const close = () => {
  let prevented = false;
  window.emit("close", { preventDefault() { prevented = true; } });
  return prevented;
};
vm.runInContext("createTray()", context);
assert.equal(trays.length, 0, "no icon before there is a window to open");
vm.runInContext("createWindow('http://127.0.0.1:8123/')", context);
vm.runInContext("createTray(); createTray()", context);

if (platform !== "win32") {
  assert.equal(trays.length, 0, "only Windows gets a notification-area icon");
  assert.equal(close(), false, "closing the window still quits elsewhere");
} else {
  assert.equal(trays.length, 1, "one icon, however often it is asked for");
  const [tray] = trays;
  assert.deepEqual({ ...tray.image.size }, { width: 16, height: 16 });
  assert.equal(tray.tip, "Freehand");
  assert.equal(close(), true, "closing the window keeps the app in the notification area");
  assert.equal(window.visible, false);
  tray.emit("click");
  assert.equal(window.visible, true, "clicking the icon brings the window back");
  assert.equal(window.focused, true);
  window.hide();
  window.minimized = true;
  tray.menu.find((item) => item.label === "Open Freehand").click();
  assert.equal(window.visible && window.focused && !window.minimized, true);
  const before = quits;                             // loading main.js quit once: the fake holds no instance lock
  tray.menu.find((item) => item.label === "Quit Freehand").click();
  assert.equal(quits, before + 1, "the icon's menu quits the app");
  app.isQuitting = true;                            // what before-quit sets
  assert.equal(close(), false, "quitting closes the window for real");
}
process.stdout.write("ok\n");
