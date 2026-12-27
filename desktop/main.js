// Freehand's desktop app: a window around `freehand web`.
//
// The shell has no agent logic. It asks the bundled (or development) CLI for the browser interface's server running
// in the background (`freehand web --background`, which starts one when there is none), and shows its page. The
// server outlives the app: quitting it, or closing its window, leaves running turns running, and opening it again
// shows them. The server ends by itself once idle. Sessions, settings and credentials are the terminal's, in
// ~/.freehand.
const {
  app, BrowserWindow, Menu, Tray, dialog, ipcMain, shell, nativeImage, nativeTheme, screen,
} = require("electron");
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const ICON = path.join(__dirname, "build", "icon.png");
// macOS draws an icon as it is given, so the Dock's has the margin every Mac icon has; the full one would look large
const DOCK_ICON = path.join(__dirname, "build", "icon-mac.png");
const DEVELOPMENT = !app.isPackaged || Boolean(require("./package.json").freehandDevelopment);
const SMOKE = process.env.FREEHAND_DESKTOP_SMOKE === "1";   // load the page, report, quit: for checking a build
const ownSmokeService = SMOKE && !process.env.FREEHAND_DESKTOP_SMOKE_HOME;
let smokeFinished = false;

function finishSmoke(failure) {
  if (smokeFinished) return;
  smokeFinished = true;
  // ! Service errors and navigation URLs can contain credentials. Only report a fixed failure stage.
  if (failure) console.error(`Desktop smoke failed during ${failure}.`);
  app.exit(failure ? 1 : 0);
}

if (SMOKE) {
  // * Electron's default uncaught-exception handler opens an error box.
  process.on("uncaughtException", () => finishSmoke("main process execution"));
  process.on("unhandledRejection", () => finishSmoke("asynchronous startup"));
}

const recovery = require("./recovery");
const { createNotices } = require("./notice");
const INSTALL = "curl -LsSf https://raw.githubusercontent.com/microsoft/FreeHand/main/install.sh | sh";
let win = null;
let tray = null;
let unseenTurns = 0;
let serviceBin = null, restarting = null, serviceStale = false;
let address = null;                                   // the page's address, token included
let allowedOrigin = null;                             // updated whenever keepServer starts a server on a new port

// * The bundled CLI takes its own lease. Keep this one across lookup, recovery and the initial server handoff.
const updateDir = process.platform === "win32" && app.isPackaged && !SMOKE
  ? path.join(os.homedir(), ".freehand-update") : null;
let startupLease = null, desktopUpdate = null;
function admitDesktop() {
  if (!updateDir) return true;
  try {
    fs.mkdirSync(updateDir, { recursive: true });
    startupLease = fs.openSync(path.join(updateDir, "admission.lock"), "a+");
    return true;
  } catch {
    // * A concurrent replacement can also make the bundled CLI temporarily unavailable. Never offer recovery.
    return false;
  }
}

// * Runs in the page. A send awaiting folder trust owns the only copy of its attachments, even on an idle server.
async function updateRenderer(mode) {
  if (document.readyState !== "complete") return "busy";
  if (!window.freehandSavedState || typeof window.freehandStorage?.flush !== "function"
      || typeof view.sending !== "boolean") return "refused";
  const idle = () => view.overview
    && view.sending === false && view.sendNav === null && view.loadingSession === null && !view.failedSession
    && view.opening === null && draftKey() !== null && !view.replaying && attachmentReads.length === 0
    && !document.body.inert && !document.querySelector('dialog[open], [contenteditable="true"]');
  if (!idle()) return "busy";
  if (mode === "probe") return "ready";
  if (mode === "save") {
    keepDraft();
    saveDrafts();
    if (await window.freehandStorage.flush() !== true) return "unsaved";
  }
  if (!idle()) return "busy";
  // * saveDrafts tolerates storage errors. Only acknowledge data that reached the page's storage mirror.
  if (window.freehandStorage.error !== "" || draftsTouched.size
      || (JSON.parse(localStorage.getItem("freehand.drafts"))[draftKey()] || "") !== input.value
      || localStorage.getItem("freehand.draftImages") !== JSON.stringify(draftImages)
      || localStorage.getItem("freehand.draftFiles") !== JSON.stringify(draftFiles)) return "unsaved";
  return "ready";
}

function updateBound(hold) {
  return desktopUpdate === hold && !hold.revoked && win && win === hold.window
    && !app.isQuitting && !restarting && !win.isDestroyed()
    && win.isEnabled() === !hold.disabled && !win.webContents.isDestroyed() && !win.webContents.isLoadingMainFrame()
    && new URL(win.webContents.getURL()).origin === allowedOrigin;
}

function replyUpdate(hold, result) {
  // * Open an existing pulse only. Compare and append on the same handle so a late reply cannot ACK another try.
  const fd = fs.openSync(hold.file, "r+");
  try {
    const suffix = " " + result;
    if (fs.readFileSync(fd, "utf8") !== hold.message) return false;
    if (fs.writeSync(fd, suffix, hold.message.length, "ascii") !== suffix.length) {
      throw new Error("Incomplete Desktop update response");
    }
    hold.message += suffix;
    return true;
  } finally { fs.closeSync(fd); }
}

function releaseUpdate(hold, reason) {
  if (!hold || desktopUpdate !== hold) return;
  if (reason && app.isQuitting && hold.message.endsWith(" quit")) return;
  if (reason && !hold.message.endsWith(" refused")) {
    try { replyUpdate(hold, reason); } catch (error) {
      // * Never reopen input on an unreadable, possibly still valid stop authorization. Retry until expiry.
      if (error.code !== "ENOENT" && hold.message === hold.request + " ready check ready") {
        hold.revoked = true;
        return;
      }
    }
  }
  if (hold.disabled && !hold.window.isDestroyed()) {
    try { hold.window.setEnabled(true); } catch {
      // * Keep the main-process retry alive if restoring the native window fails during a transition.
      hold.revoked = true;
      return;
    }
  }
  clearInterval(hold.poll);
  clearTimeout(hold.timer);
  desktopUpdate = null;
}

async function prepareUpdate(hold, confirm) {
  const inspect = (mode) => hold.window.webContents.executeJavaScript(`(${updateRenderer})("${mode}")`);
  try {
    if (!updateBound(hold)) return releaseUpdate(hold, "busy");
    if (!confirm) {
      // * Do not disable a window that is waiting for input, including a trust dialog.
      const ping = await callService("/api/ping");
      if (ping.pid !== hold.daemon || ping.admission !== 1) return releaseUpdate(hold, "refused");
      if (!updateBound(hold) || ping.busy || ping.warming || ping.settling) return releaseUpdate(hold, "busy");
      const status = await inspect("probe");
      if (status !== "ready") return releaseUpdate(hold, status === "busy" ? "busy" : "refused");
      if (!updateBound(hold) || fs.readFileSync(hold.file, "utf8") !== hold.message) {
        return releaseUpdate(hold, "refused");
      }
      hold.disabled = true;
      hold.window.setEnabled(false);
      if (!updateBound(hold)) return releaseUpdate(hold, "refused");
    }
    const result = await inspect(confirm ? "check" : "save");
    if (!updateBound(hold)) return releaseUpdate(hold, "refused");
    if (result !== "ready") return releaseUpdate(hold, ["busy", "unsaved"].includes(result) ? result : "refused");
    if (!replyUpdate(hold, "ready")) releaseUpdate(hold);
  } catch { releaseUpdate(hold, "refused"); }
}

function finishAdmission() {
  if (startupLease === null) return;
  const file = path.join(updateDir, `prepare-${process.pid}`);
  let previous = "";
  // * This timer belongs to the main process. A hung or replaced renderer cannot keep the window disabled.
  const poll = () => {
    try {
      if (!desktopUpdate && !fs.existsSync(file)) return;
      const message = fs.readFileSync(file, "utf8");
      if (desktopUpdate && !message.startsWith(desktopUpdate.request)) releaseUpdate(desktopUpdate);
      if (!desktopUpdate) {
        const request = /^([a-f0-9]{32}) ([1-9]\d*)$/.exec(message);
        if (!request || previous === message) return;
        previous = message;
        const hold = { file, request: message, message, daemon: Number(request[2]), window: win, disabled: false };
        desktopUpdate = hold;
        // * The worker rejects an ACK older than 90 seconds, even if a stalled process retains the pulse.
        hold.timer = setTimeout(() => releaseUpdate(hold), 120_000);
        hold.poll = setInterval(poll, 100);
        void prepareUpdate(hold, false);
        return;
      }
      const hold = desktopUpdate;
      if (hold.revoked || (hold.disabled && !updateBound(hold))) return releaseUpdate(hold, "refused");
      if (message === hold.message) return;
      if (!hold.disabled) return releaseUpdate(hold, "refused");
      if (hold.message === hold.request + " ready" && message === hold.message + " check") {
        hold.message = message;
        void prepareUpdate(hold, true);
        return;
      }
      if (hold.message !== hold.request + " ready check ready" || message !== hold.message + " quit") {
        return releaseUpdate(hold, "refused");
      }
      hold.message = message;
      try {
        fs.closeSync(fs.openSync(path.join(updateDir, "admission.lock"), "r"));
      } catch (error) {
        if (error.code === "EBUSY" && fs.readFileSync(file, "utf8") === message) return app.quit();
      }
      releaseUpdate(hold, "refused");
    } catch (error) { releaseUpdate(desktopUpdate, error.code === "ENOENT" ? null : "refused"); }
  };
  fs.watchFile(file, { persistent: false, interval: 500 }, poll);
  for (const event of ["did-start-loading", "render-process-gone", "unresponsive", "destroyed"]) {
    win?.webContents.on(event, () => releaseUpdate(desktopUpdate, "refused"));
  }
  poll();
  fs.closeSync(startupLease);
  startupLease = null;
}

// An app started from the Finder or a launcher does not get the shell's PATH, so the usual install locations are
// looked at too. FREEHAND_BIN names the command outright.
function findFreehand() {
  if (process.env.FREEHAND_BIN) return process.env.FREEHAND_BIN;
  const executable = process.platform === "win32" ? "freehand.exe" : "freehand";
  if (!app.isPackaged) {
    const local = path.join(__dirname, "..", ".venv", process.platform === "win32" ? "Scripts" : "bin", executable);
    try { fs.accessSync(local, fs.constants.X_OK); return local; } catch { /* use the installed CLI */ }
  }
  const bundled = path.join(process.resourcesPath || __dirname, "freehand", executable);
  try { fs.accessSync(bundled, fs.constants.X_OK); return bundled; } catch { /* development checkout */ }
  const chosen = readState().cli;
  if (chosen) { try { fs.accessSync(chosen, fs.constants.X_OK); return chosen; } catch { /* moved */ } }
  const dirs = [...(process.env.PATH || "").split(path.delimiter), path.join(os.homedir(), ".local", "bin"),
                "/opt/homebrew/bin", "/usr/local/bin"];
  for (const dir of dirs) {
    const candidate = path.join(dir, executable);
    try {
      fs.accessSync(candidate, fs.constants.X_OK);
      return candidate;
    } catch {
      // not here
    }
  }
  return null;
}

const statePath = () => path.join(app.getPath("userData"), "state.json");

// What the app keeps between starts: the folder last worked in, and where the window was.
function readState() {
  try {
    const state = JSON.parse(fs.readFileSync(statePath(), "utf8"));
    return state && typeof state === "object" ? state : {};
  } catch {
    return {};                                        // first start
  }
}

function remember(changes) {
  try {
    fs.mkdirSync(path.dirname(statePath()), { recursive: true });
    fs.writeFileSync(statePath(), JSON.stringify({ ...readState(), ...changes }) + "\n");
  } catch {
    // not worth stopping for
  }
}

const isFolder = (folder) => {
  try {
    return typeof folder === "string" && fs.statSync(folder).isDirectory();
  } catch {
    return false;
  }
};
const selectedFolder = () => {
  const { folder } = readState();
  return isFolder(folder) ? folder : null;
};
const lastFolder = () => selectedFolder() || os.homedir();
const rememberFolder = (folder) => { if (folder === null || isFolder(folder)) remember({ folder }); };

// Resolves to the page's address and whether a busy older build is still serving it.
function startServer(bin) {
  return new Promise((resolve, reject) => {
    let out = "", err = "";
    const run = spawn(bin, ["web", "--background"], {
      cwd: SMOKE ? app.getPath("userData") : lastFolder(), stdio: ["ignore", "pipe", "pipe"], windowsHide: true,
    });
    const timer = setTimeout(() => { run.kill();
      reject(new Error("Local service startup timed out (45 seconds).")); }, 45000);
    run.on("error", (error) => { clearTimeout(timer); reject(error); });
    run.stdout.on("data", (chunk) => { out += chunk; });
    run.stderr.on("data", (chunk) => { err = (err + chunk).slice(-4000); });
    run.on("close", (code) => {
      clearTimeout(timer);
      if (code === 75) return reject(Object.assign(new Error("Update in progress"), { updating: true }));
      if (SMOKE && code !== 0) return reject(new Error("Service launcher failed"));
      try {
        const server = JSON.parse(out.split("\n")[0]);
        const url = new URL(server.url);
        if (url.protocol !== "http:" || url.hostname !== "127.0.0.1" || !url.searchParams.get("token"))
          throw new Error("The CLI returned an invalid local service address.");
        resolve({ url: url.href, stale: server.stale === true });
      } catch {
        reject(new Error(err.trim() || `freehand web --background exited with status ${code}`));
      }
    });
  });
}

// While the app is open it keeps the server alive and recovers it if it stops answering. A busy older build is
// replaced once idle; ensure() checks again before stopping it, since another window may have started a task.
function keepServer(bin) {
  let misses = 0, checking = false;
  setInterval(async () => {
    if (!address || !win || restarting || checking) return;
    checking = true;
    try {
      let replace = false;
      const url = new URL(address);
      try {
        const reply = await fetch(`${url.origin}/api/ping`,
          { headers: { Authorization: `Bearer ${url.searchParams.get("token")}` }, signal: AbortSignal.timeout(5000) });
        misses = reply.ok ? 0 : misses + 1;
        if (reply.ok && serviceStale) replace = (await reply.json()).busy === false;
      } catch {
        misses += 1;
      }
      if (replace || misses >= 2) {
        misses = 0;
        try {
          await restartService(false, bin);
        } catch {
          // tried again in a minute
        }
      }
    } finally { checking = false; }
  }, 60_000);
}

function showServiceUpdate() {
  if (!win || !serviceStale) return;
  win.webContents.executeJavaScript("notice(document.documentElement.lang === 'zh-CN' ? " +
    "'应用已更新，本地服务将在当前任务结束后自动切换到新版。' : " +
    "'The app was updated. The local service will switch to the new version when running tasks finish.');")
    .catch(() => {});
}

// Asks the page to do something its own keys also do: "new", "settings", "find" (sessions), "findtext", "findnext",
// "findprev" (the conversation), "sidebar", or "folder" with a path.
const tell = (name, value) => { if (win && !desktopUpdate?.disabled) win.webContents.send("command", name, value); };

async function pickFolder() {
  if (SMOKE) return null;
  const picked = await dialog.showOpenDialog(win, { properties: ["openDirectory", "createDirectory"] });
  if (picked.canceled || !picked.filePaths.length) return null;
  rememberFolder(picked.filePaths[0]);
  return picked.filePaths[0];
}

function buildMenu() {
  if (SMOKE) return;
  const mac = process.platform === "darwin";
  const shortcuts = readState().shortcuts || {};
  const accelerator = (name, fallback) => (shortcuts[name] || fallback).replace("Mod", "CmdOrCtrl");
  const settings = { label: "Settings…", accelerator: accelerator("settings", "Mod+,"), click: () => tell("settings") };
  Menu.setApplicationMenu(Menu.buildFromTemplate([
    ...(mac ? [{ role: "appMenu", submenu: [{ role: "about" }, { type: "separator" }, settings,
                                             { type: "separator" }, { role: "hide" }, { role: "hideOthers" },
                                             { role: "unhide" }, { type: "separator" }, { role: "quit" }] }] : []),
    { label: "File", submenu: [
      { label: "New Session", accelerator: accelerator("new", "Mod+N"), click: () => tell("new") },
      { label: "Open Folder…", accelerator: "CmdOrCtrl+O",
        click: async () => { const folder = await pickFolder(); if (folder) tell("folder", folder); } },
      { label: "Go Anywhere…", accelerator: accelerator("switcher", "Mod+K"), click: () => tell("find") },
      ...(mac ? [] : [{ type: "separator" }, settings, { type: "separator" }, { role: "quit" }]),
    ] },
    { label: "Edit", submenu: [
      { role: "undo" }, { role: "redo" }, { type: "separator" }, { role: "cut" }, { role: "copy" },
      { role: "paste" }, { role: "selectAll" }, { type: "separator" },
      // Electron has no find of its own: the page's looks through the conversation, folded work included
      { label: "Find…", accelerator: "CmdOrCtrl+F", click: () => tell("findtext") },
      { label: "Find Next", accelerator: "CmdOrCtrl+G", click: () => tell("findnext") },
      { label: "Find Previous", accelerator: "CmdOrCtrl+Shift+G", click: () => tell("findprev") },
    ] },
    { label: "View", submenu: [
      ...[["files", "Files", "Alt+1"], ["git", "Git", "Alt+2"], ["terminal", "Terminal", "Alt+3"],
        ["tasks", "Inbox", "Alt+4"], ["health", "Service Health", "Alt+5"]].map(([key, label, fallback]) => ({
          label, accelerator: accelerator(key, fallback), click: () => tell("workbench", key),
        })),
      { type: "separator" }, { label: "Toggle Sidebar", accelerator: accelerator("sidebar", "Mod+B"),
        click: () => tell("sidebar") },
                               { type: "separator" }, { role: "reload" }, { role: "toggleDevTools" },
                               { type: "separator" },
                               { role: "resetZoom" }, { role: "zoomIn" }, { role: "zoomOut" },
                               { type: "separator" }, { role: "togglefullscreen" }] },
    { role: "windowMenu" },
    { label: "Help", submenu: [
      { label: "Service Health & Recovery", click: () => tell("workbench", "health") },
      { label: "Check for Updates…", click: async () => {
        const result = await checkUpdates();
        dialog.showMessageBox(win, { type: "info", message: result.message });
      } },
    ] },
  ]));
}

function createWindow(url) {
  allowedOrigin = new URL(url).origin;
  const bounds = readState().bounds || {};
  win = new BrowserWindow({
    width: bounds.width || 1280, height: bounds.height || 860, x: bounds.x, y: bounds.y, minWidth: 420,
    // shown once the page has drawn its first frame, never as an empty window first; until then, and while it is
    // resized, the window is the colour of the system's appearance
    minHeight: 480, show: false, title: "Freehand", icon: ICON,
    backgroundColor: nativeTheme?.shouldUseDarkColors ? "#0f0f11" : "#ffffff",
    // on macOS the page draws its own top edge and the window's buttons sit in the sidebar
    ...(process.platform === "darwin" ? { titleBarStyle: "hiddenInset" } : {}),
    webPreferences: { preload: path.join(__dirname, "preload.js"), contextIsolation: true, nodeIntegration: false,
                      sandbox: true, ...(SMOKE ? { disableDialogs: true } : {}) },
  });
  if (!app.isPackaged) {
    require("./development").install(win.webContents.session,
      path.join(__dirname, "..", "src", "freehand", "web"), () => allowedOrigin);
  }
  win.on("close", () => { if (!SMOKE && !win.isFullScreen()) remember({ bounds: win.getNormalBounds() }); });
  win.on("close", (event) => { if (tray && !app.isQuitting) { event.preventDefault(); win.hide(); } });
  win.on("focus", () => {
    notices.clear();
    unseenTurns = 0;
    if (app.dock) app.dock.setBadge("");
    win.flashFrame(false);
  });
  // The window shows Freehand's own page and nothing else: links the model writes open in the browser.
  win.webContents.setWindowOpenHandler(({ url: target }) => {
    if (!SMOKE && /^https?:\/\//.test(target)) shell.openExternal(target);
    return { action: "deny" };
  });
  win.webContents.on("will-navigate", (event, target) => {
    if (desktopUpdate?.disabled) return event.preventDefault();
    let targetOrigin = "";
    try { targetOrigin = new URL(target).origin; } catch { targetOrigin = ""; }
    if (targetOrigin !== allowedOrigin) {
      event.preventDefault();
      if (!SMOKE && /^https?:\/\//.test(target)) shell.openExternal(target);
    }
  });
  if (SMOKE) {
    win.webContents.on("did-fail-load", (_event, _code, _description, _url, mainFrame) => {
      if (mainFrame) finishSmoke("page load");
    });
    win.webContents.once("render-process-gone", () => finishSmoke("renderer startup"));
    win.webContents.once("did-finish-load", () => reportSmoke().catch(() => finishSmoke("renderer inspection")));
  }
  if (!SMOKE) {
    let shown = false;
    const reveal = () => {
      if (shown || !win || win.isDestroyed()) return;
      shown = true;
      win.show();
    };
    win.once("ready-to-show", reveal);
    // a page that failed to load, or never drew, still gets its window
    win.webContents.once("did-finish-load", reveal);
    win.webContents.once("did-fail-load", reveal);
  }
  win.webContents.on("did-finish-load", showServiceUpdate);
  const loading = win.loadURL(url);
  if (SMOKE) loading.catch(() => finishSmoke("page load"));
  win.webContents.on("did-navigate-in-page", (_event, target, isMainFrame) => {
    if (isMainFrame) {
      const url = new URL(target);
      if (url.origin === allowedOrigin) remember({ session: url.hash });
    }
  });
  win.on("closed", () => { win = null; notices.close(); });
}

async function reportSmoke() {
  await win.webContents.executeJavaScript("new Promise(resolve => {const started = Date.now(); " +
    "const check = () => typeof view !== 'undefined' && view.overview || Date.now() - started > 10000 " +
    "? resolve() : setTimeout(check, 100); check();})");
  const report = await win.webContents.executeJavaScript(
    "({title: document.title, page: Boolean(document.getElementById('app')), " +
    "bridge: typeof window.freehandDesktop?.pickFolder, about: document.getElementById('about')?.textContent, " +
    "headerButtons: document.querySelectorAll('.head-tools > button').length, " +
    "workspaceOverview: Boolean(document.querySelector('.workspace-menu.icon')), " +
    "ready: typeof view !== 'undefined' && Boolean(view.overview), " +
    "signedIn: !location.search.includes('token=')})");
  if (process.env.FREEHAND_DESKTOP_SHOT) {
    fs.writeFileSync(process.env.FREEHAND_DESKTOP_SHOT, (await win.webContents.capturePage()).toPNG());
  }
  console.log(JSON.stringify(report));
  if (ownSmokeService) await callService("/api/shutdown", {});
  const valid = report.page && report.ready && report.signedIn && report.bridge === "function";
  finishSmoke(valid ? null : "renderer validation");
}

function showWindow() {
  if (SMOKE || !win) return;
  if (win.isMinimized()) win.restore();
  win.show();
  win.focus();
}

// Windows shows no Dock: the icon in the notification area says the app is still running once its window is
// closed, and its menu is where it quits.
function createTray() {
  if (process.platform !== "win32" || SMOKE || tray || !win) return;
  tray = new Tray(nativeImage.createFromPath(ICON).resize({ width: 16, height: 16 }));
  tray.setToolTip("Freehand");
  tray.setContextMenu(Menu.buildFromTemplate([
    { label: "Open Freehand", click: showWindow },
    { type: "separator" },
    { label: "Quit Freehand", click: () => app.quit() },
  ]));
  tray.on("click", showWindow);
}

ipcMain.handle("pick-folder", (event) => { assertTrusted(event); return pickFolder(); });
ipcMain.handle("last-folder", (event) => { assertTrusted(event); return selectedFolder(); });
ipcMain.on("folder", (event, folder) => { if (trusted(event)) rememberFolder(folder); });
ipcMain.on("focus", (event) => {                     // a notification of the page was clicked
  if (SMOKE || !trusted(event) || !win) return;
  if (win.isMinimized()) win.restore();
  win.show();
  win.focus();
});
// A turn ended out of sight, with notifications on: Freehand's own card (notice.js), which needs no signature.
const notices = createNotices({ BrowserWindow, screen, platform: process.platform, onOpen(id) {
  if (SMOKE || !win) return;
  if (win.isMinimized()) win.restore();
  win.show();
  win.focus();
  if (id) tell("session", id);
} });
ipcMain.on("notify", (event, title, body, id, look) => {
  if (SMOKE || !trusted(event) || !win || win.isFocused()) return;
  look = look && typeof look === "object" ? look : {};
  void notices.show({ title: String(title || "Freehand").slice(0, 200), body: String(body || "").slice(0, 500),
                      id: String(id || ""), ok: Boolean(look.ok), dark: Boolean(look.dark),
                      lang: String(look.lang || "en").slice(0, 16) });
});
ipcMain.on("notice-resize", (event, height) => notices.resized(event.sender, height));
ipcMain.on("notice-open", (event, id) => notices.clicked(event.sender, id));
ipcMain.on("notice-pointer", (event, over) => notices.pointer(event.sender, over));
ipcMain.on("attention", (event) => {                 // a turn ended while the person was looking elsewhere
  if (SMOKE || !trusted(event) || !win || win.isFocused()) return;
  unseenTurns += 1;
  if (app.dock) app.dock.setBadge(String(unseenTurns)); else win.flashFrame(true);
});

// A check of a build is an app of its own: with the app's folder it would find the open app's lock and quit at once,
// reporting nothing, as if it had passed (and bring the open app's window forward).
if (SMOKE) {
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), "freehand-smoke-"));
  app.setPath("userData", profile);
  // * Only the installed-app test opts into reuse across launches. Never inherit the operator's service.
  process.env.FREEHAND_HOME = process.env.FREEHAND_DESKTOP_SMOKE_HOME || path.join(profile, "home");
  for (const name of ["OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GH_TOKEN", "GITHUB_TOKEN", "COPILOT_GITHUB_TOKEN"]) {
    delete process.env[name];
  }
  if (ownSmokeService) {
    // * Bound the life of the isolated service even if the renderer fails before the shutdown request.
    process.env.FREEHAND_WEB_IDLE_S = "30";
  }
}
if (!admitDesktop()) {
  app.exit(75);
} else if (!app.requestSingleInstanceLock()) {
  if (SMOKE) finishSmoke("instance startup");
  else app.quit();
} else {
  app.on("second-instance", showWindow);                  // the window may be hidden in the notification area
  app.on("before-quit", () => { app.isQuitting = true; });   // the server and its running turns carry on
  app.on("window-all-closed", () => SMOKE ? finishSmoke("unexpected window closure") : app.quit());
  app.whenReady().then(async () => {
    if (app.dock && !app.isPackaged && !SMOKE) app.dock.setIcon(DOCK_ICON);
    buildMenu();
    await launchWithRecovery();
    finishAdmission();
    createTray();
  });
}

const recoveryPath = () => path.join(app.getPath("userData"), "draft-recovery.json");
function trusted(event) {
  const source = event?.senderFrame?.url || "";
  try { return event.sender === win?.webContents && new URL(source).origin === allowedOrigin; } catch { return false; }
}
function assertTrusted(event) {
  if (!trusted(event)) throw new Error("Untrusted window");
}
async function callService(route, body, url = address) {
  const base = new URL(url);
  const result = await fetch(base.origin + route, { method: body === undefined ? "GET" : "POST",
    headers: { Authorization: `Bearer ${base.searchParams.get("token")}`, "Content-Type": "application/json" },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }), signal: AbortSignal.timeout(10000) });
  const data = await result.json();
  if (!result.ok) throw new Error(data.error || "The local service refused this operation.");
  return data;
}
async function replayRecovery() {
  const changes = recovery.read(recoveryPath());
  if (Object.keys(changes).length) {
    await callService("/api/workbench/state", { changes });
    recovery.ack(recoveryPath(), changes);
  }
}
async function restartService(stop = true, bin = serviceBin) {
  if (restarting) return restarting;
  if (desktopUpdate) throw new Error("Update in progress");
  restarting = (async () => {
    const hash = win ? new URL(win.webContents.getURL()).hash : readState().session || "";
    if (win) await win.webContents.executeJavaScript(
      "keepDraft(); saveDrafts(); document.body.inert = true; notice('Reconnecting to the local service…'); " +
      "window.freehandStorage?.flush()");
    if (stop && address) {
      await callService("/api/shutdown", {});
      await new Promise((resolve) => setTimeout(resolve, 750));
    }
    const server = await startServer(bin);
    serviceStale = server.stale;
    if (server.stale && server.url === address) {
      showServiceUpdate();
      return;                                         // it became busy again: leave its page and stream in place
    }
    address = server.url;
    allowedOrigin = new URL(address).origin;
    await replayRecovery();
    if (win) await win.loadURL(address + hash);
  })();
  try { await restarting; } finally {
    restarting = null;
    if (win) win.webContents.executeJavaScript("document.body.inert = false").catch(() => {});
  }
}
async function launchWithRecovery() {
  let error = "";
  while (true) {
    serviceBin = findFreehand();
    if (serviceBin) {
      try {
        const server = await startServer(serviceBin);
        address = server.url;
        serviceStale = server.stale;
        await replayRecovery();
        createWindow(address + (readState().session || ""));
        if (!SMOKE) keepServer(serviceBin);
        if (!DEVELOPMENT && !SMOKE) setTimeout(() => checkUpdates(), 15000);
        return;
      } catch (failure) {
        if (failure.updating && !SMOKE) return app.exit(75);
        error = failure.message;
      }
    } else error = "The bundled CLI is missing. Reinstall Freehand, or choose an existing CLI for development.";
    if (SMOKE) return finishSmoke(serviceBin ? "local service startup" : "CLI lookup");
    if (process.argv?.includes("--freehand-update-restart")) return app.exit(1);
    const answer = await dialog.showMessageBox({ type: "error", title: "Freehand recovery",
      message: "The local service could not start",
      detail: error + "\n\nConversations and credentials were not removed.",
      buttons: ["Retry", "Choose CLI…", "Open data folder", "Installation help", "Quit"], defaultId: 0, cancelId: 4 });
    if (answer.response === 4) { app.quit(); return; }
    if (answer.response === 1) {
      const chosen = await dialog.showOpenDialog({ title: "Choose the freehand executable", properties: ["openFile"] });
      if (!chosen.canceled && chosen.filePaths[0]) remember({ cli: chosen.filePaths[0] });
    }
    if (answer.response === 2) await shell.openPath(process.env.FREEHAND_HOME || path.join(os.homedir(), ".freehand"));
    if (answer.response === 3) await dialog.showMessageBox({ type: "info", message: "Development installation",
      detail: "Released builds include the CLI. For a source checkout, install it with:\n\n" + INSTALL });
  }
}
ipcMain.handle("file-thumbnail", async (event, file) => {
  if (!trusted(event)) throw new Error("Untrusted window");
  if (SMOKE) return "";
  // Ask the OS for a thumbnail, never launch the file or a document application. Unsupported types stay as icons.
  if (!["darwin", "win32"].includes(process.platform) || typeof file !== "string" || file.includes("\0")
    || !path.isAbsolute(file) || /^(?:\\\\|\/\/)/.test(file)
    || !/\.(pdf|xlsx?|ods|docx?|odt|pptx?|odp|pages|numbers|key)$/i.test(file)) return "";
  try {
    const stat = await fs.promises.stat(file);
    if (!stat.isFile() || stat.size > 64_000_000) return "";
    const image = await nativeImage.createThumbnailFromPath(file, { width: 320, height: 180 });
    return image.isEmpty() ? "" : image.toDataURL();
  } catch { return ""; }
});
ipcMain.handle("save-as", async (event, name) => {
  if (!trusted(event)) throw new Error("Untrusted window");
  if (SMOKE) return null;
  const result = await dialog.showSaveDialog(win, { defaultPath: path.basename(String(name || "artifact")) });
  return result.canceled ? null : result.filePath;
});
ipcMain.handle("restart-service", async (event) => {
  if (!trusted(event)) throw new Error("Untrusted window");
  await restartService(true);
  return { ok: true };
});
ipcMain.handle("save-ui-state", (event, changes) => {
  if (!trusted(event)) throw new Error("Untrusted window");
  recovery.save(recoveryPath(), changes);
});
ipcMain.handle("ack-ui-state", (event, changes) => {
  if (!trusted(event)) throw new Error("Untrusted window");
  recovery.ack(recoveryPath(), changes);
});
let installedUpdates = null;
async function checkUpdates() {
  if (SMOKE) return { message: "Updates are unavailable during smoke checks." };
  if (DEVELOPMENT) return { message: "Updates are available in installed releases, not development builds." };
  if (!installedUpdates) {
    const metadata = require("./package.json");
    let packageType = process.env.APPIMAGE ? "AppImage" : "";
    if (process.platform === "linux" && !packageType) {
      try { packageType = fs.readFileSync(path.join(process.resourcesPath, "package-type"), "utf8").trim(); }
      catch { /* unpacked Linux builds use manual downloads */ }
    }
    const { createUpdates, prepareMacInstall } = require("./updates");
    installedUpdates = createUpdates({ currentVersion: app.getVersion(),
      channel: metadata.freehandUpdateChannel, macSigned: metadata.freehandMacSigned === true,
      platform: process.platform, arch: app.runningUnderARM64Translation ? "arm64" : process.arch, packageType,
      getUpdater: () => require("electron-updater").autoUpdater,
      showDialog: (options) => dialog.showMessageBox(win, options), openExternal: (url) => shell.openExternal(url),
      callService, prepareInstall: () => prepareMacInstall(require("electron").autoUpdater),
      recoverService: () => restartService(false), saveDrafts: async () => {
        if (!win || win.isDestroyed()) throw new Error("No window to save");
        await win.webContents.executeJavaScript("keepDraft(); saveDrafts(); window.freehandStorage?.flush()");
      },
    });
  }
  return installedUpdates();
}
ipcMain.handle("check-updates", (event) => {
  if (!trusted(event)) throw new Error("Untrusted window");
  return checkUpdates();
});

ipcMain.handle("set-shortcuts", (event, keys) => {
  if (!trusted(event) || !keys || typeof keys !== "object") throw new Error("Untrusted shortcut request");
  const allowed = new Set(["new", "switcher", "settings", "sidebar", "files", "git", "terminal", "tasks", "health",
    "panel"]);
  const values = Object.values(keys);
  if (new Set(values).size !== values.length || Object.entries(keys).some(([key, value]) => !allowed.has(key)
    || typeof value !== "string" || !/^(?:Mod\+)?(?:Alt\+)?(?:Shift\+)?[A-Z0-9,./;`=-]$/.test(value)
    || !value.includes("+") || ["Mod+Q", "Mod+W", "Mod+R", "Mod+L", "Mod+T", "Mod+C", "Mod+V", "Mod+X",
      "Mod+Z", "Mod+A"].includes(value))) throw new Error("Invalid or conflicting shortcut");
  remember({ shortcuts: keys });
  buildMenu();
});
