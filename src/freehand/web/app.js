// The page of `freehand web` and of the desktop app. No dependencies: it talks to server.py with fetch and one
// EventSource per open session, and draws what control.py reports. md.js turns text into markup.
"use strict";

const $ = (id) => document.getElementById(id);
const el = (tag, cls, text) => {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
};
const ICONS = {
  menu: "M4 7h16M4 12h16M4 17h16", more: "M5 12h.01M12 12h.01M19 12h.01", send: "M12 19V5M5 12l7-7 7 7",
  moreVertical: "M12 5h.01M12 12h.01M12 19h.01", overview: "M5 4h14v16H5zM8 8h8M8 12h8M8 16h5",
  stop: "M8.5 8.5h7v7h-7z", close: "M6 6l12 12M18 6L6 18", check: "M5 12.5l4.5 4.5L19 7.5",
  plus: "M12 5v14M5 12h14", search: "M17.5 11a6.5 6.5 0 1 1-13 0 6.5 6.5 0 0 1 13 0zM20 20l-4.4-4.4",
  chev: "M9 6l6 6-6 6", down: "M7 10l5 5 5-5", up: "M7 14l5-5 5 5", back: "M15 6l-6 6 6 6",
  external: "M14 4h6v6M20 4l-9 9M18 14v6H4V6h6",
  phone: "M8.5 3h7A1.5 1.5 0 0 1 17 4.5v15a1.5 1.5 0 0 1-1.5 1.5h-7A1.5 1.5 0 0 1 7 19.5v-15A1.5 1.5 0 0 1 8.5 3z"
    + "M11 18h2",
  monitor: "M4 5h16v11H4zM9 20h6M12 16v4",
  sun: "M12 16a4 4 0 1 0 0-8 4 4 0 0 0 0 8zM12 2.5v2M12 19.5v2M4.6 4.6L6 6M18 18l1.4 1.4M2.5 12h2M19.5 12h2"
    + "M4.6 19.4L6 18M18 6l1.4-1.4",
  moon: "M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z",
  globe: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM3.5 9h17M3.5 15h17M12 3c2.4 2.5 3.6 5.5 3.6 9s-1.2 6.5-3.6 9"
    + "c-2.4-2.5-3.6-5.5-3.6-9S9.6 5.5 12 3z",
  trash: "M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3",
  pencil: "M4 20l4.5-1 10-10a2.1 2.1 0 0 0-3-3l-10 10L4 20zM14 7l3 3",
  copy: "M9 9h10v10H9zM5 15V5h10",
  rewind: "M4.5 9.5A8 8 0 1 1 6 16.5M4 4.5v5h5",
  branch: "M6 4v10M6 20a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5zM18 9.5a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5zM18 9.5c0 5-6 4-11 7",
  pin: "M9 4h6M10 4v5.5L7 13h10l-3-3.5V4M12 13v7",
  side: "M4 5h16v14H4zM9.5 5v14",
  file: "M7 3h7l4 4v14H7zM14 3v4h4",
  folder: "M3 7V5h6l2 2h10v13H3z", folderOpen: "M3 20V5h6l2 2h8v3M3 20l3-10h15l-3 10z", refresh: "M20 5v5h-5M20 10a8 8 0 1 0-1 7",
  terminal: "M3 5h18v14H3zM6 9l3 3-3 3M12 15h5",
  play: "M8 5.5v13l10.5-6.5z", panel: "M4 5h16v14H4zM14.5 5v14", code: "M8.5 7.5L4 12l4.5 4.5M15.5 7.5L20 12l-4.5 4.5",
  gitbranch: "M6.5 3.5v10.5M6.5 20.5a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5zM17.5 8.5a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5z"
    + "M17.5 8.5a8.5 8.5 0 0 1-8.6 8.4",
  gear: "M10.2 5.3L10.6 2.9h2.8l.4 2.4L15.5 6l1.9-1.4 2 2L18 8.5l.7 1.7 2.4.4v2.8l-2.4.4-.7 1.7 1.4 1.9-2 2L15.5 18"
    + "l-1.7.7-.4 2.4h-2.8l-.4-2.4L8.5 18l-1.9 1.4-2-2L6 15.5l-.7-1.7-2.4-.4v-2.8l2.4-.4.7-1.7-1.4-1.9 2-2L8.5 6z"
    + "M15 12a3 3 0 1 1-6 0 3 3 0 0 1 6 0z",
  star: "M12 3.8l2.5 5.1 5.6.8-4.05 3.95.95 5.6L12 16.6l-5 2.65.95-5.6L3.9 9.7l5.6-.8z",
  git: "M12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6zM3 12h6M15 12h6",
  inbox: "M4 13h4.5l1.5 2.5h4l1.5-2.5H20M4 13l2.5-8h11L20 13v6H4z",
  activity: "M3 12h4l3-7 4 14 3-7h4",
  prompt: "M5 7.5l4.5 4.5L5 16.5M12 17h7", columns: "M4 5h16v14H4zM12 5v14",
  wrap: "M4 6h16M4 12h12.5a3 3 0 0 1 0 6H13M15 16l-2 2 2 2M4 18h5",
  checkCircle: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM8.5 12.5l2.5 2.5 4.5-5",
};
const icon = (name) => {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("class", "i");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", ICONS[name]);
  if (name === "more" || name === "moreVertical") path.setAttribute("stroke-width", "2.6");
  svg.append(path);
  return svg;
};
// Activity's trace, and the logo's colours it takes while something works: drawn twice over its width, mirrored,
// and slid along by that much so the loop has no seam
const activityGlyph = () => {
  const ns = "http://www.w3.org/2000/svg", svg = icon("activity");
  const node = (name, attrs) => {
    const n = document.createElementNS(ns, name);
    for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
    return n;
  };
  const grad = node("linearGradient", { id: "activity-flow", gradientUnits: "userSpaceOnUse", spreadMethod: "reflect",
                                        x1: "3", y1: "0", x2: "21", y2: "0" });
  const colors = ["#ffc42e", "#ff8a2a", "#ff4a4a", "#ff4d8d", "#d43dd0", "#7a4dff", "#3a78ff", "#22c3f3"];
  colors.forEach((c, n) => grad.append(node("stop", { offset: String(n / (colors.length - 1)), "stop-color": c })));
  if (!matchMedia("(prefers-reduced-motion: reduce)").matches) {
    grad.append(node("animateTransform", { attributeName: "gradientTransform", type: "translate", from: "0 0",
                                           to: "36 0", dur: "4s", repeatCount: "indefinite" }));
  }
  const defs = node("defs", {});
  defs.append(grad);
  svg.prepend(defs);
  return svg;
};
const desktop = window.freehandDesktop || null;
const MOD = /Mac|iPhone|iPad/.test(navigator.platform) ? "⌘" : "Ctrl+";
const view = {
  opening: null, openingCwd: undefined, sendNav: null,
  cwd: undefined, overview: null, session: null, state: null, stream: null, text: null, tool: null, tools: new Map(),
  group: null, working: null, pendingRender: false, paced: new Set(), waiting: [], images: [], turnStart: 0,
  label: "", workDescription: "", filter: "",
  editing: null, popupItems: [], popupAt: 0, popupPick: null, drawer: null,
  userMessages: new Set(), sending: false, diag: [], sent: [], files: [], commands: [], projectsShown: 0,
  busyIds: null, changes: null, retry: null, retryTimer: null, callNodes: new Set(), assetTicket: "",
  assetTimer: null, loadingSession: null, failedSession: null,
};
// What only this browser needs to remember (which projects are folded): gone in a private window, and that is fine.
const recall = (key, fallback) => {
  try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; }
};
const keep = (key, value) => { try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* not kept */ } };
view.folded = new Set(recall("folded", []));
view.sectionsFolded = new Set(recall("sectionsFolded", []));   // Pinned, Conversations or Projects, folded
view.unfolded = new Set();                            // projects showing every session, not only the latest few
view.next = recall("next", null);                     // the model and effort picked before there is a session

// One fetch's answer, as api() and the group fetches both read one: a 401/403 is the page outliving its server
// (STALE), anything else not-ok raises the server's message. The group fetches share this so they cannot show
// "The request failed." where api() would say the page is stale. Not named "answer": tests assign that global.
const readResponse = async (response) => {
  const data = await response.json().catch((err) => {
    if (err?.name === "AbortError") throw err;
    return { error: `The server answered ${response.status}.` };
  });
  if (response.status === 401 || response.status === 403) throw Object.assign(new Error(STALE), { code: "stale" });
  if (!response.ok) {
    throw Object.assign(new Error(data.error || "The request failed."), data, { httpStatus: response.status });
  }
  return data;
};

async function api(path, body = undefined, { signal } = {}) {
  const headers = { ...window.freehandAuthHeaders() };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const options = body === undefined ? { headers } : { method: "POST", headers, body: JSON.stringify(body) };
  if (signal) options.signal = signal;
  let response;
  try {
    response = await fetch(path, options);
  } catch (err) {
    if (err?.name === "AbortError" || signal?.aborted) {
      throw Object.assign(new Error("Aborted"), { name: "AbortError", code: "aborted" });
    }
    throw Object.assign(new Error(GONE), { code: "gone" });
  }
  return readResponse(response);
}
const GONE = "Freehand's server cannot be reached. Is `freehand web` still running? What you typed is kept.";
const STALE = "This page is from a server that has since restarted. Open the address `freehand web` printed "
  + "(running it again prints it); what you typed is kept.";
const at = (path) => `/api/sessions/${view.session}/${path}`;
const withTicket = (path, ticket) => `${path}${path.includes("?") ? "&" : "?"}ticket=${encodeURIComponent(ticket)}`;
const authURL = (path) => {
  if (!view.assetTicket) throw new Error("This conversation has no asset ticket; reopen it.");
  return withTicket(path, view.assetTicket);
};
const scheduleAssetTicket = (id, expiresIn) => {
  clearTimeout(view.assetTimer);
  view.assetTimer = null;
  if (!(Number(expiresIn) > 0)) return;
  view.assetTimer = setTimeout(() => { if (view.session === id) void refreshAssetTicket(id); },
                               Math.max(250, Number(expiresIn) * 500));
};
// The ticket the page holds is given more time, not replaced: the URLs already built with it (an image not loaded
// yet, the event stream when it reconnects) carry it, and a new one would leave them refused once the old ran out.
const refreshAssetTicket = async (id) => {
  const held = view.assetTicket, load = sessionLoad;
  const current = () => view.session === id && load === sessionLoad;
  try {
    const scope = encodeURIComponent(`/api/sessions/${id}/`);
    const data = await api(`/api/ticket?scope=${scope}&held=${encodeURIComponent(held)}`);
    if (!current()) return;
    view.assetTicket = data.ticket;
    scheduleAssetTicket(id, data.expires_in);
    // It had run out all the same (the computer slept past it): what the page built with it is refused now, so
    // the session is loaded again, as it is after a lost connection.
    if (data.ticket !== held) guard(openSession)(id);
  } catch {
    if (current()) view.assetTimer = setTimeout(() => { void refreshAssetTicket(id); }, 30000);
  }
};
const exportSession = async (id, format = "") => {
  try {
    const blob = await fetchBlob(`/api/sessions/${id}/export${format ? `?format=${format}` : ""}`);
    saveBlob(blob, `freehand-${id}.${format || "html"}`);
  } catch (err) {
    notice(err.message);
  }
};
const downloadFile = async (sid, path, name) => {
  try {
    saveBlob(await fetchBlob(`/api/sessions/${sid}/download?path=${encodeURIComponent(path)}`), name);
  } catch (err) {
    notice(err.message);
  }
};
const fetchBlob = async (path) => {
  let response;
  try {
    response = await fetch(path, { headers: window.freehandAuthHeaders() });
  } catch {
    throw Object.assign(new Error(GONE), { code: "gone" });
  }
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw Object.assign(new Error(data.error || `The server answered ${response.status}.`), data,
                          { httpStatus: response.status });
  }
  return response.blob();
};
const saveBlob = (blob, name) => {
  const url = URL.createObjectURL(blob);
  const a = el("a");
  a.href = url;
  a.download = name;
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
};
const locationBody = () => view.cwd === null ? { project: null } : { cwd: view.cwd };
const withCwd = (path) => view.cwd === undefined ? path
  : `${path}${path.includes("?") ? "&" : "?"}${view.cwd === null ? "no_project=1"
    : `cwd=${encodeURIComponent(view.cwd)}`}`;
// The other saved connections' model lists are fetched with fetch rather than api(): the panel's group requests
// must not be mistaken for the default list's (an upstream picker test holds every /api/models request it sees).
// Errors surface as the server's message, shown inline in the connection's group.
const fetchConnectionModels = async (id, scope = "") => {
  let response;
  try {
    const query = new URLSearchParams({ connection: id });
    if (scope) query.set("models_scope", scope);
    response = await fetch(withCwd(`/api/models?${query}`), { headers: window.freehandAuthHeaders() });
  } catch {
    throw Object.assign(new Error(GONE), { code: "gone" });
  }
  return readResponse(response);
};

// ---- small things -------------------------------------------------------------------------------------------------
const cap = (text) => text.charAt(0).toUpperCase() + text.slice(1);

// A popover shares the browser's top layer with modal dialogs; z-index alone cannot put a notice above them.
const toastHost = $("toasts");
let toastObserver = null;
function placeToasts() {
  const host = toastHost;
  const parent = host.childElementCount
    ? [...document.querySelectorAll("dialog[open]")].at(-1) || document.body : document.body;
  const popover = typeof host.showPopover === "function";
  if (popover) host.setAttribute("popover", "manual");
  if (host.parentElement !== parent || !host.childElementCount) {
    if (popover && host.matches(":popover-open")) host.hidePopover();
    if (host.parentElement !== parent) parent.append(host);
  }
  // Keeping the host inside the active dialog also keeps Undo buttons out of the modal's inert subtree.
  if (popover && host.childElementCount && !host.matches(":popover-open")) host.showPopover();
}

// *mark* "done": a finished session's notice, led by the same check as its notification
function toast(text, action = null, mark = null) {
  const host = toastHost, node = el("div", "toast");
  if (mark === "done") {
    const badge = el("span", "toast-mark");
    badge.setAttribute("aria-hidden", "true");
    badge.append(icon("check"));
    node.append(badge);
  }
  node.append(el("span", "toast-message", cap(text)));
  let timer;
  const pause = () => clearTimeout(timer);
  const leave = () => {
    if (!node.isConnected) return;
    node.classList.add("out");
    setTimeout(() => node.remove(), 200);
  };
  const arm = () => { pause(); timer = setTimeout(leave, action ? 6000 : 3000); };
  node.addEventListener("pointerenter", pause);
  node.addEventListener("pointerleave", arm);
  node.addEventListener("focusin", pause);
  node.addEventListener("focusout", (event) => { if (!node.contains(event.relatedTarget)) arm(); });
  if (action) {
    const button = el("button", "", action[0]);
    button.type = "button";
    button.addEventListener("click", () => { pause(); node.remove(); action[1](); });
    node.append(button);
  }
  if (!toastObserver) {
    toastObserver = new MutationObserver((records) => {
      if (records.some((r) => r.target === host || r.target instanceof HTMLDialogElement
        || [...r.addedNodes, ...r.removedNodes].some((n) => n instanceof HTMLDialogElement))) placeToasts();
    });
    toastObserver.observe(document.body, { childList: true, subtree: true, attributes: true,
      attributeFilter: ["open"] });
  }
  host.append(node);
  placeToasts();
  arm();
  return node;
}

// For a screen reader: said once, politely (the conversation itself is not a live region, or every word of a
// streaming reply would be read out as it comes).
function announce(text) {
  const box = $("announce");
  box.textContent = "";
  setTimeout(() => { box.textContent = text; }, 50);
}

function recordDiag(where, detail) {
  view.diag.push({ at: new Date().toISOString(), where, detail: String(detail || "").slice(0, 500) });
  if (view.diag.length > 30) view.diag.shift();
}

function notice(text, { copyDiag = false } = {}) {
  const box = $("notice");
  box.replaceChildren();
  if (!text) { box.hidden = true; return; }
  box.append(el("span", "", text));
  const close = el("button", "icon close", "✕");
  close.type = "button";
  close.setAttribute("aria-label", "Dismiss");
  close.addEventListener("click", () => { notice(""); input.focus(); });
  if (copyDiag && view.diag.length) {
    const btn = el("button", "btn", "Copy diagnostics");
    btn.type = "button";
    btn.style.marginLeft = "10px";
    btn.addEventListener("click", () => {
      const payload = { version: view.overview?.version, platform: desktop?.platform || "web",
                        session: view.session, errors: view.diag };
      copy(JSON.stringify(payload, null, 2), "diagnostics copied");
    });
    box.append(btn);
  }
  box.append(close);
  box.hidden = false;
}

const guard = (fn, scoped = false) => async (...args) => {
  const load = sessionLoad;
  try {
    return await fn(...args);
  } catch (err) {
    if (err?.name === "AbortError" || err?.code === "aborted") return undefined;
    recordDiag("ui", err?.stack || err?.message || err);
    if (!scoped || load === sessionLoad) {
      notice(err?.message || "Something went wrong.", { copyDiag: !(err && err.code) });
    }
    return undefined;
  }
};

window.addEventListener("error", (event) => {
  recordDiag("error", event.error?.stack || event.message);
  notice(`Unexpected interface error: ${event.message || "unknown"}`, { copyDiag: true });
});
// A site icon that does not load (offline, blocked, no icon) becomes the local globe, now and in later renders.
document.addEventListener("error", (event) => {
  const img = event.target;
  if (!(img instanceof HTMLImageElement) || !img.classList.contains("web-favicon")) return;
  faviconFailed.add(img.dataset.host);
  img.outerHTML = glyph("globe", "i web-icon");
}, true);
window.addEventListener("unhandledrejection", (event) => {
  const msg = event.reason?.message || String(event.reason || "unhandled promise rejection");
  recordDiag("rejection", event.reason?.stack || msg);
  notice(`Unexpected error: ${msg}`, { copyDiag: true });
});

async function copy(text, said = "copied", button = null) {
  try {
    await navigator.clipboard.writeText(text);
    if (button) {
      if (!button._copyOriginal) button._copyOriginal = [button.innerHTML, button.title,
                                                        button.getAttribute("aria-label")];
      clearTimeout(button._copyTimer);
      button.replaceChildren(icon("check"));
      button.classList.add("copied");
      button.title = "Copied";
      button.setAttribute("aria-label", "Copied");
      button._copyTimer = setTimeout(() => {
        const [html, title, label] = button._copyOriginal;
        button.innerHTML = html;
        button.title = title;
        if (label === null) button.removeAttribute("aria-label"); else button.setAttribute("aria-label", label);
        button.classList.remove("copied");
        button._copyOriginal = null;
      }, 1600);
      announce(said);
    } else toast(said);
  } catch {
    toast("could not reach the clipboard");
  }
}

const tokens = (n) => n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1000 ? `${(n / 1000).toFixed(n >= 1e5 ? 0 : 1)}K`
  : String(n || 0);
const short = (path) => path === null ? "No project" : view.overview && path.startsWith(view.overview.home)
  ? "~" + path.slice(view.overview.home.length) : path;
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

function duration(s) {
  s = Math.round(s);
  return s >= 3600 ? `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`
    : s >= 60 ? `${Math.floor(s / 60)}m ${s % 60}s` : `${s}s`;
}

const when = (ts) => {
  const s = Math.max(Date.now() / 1000 - ts, 0);
  return s < 90 ? "now" : s < 3600 ? `${Math.round(s / 60)}m` : s < 86400 ? `${Math.round(s / 3600)}h`
    : s < 7 * 86400 ? `${Math.round(s / 86400)}d`
      : new Date(ts * 1000).toLocaleDateString(undefined, { month: "short", day: "numeric" });
};
const baseName = (path) => path.split("/").filter(Boolean).pop() || "/";
// "none" is thinking off; a model that only turns thinking on or off is offered ["none", "high"]: off and on.
const effortName = (effort, offered) => (effort === "none" ? "Off"
  : effort === "high" && offered?.length === 2 && offered[0] === "none" ? "On"
  : ({ xhigh: "Extra high" })[effort] || cap(effort));
// The levels in order, as the server has them (session.fit_effort): the nearest offered one, a higher one on a tie,
// and thinking is never turned off in place of a level.
const LEVELS = ["none", "low", "medium", "high", "xhigh", "max"];
function fitEffort(effort, offered) {
  if (!offered?.length || offered.includes(effort)) return effort;
  const at = LEVELS.includes(effort) ? LEVELS.indexOf(effort) : LEVELS.indexOf("high");
  const on = offered.filter((e) => e !== "none"), choices = on.length ? on : offered;
  const far = (e) => Math.abs(LEVELS.indexOf(e) - at);
  return choices.reduce((best, e) => (far(e) < far(best) || (far(e) === far(best)
    && LEVELS.indexOf(e) > LEVELS.indexOf(best)) ? e : best));
}

function applyTheme(theme = "dark") {
  if (theme === "light" || theme === "dark") document.documentElement.dataset.theme = theme;
  else delete document.documentElement.dataset.theme;
}

// A small menu next to what was clicked: [label, action, cls] rows, "-" for a rule, a bare string for a heading.
function closeMenus() {
  document.querySelectorAll(".pop").forEach((p) => { if (p._cleanup) p._cleanup(); p.remove(); });
  document.querySelectorAll("[data-menu].open").forEach((b) => b.classList.remove("open"));
  view.menuFrom?.setAttribute("aria-expanded", "false");
  view.menuFrom = null;
}

function sameMenu(anchor) {
  return view.menuFrom === anchor
    || Boolean(anchor.dataset.menu && anchor.dataset.menu === view.menuFrom?.dataset.menu);
}

function toggleMenuClosed(anchor) {
  if (!document.querySelector(".pop") || !sameMenu(anchor)) return false;
  leaveMenu();
  return true;
}

// Esc out of a menu: back to the button that opened it (or the one drawn in its place since), else the input.
function leaveMenu() {
  const from = view.menuFrom;
  closeMenus();
  const again = from && !from.isConnected && from.dataset.menu
    ? document.querySelector(`[data-menu="${CSS.escape(from.dataset.menu)}"]`) : from;
  // a row's button shows only while the row is hovered or focused: shown for the focus to land, then kept by it
  if (again && again.isConnected) again.classList.add("open");
  if (again && again.isConnected && again.offsetParent !== null) again.focus(); else input.focus();
  if (again) again.classList.remove("open");
}

function watchMenu(pop, anchor) {
  const away = (event) => {
    const trigger = event.target.closest?.("[data-menu]");
    if (pop.contains(event.target) || anchor.contains(event.target) || (trigger && sameMenu(trigger))) return;
    closeMenus();
  };
  const resized = () => {
    if (pop.contains(document.activeElement)) leaveMenu(); else closeMenus();
  };
  pop._cleanup = () => {
    document.removeEventListener("pointerdown", away, true);
    document.removeEventListener("focusin", away);
    removeEventListener("resize", resized);
  };
  document.addEventListener("pointerdown", away, true);
  document.addEventListener("focusin", away);
  addEventListener("resize", resized);
}

// A menu grows out of its control: from the side it opened on, at the control's middle.
function growFrom(pop, box, left, below) {
  const x = Math.min(Math.max(box.left + box.width / 2 - left, 0), pop.offsetWidth);
  pop.style.transformOrigin = `${Math.round(x)}px ${below ? "top" : "bottom"}`;
}

function popMenu(anchor, rows, cls = "") {
  if (toggleMenuClosed(anchor)) return;
  closeMenus();
  view.menuFrom = anchor;
  anchor.setAttribute("aria-expanded", "true");
  if (anchor.dataset.menu) anchor.classList.add("open");      // its row's button stays in sight while it is open
  const pop = el("div", `pop ${cls}`.trim());
  for (const row of rows) {
    if (row === "-") { pop.append(el("hr")); continue; }
    if (typeof row === "string") { pop.append(el("div", "sub", row)); continue; }
    const [label, action, cls] = row;
    const button = el("button", cls || "");
    button.append(label);
    button.type = "button";
    button.addEventListener("click", () => { closeMenus(); action(); });
    pop.append(button);
  }
  pop.tabIndex = -1;
  pop.setAttribute("role", "menu");
  pop.querySelectorAll("button").forEach((b) => b.setAttribute("role", "menuitem"));
  let prefix = "", typedAt = 0;
  pop.addEventListener("keydown", (event) => {
    if (composing(event) || event.ctrlKey || event.metaKey || event.altKey) return;
    // Let the browser move from the trigger to its next/previous control after dismissing the menu.
    if (event.key === "Tab") { leaveMenu(); return; }
    const items = [...pop.querySelectorAll('button:not(:disabled)')];
    const at = items.indexOf(document.activeElement);
    if (event.key.length === 1 && event.key.trim()) {
      event.preventDefault();
      const letter = event.key.toLocaleLowerCase(), now = Date.now();
      prefix = now - typedAt < 700 ? prefix + letter : letter;
      typedAt = now;
      if ([...prefix].every((c) => c === letter)) prefix = letter;
      [...items.slice(at + 1), ...items.slice(0, at + 1)].find((b) =>
        (b.querySelector(".menu-label") || b).textContent.trim().toLocaleLowerCase().startsWith(prefix))?.focus();
    } else if (["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) {
      event.preventDefault();
      const next = event.key === "Home" ? 0 : event.key === "End" ? items.length - 1
        : (at + (event.key === "ArrowDown" ? 1 : items.length - 1)
           + (at < 0 && event.key === "ArrowUp" ? 1 : 0)) % items.length;
      items[next]?.focus();
    }
  });
  document.body.append(pop);
  setTimeout(() => { if (pop.isConnected) pop.focus({ preventScroll: true }); });
  const box = anchor.getBoundingClientRect();
  const left = Math.min(Math.max(box.right - pop.offsetWidth, 8), innerWidth - pop.offsetWidth - 8);
  const below = box.bottom + 6 + pop.offsetHeight < innerHeight;
  pop.style.left = `${left}px`;
  pop.style.top = `${below ? box.bottom + 6 : Math.max(box.top - pop.offsetHeight - 6, 8)}px`;
  growFrom(pop, box, left, below);
  watchMenu(pop, anchor);
  return pop;
}

// ---- dialogs ------------------------------------------------------------------------------------------------------
const dialog = $("dialog");
let dialogResolve = null;
// A dismissal is a click on the backdrop, not a drag that happens to end there.
function dismissOnOutside(box, done) {
  let down = null;
  const outside = (event) => {
    if (!box.open || [...document.querySelectorAll("dialog[open]")].at(-1) !== box) return false;
    if (box.classList.contains("picture")) {
      return !event.target.closest("img,button,a,input,select,textarea,.picture-controls");
    }
    if (event.target !== box) return false;
    const r = box.getBoundingClientRect();
    return event.clientX < r.left || event.clientX > r.right || event.clientY < r.top || event.clientY > r.bottom;
  };
  const start = (event) => {
    down = event.button === 0 && outside(event) ? { id: event.pointerId, x: event.clientX, y: event.clientY } : null;
  };
  const finish = (event) => {
    const dismiss = down && down.id === event.pointerId && outside(event)
      && Math.hypot(event.clientX - down.x, event.clientY - down.y) < 6;
    down = null;
    if (dismiss) { event.preventDefault(); event.stopPropagation(); done(null); }
  };
  const cancel = () => { down = null; };
  box.addEventListener("pointerdown", start);
  box.addEventListener("pointerup", finish);
  box.addEventListener("pointercancel", cancel);
  return () => {
    box.removeEventListener("pointerdown", start);
    box.removeEventListener("pointerup", finish);
    box.removeEventListener("pointercancel", cancel);
  };
}

function openDialog(build, cls = "") {
  if (document.querySelector(".pop")) leaveMenu();
  // Settings stays open under a question it asks (remove this? which name?): that one gets a dialog of its own,
  // on top, and the settings page is there as it was when it is answered.
  if (dialog.open && dialog.classList.contains("settings") && !cls.includes("settings")) {
    return stackedDialog(build, cls);
  }
  if (dialog.open) {                                  // never throw InvalidStateError on nested/repeated open
    const prev = dialogResolve;
    dialogResolve = null;
    dialog.close();
    if (prev) prev(null);
  }
  return new Promise((resolve) => {
    dialog.className = cls;
    dialog.onkeydown = null;
    dialog.removeAttribute("aria-label");
    dialog.removeAttribute("aria-labelledby");
    dialog.replaceChildren();
    let settled = false, cleanOutside = () => {};
    const done = (value) => {
      if (settled) return;
      settled = true;
      cleanOutside();
      dialog.removeEventListener("close", closed);
      if (dialogResolve === done) dialogResolve = null;
      document.querySelectorAll("dialog.stacked[open]").forEach(box => box.close());
      if (dialog.open) dialog.close();
      resolve(value);
      setTimeout(() => {                              // back to the message, unless what was chosen moved it
        if (!dialog.open && (!document.activeElement || document.activeElement === document.body)) input.focus();
      });
    };
    // Native menu commands and callers can close the element without using this dialog's buttons.
    const closed = () => { if (!dialog.open) done(null); };
    dialog.addEventListener("close", closed);
    dialogResolve = done;
    build(dialog, done);
    dialog.oncancel = cancelling(dialog, done);
    cleanOutside = dismissOnOutside(dialog, done);
    dialog.showModal();
    dialog.focus();                                   // not its first button: nothing is chosen until the person does
  });
}

function cancelling(box, done) {
  return (event) => {
    event.preventDefault();
    const field = document.activeElement;
    // a key half pasted into a field: Esc leaves the field, a second Esc the dialog
    if (field && box.contains(field) && field.tagName === "INPUT" && field.value
        && ["text", "password", "search", "email", "url", "tel", "number"].includes(field.type)) {
      field.blur(); return;
    }
    done(null);
  };
}

function stackedDialog(build, cls) {
  document.querySelector("dialog.stacked")?.close();
  const box = el("dialog", `${cls} stacked`.trim());
  box.tabIndex = -1;
  document.body.append(box);
  return new Promise((resolve) => {
    let settled = false, cleanOutside = () => {};
    const done = (value) => {
      if (settled) return;
      settled = true;
      cleanOutside();
      if (box.open) box.close();
      box.remove();
      resolve(value);
    };
    box.addEventListener("close", () => done(null));
    build(box, done);
    box.oncancel = cancelling(box, done);
    cleanOutside = dismissOnOutside(box, done);
    box.showModal();
    box.focus();
  });
}

function choose(title, text, options) {
  return openDialog((box, done) => {
    box.append(el("h2", "", title));
    if (text) box.append(typeof text === "string" ? el("p", "", text) : text);
    const list = el("div", "choices");
    for (const option of options) {
      const button = el("button", option.current ? "current" : "", option.label);
      button.type = "button";
      if (option.detail) button.append(el("small", "", option.detail));
      button.addEventListener("click", () => done(option.value));
      list.append(button);
    }
    box.append(list);
  });
}

function askText(title, text, value = "", { secret = false, action = "OK" } = {}) {
  return openDialog((box, done) => {
    const form = el("form");
    const input = el("input");
    input.type = secret ? "password" : "text";
    input.value = value;
    input.autocomplete = "off";
    input.spellcheck = false;
    const row = el("div", "row");
    const cancel = el("button", "btn", "Cancel"), ok = el("button", "btn ink", action);
    cancel.type = "button";
    cancel.addEventListener("click", () => done(null));
    row.append(cancel, ok);
    form.append(el("h2", "", title), el("p", "", text), input, row);
    form.addEventListener("submit", (event) => { event.preventDefault(); done(input.value.trim() || null); });
    box.append(form);
    setTimeout(() => input.select());
  });
}

function confirmDialog(title, text, action, { danger = false, extra = null } = {}) {
  return openDialog((box, done) => {
    box.append(el("h2", "", title), el("p", "", text));
    if (extra) box.append(extra);
    const row = el("div", "row");
    const cancel = el("button", "btn", "Cancel"), ok = el("button", danger ? "btn danger" : "btn ink", action);
    cancel.addEventListener("click", () => done(false));
    ok.addEventListener("click", () => done(true));
    row.append(cancel, ok);
    box.append(row);
  });
}

// ---- the conversation ---------------------------------------------------------------------------------------------
const log = $("log");
// Following the newest lines until the person scrolls up, by any amount; back at the bottom, following again.
const fromBottom = () => log.scrollHeight - log.scrollTop - log.clientHeight;
const nearBottom = () => view.stuck !== false;
const syncLatest = () => {
  const b = $("latest");
  if (b) {
    b.hidden = (nearBottom() && fromBottom() < 140) || !view.session;
    b.textContent = view.unseenContent ? "New content · Back to latest ↓" : "Back to latest ↓";
  }
};
let lastScrollTop = 0;                                // where the page last put it, or the person did
let composerClamp = null;
const toBottom = () => {
  composerClamp = null;
  view.stuck = true;
  view.unseenContent = false;
  log.scrollTop = log.scrollHeight;
  lastScrollTop = log.scrollTop;
  syncLatest();
};
function followScroll() {
  // * A taller log can force the reader to its new bottom without a request to follow incoming text.
  if (composerClamp) {
    const automatic = log.scrollTop === composerClamp.expected;
    if (!automatic || !view.composerCollapsed) composerClamp = null;
    if (automatic) return;
  }
  if (log.scrollTop < lastScrollTop - 1) view.stuck = fromBottom() < 8;      // up: let go, unless at the bottom
  else if (fromBottom() < 24) { view.stuck = true; view.unseenContent = false; }
  lastScrollTop = log.scrollTop;
  syncLatest();
}

function add(node, where) {
  if (!node.dataset.seq) node.dataset.seq = String(view.seq = (view.seq || 0) + 1);   // the order things came in
  const stick = !view.replaying && nearBottom();
  const parent = where || log;
  // while the model works its line stays last, at the foot of the turn: what comes in goes in above it
  const line = parent === log ? view.working || (log.lastElementChild?.matches(".turn.live") ? log.lastElementChild
    : null) : null;
  if (line && line !== node) log.insertBefore(node, line); else parent.appendChild(node);
  if (!view.replaying) {
    if (stick) toBottom(); else syncLatest();
  }
  return node;
}

// A first line as a title, as the server makes one (session.clip_title): ended at a word, with an ellipsis, instead
// of cut in the middle of one until the server's comes.
function clipTitle(text, limit = 80) {
  const line = String(text || "").trim().split("\n")[0];
  if (line.length <= limit) return line;
  const cut = line.slice(0, limit - 1), space = cut.lastIndexOf(" ");
  return (space > limit / 2 ? cut.slice(0, space) : cut).replace(/[\s,.;:!?-]+$/, "") + "…";
}

const calm = () => matchMedia("(prefers-reduced-motion: reduce)").matches;

// what just came in settles into place, once; history read back is simply there
function freshly(node) {
  node.classList.add("fresh");
  setTimeout(() => node.classList.remove("fresh"), 450);
}

function scheduleRender() {
  if (view.pendingRender) return;
  view.pendingRender = true;
  requestAnimationFrame(() => {
    view.pendingRender = false;
    const stick = nearBottom();
    if (stick) toBottom(); else syncLatest();
  });
}

/* What the model writes is shown at a pace a person can read, not in the bursts it arrives in: a steady flow of a
   few characters a frame, a little behind the stream. The further behind, the faster it goes (it catches up in about
   PACE.catchup seconds), within a floor and a ceiling, so a long burst neither crawls nor lands all at once. A block
   that has ended keeps flowing to its end before it is finished off. Read back, or with reduced motion, it is simply
   there. */
const PACE = { min: 45, max: 900, catchup: 1.2 };     // characters a second; seconds
let pacer = 0, pacedAt = 0;

function paced(node, draw, end) {
  const p = { node, draw, end, raw: "", shown: 0, drawn: 0, budget: 0, closed: false };
  view.paced.add(p);
  return p;
}

function feed(p, delta) {
  p.closed = false;
  view.paced.add(p);
  p.raw += delta;
  if (view.replaying || calm()) p.shown = p.raw.length;
  if (!view.replaying) pace();
}

// *now*: shown in full at once, as when a reply is stopped
function closePaced(p, now = false) {
  // * Re-rendering unchanged Markdown detaches the reader's text anchor between block and turn completion.
  if (p.closed && !view.paced.has(p) && p.drawn === p.raw.length && p.shown === p.raw.length
      && p.node.dataset.raw === p.raw) return;
  p.closed = true;
  if (now || view.replaying || calm()) {
    view.paced.delete(p);
    p.shown = p.drawn = p.raw.length;
    p.end();
  } else pace();
}

function pace() {
  if (!pacer) pacer = requestAnimationFrame(paceFrame);
}

function paceFrame(now) {
  pacer = 0;
  if (view.replaying) { pace(); return; }
  // a frame long in coming (a tab in the background) does not turn into a burst
  const dt = pacedAt ? Math.min(now - pacedAt, 100) : 1000 / 60;
  pacedAt = now;
  const stick = nearBottom();
  const picked = getSelection();
  let more = false;
  for (const p of [...view.paced]) {
    if (!p.node.isConnected) { view.paced.delete(p); continue; }
    const behind = p.raw.length - p.shown;
    if (!picked.isCollapsed && p.node.contains(picked.anchorNode)) { more ||= behind > 0 || p.closed; continue; }
    if (behind > 0 && (view.replaying || calm() || p.node.closest("details:not([open])"))) p.shown = p.raw.length;
    else if (behind > 0) {
      p.budget += Math.min(PACE.max, Math.max(PACE.min, behind / PACE.catchup)) * dt / 1000;
      const step = Math.floor(p.budget);
      p.budget -= step;
      let next = Math.min(p.shown + step, p.raw.length);
      if (next < p.raw.length && /[\uD800-\uDBFF]/.test(p.raw[next - 1])) next += 1;   // not half a character
      p.shown = next;
    }
    if (p.shown >= p.raw.length && p.closed) {
      view.paced.delete(p);
      p.drawn = p.shown;
      p.end();
      continue;
    }
    if (p.shown !== p.drawn) { p.drawn = p.shown; p.draw(p.raw.slice(0, p.shown)); }
    more ||= p.shown < p.raw.length;
  }
  if (stick) toBottom(); else syncLatest();
  if (more) pace(); else pacedAt = 0;
}

function closeBlocks(now = false) {
  if (view.text) {
    view.text.node.dataset.raw = view.text.raw;       // its copy button has it all while the rest flows in
    closePaced(view.text, now);
  }
  view.text = null;
}

// Group related commands for the work thread, without another disclosure row between the turn and its steps.
function group() {
  if (!view.group) {
    const box = el("details", "work live");
    box.open = true;
    box.append(el("summary"));
    view.group = add(box);
  }
  return view.group;
}

function endGroup() {
  const box = view.group;
  view.group = null;
  if (!box) return;
  box.classList.remove("live");
  const plain = !box.classList.contains("cmds") || box.classList.contains("mine");
  box.classList.toggle("plain", plain);
  if (plain) box.open = true;                         // else it stays as the person left it
}

function step(kind, cls) {
  const box = el("details", `step ${cls || ""}`);
  box.dataset.kind = kind;
  return add(box, group());
}

function toolDescription(args, name) {
  const text = typeof args?.description === "string" ? args.description.replace(/\s+/g, " ").trim().slice(0, 120) : "";
  if (text || (name !== "write_file" && name !== "edit_file")) return text;
  return `${name} ${plainText(args?.path)}`.replace(/\s+/g, " ").trim().slice(0, 160);
}

function liveDescription() {
  const tool = [...view.tools.values()].at(-1) || view.tool;
  return toolDescription(tool?.args, tool?.file) || view.workDescription;
}

function liveLabel() {
  return view.state?.stopping ? "Stopping…" : liveDescription() || "Working";
}

// * Subagent is not a shell command. The prompt stays out of the title, and model text is never translated.
const SUBAGENT_MODES = new Set(["read_only", "no_tools", "read_write"]);

function plainText(value) {
  return typeof value === "string" ? value.replace(/[\u0000-\u0008\u000b-\u001f\u007f]/g, "") : "";
}

function subagentFields(args, data) {
  const call = args && typeof args === "object" ? args : {};
  const card = data && data.subagent && typeof data.subagent === "object" ? data.subagent : null;
  const requested = plainText(call.model).trim();
  const fields = {
    description: plainText(call.description).replace(/\s+/g, " ").trim(),
    prompt: typeof call.prompt === "string" ? plainText(call.prompt) : "",
    mode: plainText(call.mode).trim() || "read_only",
    badge_model: requested || "Pending model",
    badge_pending: !requested,
    cwd: plainText(call.cwd).trim(),
    resume_id: plainText(call.resume_id).trim(),
    model: "", route: "", provider: "", status: "", status_line: "",
    ok: false, done: false, summary: "", summary_truncated: false, reason: "", artifact: "", metadata: "",
    underlying_status: "", exit_code: null, duration_s: null, integrity: {},
  };
  if (data && data.status === "stopped" && !card) {
    fields.status = "stopped";
    fields.status_line = "stopped";
  } else if (data && data.done === false && !card) {
    fields.status_line = plainText(data.status) || "no result";
  }
  if (!card) return fields;
  const integrity = card.integrity && typeof card.integrity === "object" ? card.integrity : {};
  fields.mode = plainText(card.mode).trim() || fields.mode;
  fields.badge_model = plainText(card.badge_model).trim() || fields.badge_model;
  fields.badge_pending = card.badge_pending === true;
  fields.model = plainText(card.model).trim();
  fields.route = plainText(card.route).trim();
  fields.provider = plainText(card.provider).trim();
  fields.cwd = plainText(card.cwd).trim() || fields.cwd;
  fields.resume_id = plainText(card.resume_id).trim() || fields.resume_id;
  fields.status = plainText(card.status).trim();
  fields.status_line = plainText(card.status_line).trim() || plainText(data && data.status);
  fields.ok = card.ok === true;
  fields.done = card.done === true;
  fields.summary = plainText(card.summary) || plainText(data && data.output);
  fields.summary_truncated = card.summary_truncated === true;
  fields.reason = plainText(card.reason);
  fields.artifact = plainText(card.artifact).trim();
  fields.metadata = plainText(card.metadata).trim();
  fields.usage = plainText(card.usage_text);
  fields.underlying_status = plainText(card.underlying_status).trim();
  fields.exit_code = Number.isInteger(card.exit_code) ? card.exit_code : null;
  fields.duration_s = typeof card.duration_s === "number" && Number.isFinite(card.duration_s)
    ? card.duration_s : null;
  fields.integrity = integrity;
  return fields;
}

function chromeLabel(text) {
  const node = el("span", "k", text);
  node.setAttribute("data-chrome", "");
  return node;
}

function setChromeText(node, text, chrome) {
  if (chrome) node.setAttribute("data-chrome", "");
  else node.removeAttribute("data-chrome");
  node.textContent = text;
}

function formatSeconds(value) {
  const text = value.toFixed(3).replace(/0+$/, "").replace(/\.$/, "");
  return `${text || "0"}s`;
}

function subagentPaths(integrity, key) {
  const paths = integrity.paths;
  const list = paths && typeof paths === "object" ? paths[key] : null;
  return Array.isArray(list) ? list.filter((item) => typeof item === "string" && item) : [];
}

function paintSubagent(tool, fields, running) {
  setChromeText(tool.cmd, fields.description || "Subagent", !fields.description);
  setChromeText(tool.model, fields.badge_model, fields.badge_pending);
  tool.model.classList.toggle("pending", fields.badge_pending);
  if (!fields.badge_pending && fields.badge_model) tool.model.title = fields.badge_model;
  else tool.model.removeAttribute("title");
  const knownMode = SUBAGENT_MODES.has(fields.mode);
  setChromeText(tool.mode, fields.mode || "read_only", knownMode);
  if (!knownMode && fields.mode) tool.mode.title = fields.mode;
  else tool.mode.removeAttribute("title");
  tool.status.textContent = running ? "running" : (fields.status_line || fields.status || "");
  tool.output.textContent = running ? "" : fields.summary;
  const meta = tool.meta;
  meta.replaceChildren();
  const add = (label, value) => {
    if (!value) return;
    const row = el("div");
    const val = el("span", "v");
    val.textContent = value;
    row.append(chromeLabel(label), val);
    meta.append(row);
  };
  if (fields.route && fields.route !== fields.badge_model) add("Route", fields.route);
  if (fields.model && fields.model !== fields.badge_model) add("Model", fields.model);
  add("Provider", fields.provider);
  add("Directory", fields.cwd);
  add("Resume id", fields.resume_id);
  if (!running && fields.exit_code !== null) add("Exit code", String(fields.exit_code));
  if (!running && fields.duration_s !== null) add("Duration", formatSeconds(fields.duration_s));
  const integrity = fields.integrity || {};
  const counts = integrity.counts && typeof integrity.counts === "object" ? integrity.counts : {};
  const bits = [];
  if (typeof integrity.status === "string" && integrity.status) bits.push(integrity.status);
  if (integrity.strategy) bits.push(integrity.strategy);
  if (integrity.head_changed === true) bits.push("HEAD changed");
  for (const key of ["created", "modified", "deleted", "unreadable"]) {
    if (Number.isInteger(counts[key]) && counts[key] > 0) bits.push(`${counts[key]} ${key}`);
  }
  add("Integrity", bits.join(" · "));
  add("Audit reason", integrity.reason);
  if (typeof integrity.reason_kind === "string" && integrity.reason_kind) {
    add("Audit cause", integrity.reason_kind);
  }
  if (integrity.concurrent_read_write_in_same_cwd === true) {
    meta.append(el("div", "", "The same directory was shared with a read_write call."));
  }
  const labels = { created: "Created paths", modified: "Modified paths", deleted: "Deleted paths",
    unreadable: "Unreadable paths" };
  for (const key of Object.keys(labels)) {
    const paths = subagentPaths(integrity, key);
    if (paths.length) add(labels[key], paths.join("\n"));
  }
  if (integrity.incomplete === true) {
    const row = el("div");
    row.append(chromeLabel("Integrity audit incomplete"));
    meta.append(row);
  }
  if (integrity.truncated === true) {
    const row = el("div");
    row.append(chromeLabel("More paths were not included"));
    meta.append(row);
  }
  add("Artifact", fields.artifact);
  if (!running && fields.summary_truncated === true) add("Summary truncated", fields.artifact);
  add("Usage", fields.usage);
  add("Metadata", fields.metadata);
  add("Underlying status", fields.underlying_status);
  add("Reason", fields.reason);
  const status = fields.status;
  tool.box.classList.toggle("failed", !running && ["error", "violation", "timed_out", "interrupted"].includes(status));
  tool.box.classList.toggle("violation", !running && status === "violation");
  tool.box.classList.toggle("timed", !running && status === "timed_out");
  tool.box.classList.toggle("stopped", !running && (status === "cancelled" || status === "stopped"
    || fields.status_line === "stopped"));
  if (!running && !tool.job && fields.ok === false) tool.box.open = true;
}

function toolStep(cls = "") {
  const box = step("tool", cls ? `running ${cls}` : "running");
  const run = box.parentNode;
  if (!run.classList.contains("cmds")) {
    run.classList.add("cmds");
    run.open = true;
  }
  return box;
}

function addSubagent(args, box = toolStep("subagent")) {
  const fields = subagentFields(args, null);
  const summary = el("summary");
  const cmd = el("span", "cmd description");
  const model = el("span", "badge model");
  const mode = el("span", "badge mode");
  const status = el("span", "status", "running");
  summary.append(cmd, model, mode, status);
  box.append(summary);
  box.dataset.description = "subagent";
  const meta = el("div", "subagent-meta");
  const output = el("pre", "tool-output");
  output.tabIndex = 0;
  output.setAttribute("aria-label", "Subagent result");
  box.append(meta, output);
  let prompt = null;
  if (fields.prompt) {
    prompt = el("details", "prompt");
    const head = el("summary");
    head.append(chromeLabel("Prompt"));
    const pre = el("pre", "tool-output");
    pre.textContent = fields.prompt;
    pre.tabIndex = 0;
    pre.setAttribute("aria-label", "Subagent prompt");
    prompt.append(head, pre);
    box.append(prompt);
  }
  box.open = false;
  const tool = { box, output, meta, cmd, model, mode, status, args: args && typeof args === "object" ? args : {},
    command: "", subagent: true, started: Date.now(), live: "" };
  paintSubagent(tool, fields, true);
  return tool;
}

function finishSubagent(tool, data) {
  if (tool.job) return;
  tool.box.classList.remove("running");
  const fields = subagentFields(tool.args, data);
  paintSubagent(tool, fields, false);
}

// * A tool call owns the prompt. Its first child takes over the provisional card, even for a one-item batch.
const parentKey = (turn, call) => JSON.stringify([turn, call]);

function addDelegation(ev) {
  const key = parentKey(ev.parent_turn, ev.call_id);
  const tool = addSubagent(ev.args);
  if (ev.call_id && Number.isInteger(ev.parent_turn)) {
    tool.children = [];
    view.jobParents.set(key, tool);
    for (const job of ev.jobs || []) updateJob(job);
    if (!view.replaying) {
      for (const job of view.state?.background_jobs || []) {
        if (job.parent_turn === ev.parent_turn && job.parent_call_id === ev.call_id) updateJob(job);
      }
    }
  }
  return tool;
}

function jobCard(parent, job) {
  let card = parent;
  if (parent.children.length) {
    const box = el("details", "step running subagent");
    box.dataset.kind = "tool";
    const before = parent.children.find((other) => other.job.index > job.index);
    if (before) before.box.before(box);
    else parent.children.at(-1).box.after(box);
    card = addSubagent({ ...parent.args, prompt: "" }, box);
  }
  card.job = job;
  parent.children.push(card);
  parent.children.sort((a, b) => a.job.index - b.job.index);
  view.jobCards.set(job.job_id, card);
  card.box.dataset.jobId = job.job_id;
  if (job.batch_id) card.model.before(el("span", "job-index", `#${job.index + 1}`));
  card.status.setAttribute("aria-live", "polite");
  return card;
}

function addBackgroundControls(card, job) {
  const badge = el("span", "badge background");
  setChromeText(badge, "background", true);
  card.status.before(badge);
  if (job.state !== "terminal") {
    const button = el("button", "cancel-job");
    button.type = "button";
    button.append(icon("stop"), chromeLabel("Stop subagent"));
    const session = (view.replaying ? view.loadingSession : null) || view.session, load = sessionLoad;
    button.addEventListener("click", async () => {
      const current = () => load === sessionLoad && view.session === session && button.isConnected;
      if (!current() || button.disabled) return;
      button.disabled = true;
      try {
        await api(`/api/sessions/${session}/cancel-subagent`, { job_id: job.job_id });
      } catch (error) {
        if (!current()) return;
        button.disabled = false;
        notice(error.message);
      }
    });
    card.meta.before(button);
    card.cancel = button;
  }
}

const jobLabels = new Map([
  ["interrupted", "interrupted"],
  ["queued", "queued"], ["running", "running"], ["no_progress", "no recent progress"],
  ["finished", "process finished · checking"], ["ok", "ok"], ["error", "error"], ["violation", "violation"],
  ["timed_out", "timed out"], ["cancelled", "cancelled"], ["detached", "detached"], ["stopped", "stopped"],
]);

function updateJob(job) {
  const parent = view.jobParents.get(parentKey(job.parent_turn, job.parent_call_id));
  if (!parent || !job.job_id) return;
  const previous = view.jobCards.get(job.job_id);
  if (previous && (!parent.children.includes(previous) || previous.job.state === "terminal"
      || previous.job.revision >= job.revision)) return;
  const stick = !view.replaying && nearBottom();
  const card = previous || jobCard(parent, job);
  if (job.background && !previous?.job.background) addBackgroundControls(card, job);
  card.job = job;
  const done = job.state === "terminal";
  const state = done ? job.status : job.state;
  const fields = subagentFields(card.args, job);
  fields.badge_model = plainText(job.route) || fields.badge_model;
  fields.badge_pending = false;
  fields.cwd = plainText(job.cwd) || fields.cwd;
  fields.mode = plainText(job.mode) || fields.mode;
  fields.status = state;
  card.box.dataset.state = state;
  card.box.classList.toggle("running", !done);
  card.box.classList.toggle("detached", state === "detached");
  paintSubagent(card, fields, !done);
  setChromeText(card.status, jobLabels.get(state) || plainText(state), jobLabels.has(state));
  if (card.menuStatus?.isConnected) card.menuStatus.textContent = jobLabels.get(state) || "";
  const detail = (key, value) => {
    if (!value) return;
    const row = el("div");
    row.append(chromeLabel(key), el("span", "v", value));
    card.meta.append(row);
  };
  detail("Job", job.job_id);
  detail("Process", plainText(job.process_status));
  detail("Journal error", plainText(job.journal_error));
  detail("Delivery error", plainText(job.delivery_error));
  if (done) {
    if (card.cancel && document.activeElement === card.cancel) card.box.firstChild.focus({ preventScroll: true });
    card.cancel?.remove();
    const turn = card.box.closest(".turn");
    if (turn) updateTurnCounts(turn);
  }
  if (job.background) {
    if (done) view.background.delete(job.job_id);
    else view.background.set(job.job_id, card);
    if (!view.replaying) drawBackground();
  }
  if (stick) toBottom();
}

function revealJob(card) {
  if (!card.box.isConnected) return;
  for (let node = card.box; node && node !== log; node = node.parentElement) {
    if (node.tagName === "DETAILS") node.open = true;
  }
  card.box.firstChild.focus({ preventScroll: true });
  card.box.firstChild.scrollIntoView({ block: "center" });
}

function drawBackground() {
  let button = $("background-jobs");
  if (!view.background.size) {
    if (button && view.menuFrom === button) closeMenus();
    if (button && document.activeElement === button) input.focus({ preventScroll: true });
    button?.remove();
    return;
  }
  if (!button) {
    button = el("button", "chip");
    button.id = "background-jobs";
    button.type = "button";
    button.title = "Background subagents";
    button.setAttribute("aria-haspopup", "menu");
    button.append(icon("branch"), el("span", "sr", button.title), el("span"));
    button.addEventListener("click", () => {
      const rows = [...view.background.values()].map((card) => {
        const label = el("span", "job-label");
        const name = el("span", "raw", `${card.job.job_id.slice(-8)} · ${card.job.route}`);
        label.append(name, el("span", "raw", card.cmd.textContent), el("span", "", jobLabels.get(card.job.state)));
        card.menuStatus = label.lastChild;
        return [label, () => revealJob(card)];
      });
      popMenu(button, rows, "job-menu");
    });
    $("attach").after(button);
  }
  button.lastChild.textContent = String(view.background.size);
}

function addJobsTool(ev) {
  const box = toolStep("subagent-jobs");
  box.dataset.description = ev.name;
  const summary = el("summary");
  const title = el("span", "cmd description");
  const label = ev.name === "bash_jobs" ? "Command jobs" : "Subagent jobs";
  title.append(chromeLabel(label), " · ", plainText(ev.action || ev.args?.action));
  const status = el("span", "status");
  setChromeText(status, "running", true);
  summary.append(title, status);
  const output = el("pre", "tool-output");
  output.tabIndex = 0;
  box.append(summary, output);
  return { box, output, status, jobsTool: true, args: ev.args, command: "", live: "", started: Date.now() };
}

function addFileTool(name, args) {
  const box = toolStep("file-tool");
  const path = plainText(args?.path);
  const description = toolDescription(args) || name;
  box.dataset.description = description;
  box.dataset.tool = name;
  const summary = el("summary");
  const cmd = el("span", "cmd description", description);
  const shown = ` ${description.replace(/[`"']/g, " ")} `.includes(` ${path} `);
  if (path && !shown) cmd.append(el("code", "file-path", path));
  const counts = el("span", "file-counts");
  const status = el("span", "status");
  setChromeText(status, "running", true);
  summary.append(cmd, counts, status);
  const output = el("pre", "tool-output");
  output.tabIndex = 0;
  output.setAttribute("aria-label", name);
  box.append(summary, output);
  return { box, output, status, counts, file: name, args, command: "", live: "", started: Date.now() };
}

function showFileDiff(output, diff) {
  // * Native unified diffs lack Git headers. Keep their text literal, including any HTML in changed lines.
  const rows = diff.split("\n");
  const fragment = document.createDocumentFragment();
  for (const [i, line] of rows.entries()) {
    const cls = i < 2 || line.startsWith("@@") ? "file-hunk"
      : line.startsWith("+") ? "d-add" : line.startsWith("-") ? "d-del" : "";
    fragment.append(el("span", cls, line + (i < rows.length - 1 ? "\n" : "")));
  }
  output.replaceChildren(fragment);
}

function finishFileTool(tool, data) {
  const { box, output, counts, status } = tool;
  const stopped = ["cancelled", "stopped"].includes(data.status);
  box.classList.remove("running");
  box.classList.toggle("stopped", stopped);
  box.classList.toggle("failed", !stopped && data.ok === false);
  setChromeText(status, data.status || "incomplete", true);
  if (data.ok && tool.file === "edit_file") {
    counts.append(el("span", "plus", `+${data.added ?? "?"}`), "/", el("span", "minus", `-${data.removed ?? "?"}`));
  } else if (data.ok) {
    if (data.created) counts.append(chromeLabel("created"), " · ");
    const amount = `${data.bytes ?? "?"} bytes · ${data.lines ?? "?"} lines`;
    counts.append(chromeLabel(data.mode), " · ", chromeLabel(amount));
  }
  if (tool.file === "edit_file" && data.diff) {
    output.classList.add("file-diff");
    // * A long session can contain thousands of diff lines that are never expanded.
    output.textContent = data.diff;
    if (box.open) showFileDiff(output, data.diff);
    else box.addEventListener("toggle", () => showFileDiff(output, output.textContent), { once: true });
  } else {
    output.textContent = data.error || data.summary || data.status || "incomplete";
  }
  if (data.error && !stopped) box.open = true;
}

function addTool(ev) {
  const { name, args } = ev;
  if (name === "subagent") return addDelegation(ev);
  if (name === "subagent_jobs" || name === "bash_jobs") return addJobsTool(ev);
  if (name === "write_file" || name === "edit_file") return addFileTool(name, args);
  const box = toolStep();
  const summary = el("summary");
  const command = ["bash", "powershell", "cmd"].includes(name);
  const description = command ? toolDescription(args) : "";
  const cmd = el("span", description ? "cmd description" : "cmd");
  if (description) cmd.textContent = description;
  else if (command) cmd.append(icon("prompt"), String(args.command ?? ""));
  else cmd.textContent = `${name} ${JSON.stringify(args)}`;
  const status = el("span", "status", "running");
  summary.append(cmd, status);
  box.append(summary);
  if (description) {
    box.dataset.description = description;
    summary.title = description;
    // Keep the executed source separate from its human-facing title, never replace or abbreviate it.
    const source = el("pre", "raw-command", String(args.command ?? ""));
    source.tabIndex = 0;
    source.setAttribute("aria-label", "Bash command");
    box.append(source);
  }
  const output = el("pre", "tool-output");
  output.tabIndex = 0;
  output.setAttribute("aria-label", "Command output");
  box.append(output);
  box.open = !description;
  return { box, output, status, args, command: String(args.command ?? name), started: Date.now(), live: "" };
}

function endTool(tool, data) {
  if (tool.file) return finishFileTool(tool, data);
  if (tool.subagent) {
    finishSubagent(tool, data || {});
    return;
  }
  tool.box.classList.remove("running");
  if (tool.jobsTool) {
    const state = plainText(data.status) || "incomplete";
    setChromeText(tool.status, jobLabels.get(state) || state, jobLabels.has(state));
    tool.box.classList.toggle("stopped", ["stopped", "cancelled"].includes(state));
    tool.box.classList.toggle("failed", state === "error");
    tool.output.textContent = plainText(data.output);
    return;
  }
  const stopped = data.status === "stopped";
  tool.box.classList.toggle("stopped", stopped);
  tool.box.classList.toggle("failed", data.ok === false && !stopped);
  tool.status.textContent = data.status || "";
  tool.output.textContent = data.output || (stopped ? tool.live : data.done === false ? "" : "(no output)");
  tool.box.open = data.ok === false;
}

// A turn that is over keeps its answer in sight. Its commands and context edits fold into one line above the
// answer, which opens on a click. A message the person sent while
// the model worked stays in sight too, so the turn folds in a stretch on each side of it.
const WORK = ".work.cmds:not(.mine), .ctx.own, .ctx.live, .note.viewed, .note.logline";

// *live*: the turn is still going. Its work (commands, context edits) folds into the Working line as it
// comes; what the model says on the way stays in sight above that line, and what it writes after its last command
// below it (it may be the answer). Once the turn is over, everything before the answer folds, in the order it came.
// Notes and questions for the person stay out of the fold.
const seqOf = (n) => Number(n.dataset.seq || Number.MAX_SAFE_INTEGER);

function workBody() {
  const body = el("div", "body");
  body.tabIndex = 0;
  body.setAttribute("role", "region");
  body.setAttribute("aria-label", "Work details");
  return body;
}

function foldRun(nodes, took, live = false) {
  let box = nodes.find((n) => n.matches(".turn.live")) || null;
  const all = [...(box ? box.lastChild.children : []), ...nodes.filter((n) => n !== box)]
    .sort((a, b) => seqOf(a) - seqOf(b));
  const lastOf = (selector) => all.reduce((at, node, i) => (node.matches(selector) ? i : at), -1);
  const work = lastOf(WORK);
  const answer = lastOf(".say:not(.think)");
  const inside = live ? all.filter((n) => n.matches(WORK))
    : work < 0 ? [] : all.slice(0, answer > work ? answer : work + 1)
      .filter((n) => !n.matches(".note:not(.viewed):not(.logline)"));
  if (!live && !inside.length) { box?.remove(); return; }   // a reply and nothing else
  if (!box) {
    box = el("details", "turn");
    box.append(el("summary"), workBody());
  }
  // While the model works, its line stays at the foot of the turn, and what the model says goes in above it as it
  // comes (add). The line used to move below each thing said once a command followed it: a sentence came in under
  // "Working" and a moment later jumped above it. Once the turn is over the line heads it, over its answer.
  const first = nodes.find((n) => n !== box);
  if (live) { if (!box.isConnected || box.nextElementSibling) log.append(box); }
  else if (first && first !== box) first.before(box);
  if (inside.some((node, i) => box.lastChild.children[i] !== node)) box.lastChild.append(...inside);
  // The turn is the only group disclosure; its steps remain individually inspectable.
  for (const run of box.lastChild.children) if (run.matches(".work.cmds")) run.open = true;
  box.classList.toggle("live", live);
  const head = box.firstChild;
  const label = el("span", live ? "shimmer" : "", live ? liveLabel()
    : took >= 1 ? `Worked for ${duration(took)}` : "Worked");
  if (live) {
    label.dataset.label = liveLabel();
    label.classList.toggle("model-status", Boolean(liveDescription() && !view.state?.stopping));
  }
  head.replaceChildren(label);
  updateTurnCounts(box);
  if (live) head.append(el("span", "took", view.turnStart ? duration((Date.now() - view.turnStart) / 1000) : ""));
  if (live) drawRetry();
}

function updateTurnCounts(box) {
  const head = box.firstChild;
  const live = box.classList.contains("live");
  head.querySelectorAll(".n").forEach((node) => node.remove());
  const failed = box.querySelectorAll('[data-kind="tool"].failed').length;
  const stopped = box.querySelectorAll('[data-kind="tool"].stopped').length;
  // Failed checks are steps along the way: keep the aggregate quiet until the turn is over.
  if (failed && !live) head.append(el("span", "n", `${failed} failed`));
  if (stopped) head.append(el("span", "n", `${stopped} stopped`));
}

// * A continuation has its own progress line without adding a user message or reopening earlier work.
const TURN_BOUNDARY = ".you, .receipt[data-retry-id]";

// While the model works: the stretch since the person's latest message folds as it grows.
function foldLive() {
  if (view.replaying) return;
  const nodes = [];
  for (let n = log.lastElementChild; n && !n.matches(TURN_BOUNDARY); n = n.previousElementSibling) {
    if (n.matches(".turn:not(.live)")) return;
    if (n !== view.working) nodes.unshift(n);
  }
  const stick = nearBottom();
  foldRun(nodes, 0, true);
  if (stick) toBottom();
}

// The line a turn's work folds into, there from the moment the model starts: it says the model is working and for
// how long, so nothing else needs to.
function ensureLive() {
  if (view.replaying) return;
  for (let n = log.lastElementChild; n && !n.matches(TURN_BOUNDARY); n = n.previousElementSibling) {
    if (n.matches(".turn")) return;                   // there already, or the turn is over
  }
  const box = el("details", "turn live");
  box.append(el("summary"), workBody());
  log.appendChild(box);
  foldRun([box], 0, true);
}

// Keep diagnostics outside the folded work so an outage never looks like silent thinking.
function drawRetry() {
  clearTimeout(view.retryTimer);
  const heads = log.querySelectorAll(".turn.live > summary");
  const head = heads[heads.length - 1];
  head?.querySelector(".retry")?.remove();
  let box = log.querySelector(".retry-status");
  if (!view.retry) { box?.remove(); return; }
  const r = view.retry;
  const left = Math.max(0, Math.ceil((r.until - Date.now()) / 1000));
  const label = r.waiting_for_network ? "Waiting for network" : r.layer === "request" ? "Retrying request"
    : r.layer === "overload" ? "Service overloaded"
    : r.layer === "empty" ? "Retrying empty reply" : "Reconnecting";
  const count = r.max_retries == null ? "" : ` ${r.attempt}/${r.max_retries}`;
  if (head) head.append(el("span", "retry", label + count));
  if (!box) {
    box = el("div", "retry-status");
    const title = el("div", "retry-title");
    const label = el("span", "retry-label");
    label.setAttribute("role", "status");
    title.append(label, el("span", "retry-count"), el("span", "retry-countdown"));
    const stopButton = el("button", "link", "Stop");
    stopButton.type = "button";
    stopButton.addEventListener("click", () => stop());
    title.append(stopButton);
    box.append(title, el("div", "diagnostic"));
    add(box);
  }
  const name = box.querySelector(".retry-label");
  if (name.textContent !== label) name.textContent = label;
  box.querySelector(".retry-count").textContent = count;
  box.querySelector(".retry-countdown").textContent = left ? `Retrying in ${left}s` : "Retrying now";
  const reason = r.status ? `HTTP ${r.status}` : r.reason || "";
  box.querySelector(".diagnostic").textContent = reason + (r.detail && r.detail !== reason ? `: ${r.detail}` : "");
  if (left) view.retryTimer = setTimeout(() => { if (view.retry === r) drawRetry(); }, 1000);
}

function rollbackCall() {
  // Nodes may already be closed and moved into a folded turn; retain their identities until the call succeeds.
  for (const node of view.callNodes || []) { clearTimeout(node._renderTimer); node.remove(); }
  view.callNodes = new Set();
  if (view.text) view.text.node.remove();
  view.text = null;
}

function retryState(ev) {
  view.retry = { ...ev, attempt: ev.attempt || 1,
    until: ev.retry_at ? ev.retry_at * 1000 : Date.now() + (ev.wait_s || 0) * 1000 };
  ensureLive();
  drawRetry();
}

function transportNotice(ev) {
  if (!log.querySelector(".transport-warning")) {
    const note = el("div", "note transport-warning");
    note.append(el("span", "", ev.message), el("div", "diagnostic", ev.detail || ""));
    add(note);
  }
}



// * Controls and metadata can change independently of the answer's text.
function sayTextNodes(owner) {
  const nodes = [];
  const walker = document.createTreeWalker(owner, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (!node.parentElement.closest(".copy-all, .foot, .note.changed, .code-bar, .file-more")) nodes.push(node);
  }
  return nodes;
}

// * A live Range follows DOM edits, so keep the character identity and fallback positions before any nodes move.
function captureFoldAnchor() {
  if (view.replaying) return null;
  const stick = nearBottom();
  if (stick) return { stick: true };
  const unseen = view.unseenContent;
  const bounds = log.getBoundingClientRect();
  const position = readingPosition();
  const siblings = [...log.children].map((node) => ({
    node, top: node.getBoundingClientRect().top, isTurn: node.matches(".turn"),
  }));
  const range = position?.range;
  const rangeRect = range?.getBoundingClientRect();
  let textNode, textOffset, el, targetEl, savedTop;
  if (rangeRect?.height > 0 && log.contains(range.startContainer)) {
    textNode = range.startContainer;
    textOffset = range.startOffset;
    savedTop = rangeRect.top;
    el = textNode.parentElement;
  } else {
    el = position?.element;
    if (!el || !log.contains(el) || !el.getBoundingClientRect().height) {
      el = siblings.find(({ node }) => {
        const rect = node.getBoundingClientRect();
        return rect.bottom > bounds.top + 4 && rect.height > 0;
      })?.node;
    }
    if (!el) return { stick: false, unseen, siblings };
    targetEl = el.matches("details.turn") ? el.querySelector(":scope > summary") || el : el;
    savedTop = targetEl.getBoundingClientRect().top;
  }
  const ownerIndex = siblings.findIndex(({ node }) => node === el || node.contains(el));
  const owner = siblings[ownerIndex]?.node || (textNode ? null : el);
  const ownerTop = owner?.getBoundingClientRect().top ?? null;
  let ownerCharOffset, ownerCharContext, ownerCharLead;
  if (textNode?.length > 0 && owner?.matches(".say") && owner.contains(textNode)) {
    const nodes = sayTextNodes(owner);
    const index = nodes.indexOf(textNode);
    if (index >= 0) {
      const at = Math.min(textOffset, textNode.length - 1);
      ownerCharOffset = nodes.slice(0, index).reduce((offset, node) => offset + node.length, at);
      ownerCharLead = Math.min(4, ownerCharOffset);
      const prose = nodes.map((node) => node.data).join("");
      ownerCharContext = prose.slice(ownerCharOffset - ownerCharLead, ownerCharOffset + 4);
    }
  }
  const boxBefore = el?.closest("details.turn") || null;
  return { stick: false, unseen, textNode, textOffset, el, targetEl, owner, ownerTop, ownerIndex,
    ownerCharOffset, ownerCharContext, ownerCharLead, boxBefore, savedTop, siblings };
}

function restoreFoldAnchor(saved) {
  if (!saved || view.replaying) return;
  if (saved.stick) { toBottom(); return; }

  function isVisible(node) {
    if (!node?.isConnected || !log.contains(node)) return false;
    // * An inner summary can itself be hidden by an outer disclosure.
    let child = node.nodeType === Node.ELEMENT_NODE ? node : node.parentElement;
    for (; child && child !== log; child = child.parentElement) {
      if (child.parentElement.matches("details:not([open])") && !child.matches("summary")) return false;
    }
    return true;
  }
  // * An open turn can still clip a line inside its independently scrolling body.
  function isClipped(node, rect) {
    let child = node.nodeType === Node.ELEMENT_NODE ? node : node.parentElement;
    for (; child && child !== log; child = child.parentElement) {
      if (!child.matches(".body") || !child.parentElement?.matches("details.turn")) continue;
      const bodyRect = child.getBoundingClientRect();
      if (rect.bottom <= bodyRect.top + 1 || rect.top >= bodyRect.bottom - 1) return true;
    }
    return false;
  }
  function applyDelta(rectTop, desiredTop) {
    log.scrollTop += rectTop - desiredTop;
  }
  function clampHeaderTop(desired, height) {
    const bounds = log.getBoundingClientRect();
    const maxTop = Math.max(bounds.top + 8, bounds.bottom - (height || 20) - 16);
    return Math.min(Math.max(desired, bounds.top + 8), maxTop);
  }
  function align(target, top) {
    const rect = target.getBoundingClientRect();
    if (!rect.height) return false;
    applyDelta(rect.top, top);
    return true;
  }
  const header = (node) => node.matches("details.turn") ? node.querySelector(":scope > summary") || node : node;
  function restorePosition() {
    const { textNode, textOffset, targetEl, owner, el, boxBefore, savedTop, siblings } = saved;
    let anchor = isVisible(targetEl) ? targetEl : null;
    if (isVisible(textNode) && textNode.nodeType === Node.TEXT_NODE && textNode.length) {
      const range = document.createRange();
      const at = Math.min(textOffset, textNode.length - 1);
      range.setStart(textNode, at);
      range.setEnd(textNode, at + 1);
      anchor = range;
    }
    const rect = anchor?.getBoundingClientRect();
    if (rect?.height) {
      if (!isClipped(textNode || targetEl, rect)) {
        applyDelta(rect.top, savedTop);
        return;
      }
    } else if (owner?.parentNode === log && isVisible(owner)) {
      // * Markdown rendering can replace the text nodes and reflow earlier lines in the same answer.
      if (saved.ownerCharOffset != null && owner.matches(".say")) {
        const nodes = sayTextNodes(owner);
        const prose = nodes.map((node) => node.data).join("");
        const start = saved.ownerCharOffset - saved.ownerCharLead;
        const matches = start >= 0
          && prose.slice(start, start + saved.ownerCharContext.length) === saved.ownerCharContext;
        if (matches) {
          let local = saved.ownerCharOffset;
          for (const node of nodes) {
            if (local >= 0 && local < node.length) {
              const range = document.createRange();
              range.setStart(node, local);
              range.setEnd(node, local + 1);
              const mappedRect = range.getBoundingClientRect();
              if (mappedRect.height > 0 && !isClipped(node, mappedRect)) {
                applyDelta(mappedRect.top, savedTop);
                return;
              }
              break;
            }
            local -= node.length;
          }
        }
      }
      if (align(header(owner), saved.ownerTop)) return;
    }

    // * Each queued segment folds into its own disclosure.
    const box = (el?.isConnected && log.contains(el) && el.closest("details.turn"))
      || (owner?.isConnected && log.contains(owner) && owner.closest("details.turn"))
      || (boxBefore?.isConnected && log.contains(boxBefore) && boxBefore);
    if (box) {
      const rect = header(box).getBoundingClientRect();
      if (rect.height) {
        applyDelta(rect.top, clampHeaderTop(savedTop ?? rect.top, rect.height));
        return;
      }
    }

    // * Rollback and reply-only turns can remove the anchor entirely. Keep a surviving neighbor at its own height.
    const index = saved.ownerIndex >= 0 ? saved.ownerIndex : siblings.length;
    for (let d = index === siblings.length ? 1 : 0; d <= siblings.length; d++) {
      for (const i of d ? [index + d, index - d] : [index]) {
        const entry = siblings[i];
        if (entry?.node.parentNode !== log) continue;
        if (align(entry.isTurn ? header(entry.node) : entry.node, entry.top)) return;
      }
    }
  }
  restorePosition();
  view.stuck = false;
  view.unseenContent = saved.unseen;
  lastScrollTop = log.scrollTop;
  syncLatest();
}

// *end*: when the turn's last event happened.
function foldTurn(end = view.clock, saved = null) {
  const anchor = view.replaying ? null : (saved || captureFoldAnchor());
  const finished = end;
  let nodes = [];
  let last = null;                                    // the nodes after the turn's last message from the person
  let start = null;                                   // the message that started the turn
  for (let n = log.lastElementChild; n && !n.matches(".turn:not(.live)"); n = n.previousElementSibling) {
    if (n === view.working) continue;
    if (!n.matches(TURN_BOUNDARY)) { nodes.unshift(n); continue; }
    last = last || nodes;
    foldRun(nodes, (end - Number(n.dataset.at)) / 1000);
    if (!n.matches(".queued")) { start = n; break; }
    end = Number(n.dataset.at);
    nodes = [];
  }
  // the turn's answer is what it said last, if nothing came after it (not folded away with the work)
  const answer = start && last && [...last].reverse().find((x) => x.parentNode === log && x.matches(".say:not(.think)"));
  if (answer && !answer.querySelector(".foot")) {
    answerFoot(answer, Number(start.dataset.n), finished);
    // what the turn changed is part of its answer: above the answer's copy and time, not under them
    const changed = answer.nextElementSibling;
    if (changed?.matches(".note") && changed.querySelector(":scope > .chip.files")) {
      changed.classList.add("changed");
      answer.querySelector(":scope > .foot").before(changed);
    }
  }
  if (!view.replaying) restoreFoldAnchor(anchor);
}

function setWorking(on) {
  if (on) view.turnStart = view.turnStart || Date.now();
  else view.turnStart = 0;
  tick();
}

function tick() {
  const titles = log.querySelectorAll(".turn.live > summary > .shimmer");
  const title = titles[titles.length - 1];
  if (title && title.dataset.label !== liveLabel()) {
    title.dataset.label = liveLabel();
    title.classList.toggle("model-status", Boolean(liveDescription() && !view.state?.stopping));
    title.textContent = liveLabel();
  }
  const boxes = log.querySelectorAll(".turn.live > summary > .took");
  const took = boxes[boxes.length - 1];
  if (took && view.turnStart) took.textContent = duration((Date.now() - view.turnStart) / 1000);
  for (const tool of view.tools.values()) {
    if (tool.job) continue;
    tool.status.textContent = `running · ${duration((Date.now() - tool.started) / 1000)}`;
  }
  if (view.tool) view.tool.status.textContent = `running · ${duration((Date.now() - view.tool.started) / 1000)}`;
  tickKeepAlive();
}
setInterval(tick, 1000);
const working = (label) => { view.label = label; tick(); };

const ENDINGS = {
  interrupted: "Stopped",
  stopped_refusal: "The provider's safety classifier stopped this response; nothing from it was kept.",
  context_full: "The conversation no longer fits the model's context window.",
  stopped_usage_limit: "Usage limit reached.",
  stopped_max_turns: "Stopped at the limit of model calls for one turn.",
  stopped_max_cost: "Stopped at this session's cost limit.",
};

function filesChip(ev) {
  const added = ev.files.reduce((n, f) => n + (f.added || 0), 0);
  const deleted = ev.files.reduce((n, f) => n + (f.deleted || 0), 0);
  const chip = el("button", "chip files");
  chip.type = "button";
  chip.append(icon("pencil"), el("span", "", plural(ev.files.length, "file") + " changed"),
              el("span", "plus", `+${added}`), el("span", "minus", `−${deleted}`));
  chip.addEventListener("click", () => showChanges(ev.commit, ev.to));
  return chip;
}

// Recognize the standalone references already stored in conversations, so old messages and other windows
// render identically without changing the model transcript. Prose, commands and code blocks stay verbatim.
function messageFile(token) {
  let path = token;
  if (token.startsWith('"')) {
    try { path = JSON.parse(token); } catch { return null; }
  } else if (/[\s"'`|<>;$]/.test(token)) return null;
  if (typeof path !== "string" || /[\x00-\x1f\x7f]/.test(path)
    || !/^(?:\/(?!\/)|[a-z]:[\\/]|\\\\[^\\]+\\[^\\]+\\)/i.test(path)) return null;
  const name = path.startsWith("/") ? path.split("/").pop() : path.split(/[\\/]/).pop();
  if (!name || !/\.[a-z0-9]{1,12}$/i.test(name)) return null;
  return { name, path };
}
function splitMessageFiles(text) {
  const chunks = String(text || "").split(/(\r?\n[ \t]*\r?\n)/), files = [];
  let fence = null;
  for (let i = 0; i < chunks.length; i += 2) {
    const block = chunks[i], inCode = Boolean(fence);
    for (const line of block.split(/\r?\n/)) {
      const m = line.match(/^ {0,3}(`{3,}|~{3,})(.*)$/);
      if (!m) continue;
      if (!fence) fence = m[1];
      else if (m[1][0] === fence[0] && m[1].length >= fence.length && !m[2].trim()) fence = null;
    }
    if (inCode || fence || /^(?: {4}|\t)/m.test(block)) continue;
    const source = block.trim(), tokens = [];
    // Sticky matching requires whitespace between complete tokens, without touching spaces inside JSON quotes.
    const token = /(?:"(?:[^"\\]|\\.)*"|[^\s"]+)(?:\s+|$)/gy;
    let match, end = 0;
    while ((match = token.exec(source))) { tokens.push(match[0].trim()); end = token.lastIndex; }
    if (!tokens.length || end !== source.length) continue;
    const refs = tokens.map(messageFile);
    if (refs.some((f) => !f)) continue;
    files.push(...refs);
    chunks[i] = "";
    if (i) chunks[i - 1] = "";
    else if (i + 1 < chunks.length) chunks[i + 1] = "";
  }
  return { text: files.length ? chunks.join("").trim() : String(text || ""), files };
}
function sentFileList(files, remove) {
  const list = el("div", "sent-files");
  list.setAttribute("role", "group");
  list.setAttribute("aria-label", "Attached files");
  for (const [i, file] of files.entries()) {
    const pill = el(remove ? "span" : "button", "sent-file");
    if (!remove) { pill.type = "button"; pill.dataset.file = file.path; }
    pill.title = file.path;
    const type = el("span", "sent-file-type");
    type.innerHTML = fileIcon(file.name);
    pill.append(type, el("span", "sent-file-name file-name", file.name));
    if (remove) {
      const button = el("button", "icon sent-file-remove");
      button.type = "button";
      button.title = "Remove";
      button.setAttribute("aria-label", `Remove ${file.name}`);
      button.append(icon("close"));
      button.addEventListener("click", () => remove(i));
      pill.append(button);
    }
    list.append(pill);
  }
  return list;
}
function userNode(ev) {
  const session = view.replaying && view.loadingSession || view.session;
  const node = el("div", "you" + (ev.queued ? " queued" : ""));
  if (ev.queued) node.append(el("span", "tag", "Sent while the model worked"));
  const message = splitMessageFiles(ev.text);
  if (message.files.length) {
    node.classList.add("has-files");
    node.append(sentFileList(message.files));
  }
  if (message.text) node.append(el("span", "text", message.text));
  if (ev.pics && ev.pics.length) {
    const pics = el("div", "pics");
    for (const url of ev.pics) { const img = el("img"); img.src = url; img.alt = "attached image"; pics.append(img); }
    pics.addEventListener("click", viewPicture);
    node.append(pics);
  } else if (ev.pictures && ev.pictures.length && session) {
    const pics = el("div", "pics");
    for (const name of ev.pictures) {
      const img = el("img");
      img.src = authURL(`/api/sessions/${session}/images/${name}`);
      img.alt = "attached image";
      img.loading = "lazy";
      pics.append(img);
    }
    pics.addEventListener("click", viewPicture);
    node.append(pics);
  } else if (ev.images) {
    node.append(el("span", "tag", cap(plural(ev.images, "image")) + " attached"));
  }
  // under the message, when the pointer is over it: copy it, or rewind to before it
  const actions = el("div", "acts");
  const action = (name, title, act, cls = "") => {
    const b = el("button", "act " + cls);
    b.type = "button";
    b.title = title;
    b.setAttribute("aria-label", title);
    b.append(icon(name));
    b.addEventListener("click", act);
    actions.append(b);
  };
  action("copy", "Copy", (e) => copy(ev.text, "message copied", e.currentTarget));
  if (ev.n !== undefined) {
    node.dataset.n = ev.n;
    action("rewind", "Go back to before this message", () => rewind(ev.n, ev.text), "back");
  }
  node.append(actions);
  return node;
}

// Keep the session with the click: opening a menu or waiting for the OS must not follow a later session switch.
async function fileAction(sid, path, action) {
  try {
    await api(`/api/sessions/${sid}/file-action`, { path, action,
      ...(action === "editor" ? { editor: recall("freehand.editor", "code") } : {}) });
  }
  catch (err) { toast(err.message); }
}

async function fileMenu(anchor, sid, path, extra = []) {
  try {
    const info = await api(`/api/sessions/${sid}/file-info?path=${encodeURIComponent(path)}`);
    if (view.session !== sid || !anchor.isConnected) return;
    popMenu(anchor, [
      info.name,
      [isImagePath(info.name) || anchor.matches("img.md-img") ? "Preview image" : "Preview in sidebar", () => {
        if (anchor.matches("img.md-img")) viewPicture({ target: anchor });
        else previewFile(sid, path);
      }],
      ...(info.can_browse ? [["Open in browser", () => fileAction(sid, path, "browser")]] : []),
      ...(info.can_edit ? [["Open in editor", () => fileAction(sid, path, "editor")]] : []),
      ...(info.can_open ? [["Open with default app", () => fileAction(sid, path, "open")]] : []),
      ...(info.can_preview ? [["Open in Preview", () => fileAction(sid, path, "preview")]] : []),
      [info.reveal_label, () => fileAction(sid, path, "reveal")],
      ...extra,
      "-",
      ["Download", () => { void downloadFile(sid, path, info.name); }],
      ["Copy path", () => copy(info.path, "file path copied")],
    ]);
  } catch (err) { toast(err.message); }
}

function fileClick(event) {
  const target = event.target.closest("[data-file], img.md-img[data-path]");
  if (!target) return;
  event.preventDefault();
  if (!view.session) { toast("Open a session to use this file."); return; }
  const sid = view.session, path = target.dataset.file || target.dataset.path;
  if (event.type === "contextmenu" || target.classList.contains("file-more")) void fileMenu(target, sid, path);
  else if (target.matches("img.md-img")) viewPicture({ target });
  else previewFile(sid, path);
}

// Every image entry point shares the same fitted, zoomable viewer; documents keep their side-panel tabs.
const isImagePath = (path) => /\.(png|jpe?g|gif|webp)$/i.test(path);
// Pictures shown together are stepped through together: one message's attachments, the composer's, one reply's.
const PICTURES = ".pics > img, .image-preview > img, img.md-img[src]";
function viewPicture(event) {
  const source = event.target.closest(".image-preview")?.querySelector("img")
    || (event.target.tagName === "IMG" ? event.target : null);
  if (!source) return;
  let shown = [...(source.closest(".pics, #thumbs, .say")?.querySelectorAll(PICTURES) || [])];
  if (!shown.includes(source)) shown = [source];
  showPictures(shown.map((img) => ({ url: img.currentSrc || img.src, title: img.alt })), shown.indexOf(source));
}

const showPicture = (url, title) => showPictures([{ url, title }], 0);
function showPictures(pictures, at) {
  let cleanup = () => {};
  return openDialog((box, done) => {
    box.setAttribute("aria-label", "Image preview");
    const header = el("div", "picture-header");
    const heading = el("div", "picture-title");
    const name = el("span", "picture-name file-name");
    const count = el("span", "picture-count");
    heading.append(name);
    const controls = el("div", "picture-controls");
    const button = (cls, text, label, action) => {
      const b = el("button", `picture-control ${cls}`, text);
      b.type = "button";
      b.title = label;
      b.setAttribute("aria-label", label);
      b.addEventListener("click", action);
      return b;
    };
    const less = button("picture-zoom-out", "−", "Zoom out", () => zoom(scale / 1.25));
    const more = button("picture-zoom-in", "+", "Zoom in", () => zoom(scale * 1.25));
    const percent = el("span", "picture-scale", "—");
    percent.setAttribute("aria-label", "Zoom level");
    const actual = button("picture-actual", "100%", "Actual size", () => zoom(1));
    const fit = button("picture-fit", "Fit", "Fit to window", () => { fitted = true; x = y = 0; paint(); });
    controls.append(less, percent, more, actual, fit);
    const close = button("icon picture-close", "", "Close", () => done(null));
    close.append(icon("close"));
    header.append(heading, controls, close);
    const stage = el("div", "picture-stage");
    stage.title = "Scroll to zoom · Drag to pan · Double-click to fit";
    box.append(header, stage);
    const step = (cls, glyph, label, by) => {
      const b = button(`icon picture-step ${cls}`, "", label, () => show(at + by));
      b.append(icon(glyph));
      return b;
    };
    const earlier = step("picture-previous", "back", "Previous image", -1);
    const later = step("picture-next", "chev", "Next image", 1);
    if (pictures.length > 1) { heading.append(count); box.append(earlier, later); }

    let img = null;
    let scale = 1, x = 0, y = 0, fitted = true, loaded = false, alive = true, pinched = false, swipe = null;
    const pointers = new Map();
    // The picture follows the finger toward a neighbour; past either end there is none, so it only gives a little.
    const pull = () => !swipe ? 0 : pictures[at - Math.sign(swipe.dx)] ? swipe.dx : swipe.dx / 3;
    const fitScale = () => Math.min(1, stage.clientWidth / img.naturalWidth, stage.clientHeight / img.naturalHeight);
    const minScale = () => Math.min(.05, fitScale());
    const clamp = (n, low, high) => Math.min(high, Math.max(low, n));
    const paint = () => {
      for (const b of [less, more, actual, fit]) b.disabled = !loaded;
      if (!loaded || !alive || !stage.clientWidth || !stage.clientHeight) return;
      if (fitted) scale = fitScale();
      const width = img.naturalWidth * scale, height = img.naturalHeight * scale;
      const maxX = Math.max(0, (width - stage.clientWidth) / 2);
      const maxY = Math.max(0, (height - stage.clientHeight) / 2);
      x = clamp(x, -maxX, maxX); y = clamp(y, -maxY, maxY);
      img.style.maxWidth = img.style.maxHeight = "none";
      img.style.width = `${width}px`;
      img.style.height = `${height}px`;
      img.style.transform = `translate(${x + pull()}px, ${y}px)`;
      stage.classList.toggle("pannable", maxX > 0 || maxY > 0);
      percent.textContent = `${Math.max(1, Math.round(scale * 100))}%`;
      less.disabled = scale <= minScale();
      more.disabled = scale >= 8;
    };
    // Keep the image point under the pointer fixed, including a moving two-finger pinch centre.
    const zoom = (next, cx, cy, dx = 0, dy = 0) => {
      if (!loaded) return;
      const r = stage.getBoundingClientRect();
      const px = cx === undefined ? 0 : cx - r.left - r.width / 2;
      const py = cy === undefined ? 0 : cy - r.top - r.height / 2;
      next = clamp(next, minScale(), 8);
      x = px - (px - x) * next / scale + dx;
      y = py - (py - y) * next / scale + dy;
      scale = next; fitted = false;
      paint();
    };
    stage.addEventListener("wheel", (event) => {
      event.preventDefault();
      const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? stage.clientHeight : 1;
      const delta = clamp(event.deltaY * unit, -300, 300);
      zoom(scale * Math.exp(-delta * (event.ctrlKey ? .01 : .002)), event.clientX, event.clientY);
    }, { passive: false });
    stage.addEventListener("dblclick", (event) => {
      if (event.target !== img && !stage.classList.contains("pannable")) return;
      event.preventDefault();
      if (fitted) zoom(Math.max(1, scale * 2), event.clientX, event.clientY);
      else { fitted = true; x = y = 0; paint(); }
    });
    const gesture = () => {
      const [a, b = a] = [...pointers.values()];
      return { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2, distance: Math.hypot(a.x - b.x, a.y - b.y) };
    };
    stage.addEventListener("pointerdown", (event) => {
      const touch = event.pointerType === "touch", pannable = stage.classList.contains("pannable");
      // A finger can still swipe past a picture that is loading or failed to; a mouse has the keys and buttons.
      if (event.button !== 0 || (touch ? !loaded && pictures.length < 2 : !pannable)) return;
      pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
      // One finger on a picture that fits has nothing to pan, so it steps instead. A second finger makes it a pinch.
      const swiping = touch && pointers.size === 1 && pictures.length > 1 && !pannable;
      if (swipe && !swiping) { swipe = null; paint(); }
      if (swiping) swipe = { x: event.clientX, y: event.clientY, dx: 0, dy: 0 };
      stage.setPointerCapture(event.pointerId);
      stage.classList.add("dragging");
      if (pointers.size > 1) { pinched = true; event.stopPropagation(); }
    });
    stage.addEventListener("pointermove", (event) => {
      if (!pointers.has(event.pointerId)) return;
      const before = gesture();
      pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
      const after = gesture(), dx = after.x - before.x, dy = after.y - before.y;
      if (pointers.size > 1 && before.distance > 0) {
        zoom(scale * after.distance / before.distance, before.x, before.y, dx, dy);
      } else if (swipe) {
        swipe.dx = event.clientX - swipe.x; swipe.dy = event.clientY - swipe.y;
        paint();
      } else { x += dx; y += dy; paint(); }
    });
    const release = (event) => {
      if (!pointers.delete(event.pointerId)) return;
      if (pinched) event.stopPropagation();
      if (!pointers.size) { stage.classList.remove("dragging"); pinched = false; }
      const swiped = swipe;
      swipe = null;
      if (!swiped) return;
      // A swipe is a deliberate sideways stroke that ends on the screen; a cancelled or short one springs back.
      const by = event.type === "pointerup" && Math.abs(swiped.dx) >= 48 && Math.abs(swiped.dx) > Math.abs(swiped.dy)
        ? -Math.sign(swiped.dx) : 0;
      if (by && pictures[at + by]) show(at + by);
      else paint();
    };
    for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) stage.addEventListener(type, release);
    const show = (next) => {
      if (next < 0 || next >= pictures.length) return;
      at = next;
      const { url, title } = pictures[at], held = document.activeElement;
      name.textContent = name.title = title;
      count.textContent = `${at + 1} / ${pictures.length}`;
      earlier.disabled = at === 0;
      later.disabled = at === pictures.length - 1;
      // A disabled button swallows the keys pressed on it, so focus moves to the one that still steps.
      if (held === earlier && earlier.disabled) later.focus();
      if (held === later && later.disabled) earlier.focus();
      loaded = false; fitted = true; scale = 1; x = y = 0; swipe = null;
      pointers.clear();
      stage.classList.remove("pannable", "dragging");
      percent.textContent = "—";
      const picture = img = el("img");
      picture.alt = title;
      picture.draggable = false;
      // A picture stepped past must not answer for the one now shown.
      picture.addEventListener("load", () => {
        if (!alive || img !== picture) return;
        loaded = true; paint();
      }, { once: true });
      picture.addEventListener("error", () => {
        if (alive && img === picture) stage.replaceChildren(el("p", "picture-error", "Could not load this image."));
      }, { once: true });
      stage.replaceChildren(picture);
      paint();
      picture.src = url;
    };
    box.onkeydown = (event) => {
      if (composing(event) || event.ctrlKey || event.metaKey || event.altKey) return;
      const sideways = event.key === "ArrowLeft" ? -1 : event.key === "ArrowRight" ? 1 : 0;
      // Left and right pan a picture larger than the window; one that fits has nowhere to go but its neighbours,
      // and those stay reachable past a picture that is still loading or failed to.
      if (sideways && pictures.length > 1 && !stage.classList.contains("pannable")) show(at + sideways);
      else if (!loaded) return;
      else if (["+", "="].includes(event.key)) zoom(scale * 1.25);
      else if (event.key === "-") zoom(scale / 1.25);
      else if (event.key === "0") { fitted = true; x = y = 0; paint(); }
      else if (event.key === "1") zoom(1);
      else if (event.key.startsWith("Arrow") && stage.classList.contains("pannable")) {
        x += event.key === "ArrowLeft" ? 40 : event.key === "ArrowRight" ? -40 : 0;
        y += event.key === "ArrowUp" ? 40 : event.key === "ArrowDown" ? -40 : 0;
        paint();
      } else return;
      event.preventDefault(); event.stopPropagation();
    };
    const resize = new ResizeObserver(paint);
    resize.observe(stage);
    cleanup = () => { alive = false; resize.disconnect(); pointers.clear(); };
    show(at);
  }, "picture").finally(() => cleanup());
}

function bindReplyImages(node) {
  const session = view.replaying && view.loadingSession || view.session;
  for (const img of node.querySelectorAll("img.md-img:not([src])")) {
    if (!session) { img.replaceWith(img.alt || img.dataset.path); continue; }
    img.loading = "lazy";
    img.title = img.dataset.path;
    img.tabIndex = 0;
    img.setAttribute("role", "button");
    img.setAttribute("aria-label", `Preview ${img.alt || baseName(img.dataset.path)}`);
    img.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") { event.preventDefault(); img.click(); }
    });
    img.addEventListener("error", () => {
      const fallback = el("code", "md-img-error", img.dataset.path);
      fallback.dataset.path = img.dataset.path;
      fallback.dataset.alt = img.alt;
      img.replaceWith(fallback);
    }, { once: true });
    img.src = authURL(`/api/sessions/${session}/file?path=${encodeURIComponent(img.dataset.path)}`);
  }
}

function fillSay(node, text) {
  renderMarkdown(node, text);
  node.dataset.raw = text;
  node.querySelector(":scope > .copy-all")?.remove();
  const button = el("button", "copy-all act");
  button.type = "button";
  button.title = "Copy reply";
  button.setAttribute("aria-label", "Copy reply");
  button.append(icon("copy"));
  button.addEventListener("click", () => copy(text, "reply copied", button));
  node.prepend(button);
  return node;
}
const sayNode = (text, cls = "say") => fillSay(el("div", cls), text);

function clockTime(ms) {
  const d = new Date(ms);
  const options = { hour: "2-digit", minute: "2-digit" };
  return d.toDateString() === new Date().toDateString() ? d.toLocaleTimeString([], options)
    : d.toLocaleString([], { month: "short", day: "numeric", ...options });
}

// Under a turn's answer: copy it, branch the conversation from here into a new chat, and when the turn ended.
function answerFoot(node, n, ended) {
  node.classList.add("final");
  const foot = el("div", "foot");
  const button = (name, title, act) => {
    const b = el("button", "act");
    b.type = "button";
    b.title = title;
    b.setAttribute("aria-label", title);
    b.append(icon(name));
    b.addEventListener("click", act);
    foot.append(b);
  };
  button("copy", "Copy", (e) => copy(node.dataset.raw || "", "reply copied", e.currentTarget));
  if (Number.isInteger(n) && n >= 0) button("branch", "Branch in new chat", () => branch(n));
  if (ended > 0) {
    const time = el("time", "", clockTime(ended));
    time.dateTime = new Date(ended).toISOString();
    time.title = new Date(ended).toLocaleString();
    foot.append(time);
  }
  node.append(foot);
}

function contextLine(what, note, cls = "") {
  const live = cls === "live";
  const line = el("div", `ctx ${cls}`);
  const words = el("span", "what");
  words.append(el("span", live ? "shimmer" : "", what));
  if (note) words.append(el("span", "n", note));
  line.append(words);
  return line;
}

// Whether the model works on this session: here, or in another Freehand process (the terminal, another window).
const atWork = (state) => Boolean(state && (state.busy || state.elsewhere));

const FOLDS_LIVE = new Set(["model_call", "tool_start", "tool_end", "context_edit"]);

const CALL_THROUGH = new Set(["reasoning", "text", "tool_start", "assistant", "context_edit", "turn_end", "interrupt",
  "retry_end", "transport_fallback"]);

function show(ev) {
  if (!view.replaying && ev.state && Number.isSafeInteger(ev.seq)) {
    view.lastStateEvent = { id: ev.state.id, seq: ev.seq };
  }
  if (ev.type === "bash_job") {
    // * Replayed progress must not replace a newer terminal revision from hello.
    if (!view.state || view.replaying) return;
    const jobs = view.state.bash_jobs || [];
    const prior = jobs.find((job) => job.job_id === ev.job_id);
    if (!prior || ev.revision > prior.revision) {
      view.state.bash_jobs = [...jobs.filter((job) => job.job_id !== ev.job_id), ev];
    }
    return;
  }
  if (ev.type === "subagent_job") {
    updateJob(ev);
    return;
  }
  if (ev.type === "todos") {
    if (!view.replaying && view.state) {
      const { todos, todos_error, todos_preserved } = ev;
      view.state = { ...view.state, todos, todos_error, todos_preserved };
      drawTodos();
    }
    return;
  }
  if (ev.type === "keepalive") {
    if (!view.replaying && view.state) {
      view.state = { ...view.state, keepalive: ev.keepalive };
      drawKeepAlive();
    }
    return;
  }
  if (ev.type === "usage") {
    if (!view.replaying && view.state) {
      view.state = { ...view.state, ...ev.usage };
      drawUsage();
    }
    return;
  }
  if (ev.type === "user") {
    // History and a live echo can name the same message; identical text in another turn is still a new one.
    const key = !ev.queued && Number.isSafeInteger(ev.n) ? `turn:${ev.n}`
      : Number.isSafeInteger(ev.seq) ? `event:${ev.seq}` : null;
    if (key !== null) {
      if (view.userMessages.has(key)) {
        if (!view.replaying && !ev.queued && !ev.pics) view.sentPics = null;
        return;
      }
      view.userMessages.add(key);
    }
  }
  if (!view.replaying && !nearBottom() && (ev.delta || ev.text || ev.type.startsWith("tool_"))
      && ["text", "assistant", "user", "tool_start", "tool_end", "tool_output", "reasoning"].includes(ev.type)) {
    view.unseenContent = true;
    syncLatest();
  }
  if (view.retry && CALL_THROUGH.has(ev.type)) { view.retry = null; drawRetry(); }
  showEvent(ev);
  const busy = atWork(view.state);
  if ((ev.type === "user" || ev.type === "model_call") && (busy || ev.type === "model_call")) ensureLive();
  if (FOLDS_LIVE.has(ev.type) && busy) foldLive();
}

function showNotSent(event, back = event.give_back?.length || event.returned_images?.length) {
  if (event.not_sent?.length) {
    add(el("div", "note", "Not sent: " + event.not_sent.join(" / ") + (back ? " · back in the input" : "")));
  }
}

function showEvent(ev) {
  if (view.editing && !["tool_output", "tool_end", "context_edit"].includes(ev.type)) {
    view.editing.remove();                            // the command did not edit the context after all
    view.editing = null;
  }
  const before = view.clock;                        // when the turn before a message from the person ended
  // when this happened: now, or, for a session read back from its journal, when the journal says
  if (ev.at) view.clock = ev.at * 1000; else if (!view.replaying) view.clock = Date.now();
  switch (ev.type) {
    case "deleted":                                   // in another tab or window
      if (view.deleting === view.session) break;
      toast("this session was deleted (moved to Freehand's trash folder)");
      clearSession();
      refreshOverview();
      break;
    case "suggestion":
      if (!view.replaying) window.freehandSuggestions?.display(ev);
      break;
    case "hello":
    case "retry_started":
    case "idle":
      setState(ev.state);
      if (ev.type === "retry_started") {
        if (view.retryReceipt) view.retryReceipt.dataset.at = view.turnStart;
        ensureLive();
      }
      for (const job of ev.jobs || []) updateJob(job);
      for (const job of ev.bash_jobs || []) show(job);
      if (!ev.state?.retry) { view.retry = null; drawRetry(); }
      if (ev.state?.retry && atWork(ev.state)) retryState(ev.state.retry);
      if (ev.state?.transport_notice && atWork(ev.state)) transportNotice(ev.state.transport_notice);
      if (ev.type === "idle") { refreshOverview(); refreshChanged(); }
      if (ev.problem) notice(ev.problem);           // a model chosen mid-turn that could not be set
      break;
    case "user":
      log.querySelector(".welcome")?.remove();
      closeBlocks();
      endGroup();
      if (!view.replaying) removeWaiting(ev);
      if (!view.replaying && !ev.queued && !ev.pics) {
        if (view.sentPics && ev.images > 0 && !ev.pictures?.length) ev = { ...ev, pics: view.sentPics };
        view.sentPics = null;
      }
      if (!ev.queued) {
        foldTurn(before);
        view.workDescription = "";
      }
      if (!ev.queued && !view.replaying && view.state && !view.state.busy) {   // sent from another tab
        view.turnStart = Date.now();
        setState({ ...view.state, busy: true, stopping: false });
      }
      if (!ev.queued) {
        view.asked = ev.n;
        view.retryReceipt?.querySelector(".again")?.remove();
        view.retryReceipt = null;
        if (!view.replaying) setChanges(null);        // a new message: nothing has changed since it yet
      }
      view.sent.push(ev.text);
      const mine = add(userNode(ev));
      mine.dataset.at = view.clock;
      if (!view.replaying) {                          // just sent: it settles into place; history is simply there
        mine.classList.add("fresh");
        setTimeout(() => mine.classList.remove("fresh"), 400);
      }
      if (view.state && !view.state.title && !$("title").isContentEditable) {
        $("title").textContent = clipTitle(ev.text);
      }
      if (!view.replaying) toBottom();
      break;
    case "returned": {
      // * A live draft can arrive while a second history snapshot is being painted.
      if (view.replaying && !ev.liveDraft) break;
      if (ev.images?.length) view.sentPics = null;
      if (ev.texts?.length) restoreUserMessage(ev.texts.join("\n\n"));
      view.images.push(...(ev.images || []).map((image) => ({
        ...image, url: image.url || `data:image/png;base64,${image.data}`,
      })));
      drawThumbs();
      keepDraft();
      for (const text of ev.texts || []) {
        const i = view.waiting.findIndex((n) => n.dataset.text === text);
        if (i !== -1) view.waiting.splice(i, 1)[0].remove();
      }
      syncOutbox();
      if (!ev.not_sent) notice("Queued messages were not sent; they are back in the input.");
      break;
    }
    case "queue_changed":
      if (!view.replaying) setState(ev.state);
      break;
    case "configured":
      if (!view.replaying) {
        setState(ev.state);
        if (ev.converted) notice("Conversation converted. Earlier provider-specific reasoning was discarded.");
      }
      break;
    case "unqueued":
      if (ev.state) setState(ev.state); else removeWaiting(ev);
      break;
    case "shared":
      closeBlocks();
      endGroup();
      add(el("div", "note", "Shared with the model: " + (ev.text.split("\n")[1] || ev.text.split("\n")[0])));
      break;
    case "title":                                     // named after its first exchange
      if (document.activeElement !== $("title")) setState({ ...view.state, title: ev.title });
      refreshOverview();
      break;
    case "shell_start":
      if (view.replaying) break;
      view.shelling = ev.command;
      notice(`Running ${ev.command.split("\n")[0].slice(0, 80)} in your shell · Esc stops it`);
      break;
    case "shell": {
      if (view.shelling) { view.shelling = null; notice(""); }
      closeBlocks();
      const tool = addTool({ name: "bash", args: { command: ev.command } });
      tool.box.classList.add("shell");
      endTool(tool, { ok: ev.rc === 0, status: ev.rc === 0 ? "you ran this" : `you ran this · exit ${ev.rc}`,
                      output: ev.output });
      tool.box.open = true;
      tool.box.append(el("div", "shared", ev.shared ? "The model sees this with your next message"
        : "Not shared with the model"));
      view.group.classList.add("mine");               // the person's own command: no summary line over it
      endGroup();
      if (!view.replaying) toBottom();
      break;
    }
    case "model_call":
      view.callNodes = new Set();
      view.retry = null;
      drawRetry();
      // the message is on disk by now (the request is being made), so the sidebar can list and order it
      if (view.relist) { view.relist = false; refreshOverview(); }
      closeBlocks();
      working("thinking");
      break;
    case "text":
      if (!view.text) {
        endGroup();
        const node = add(el("div", "say"));
        view.text = paced(node, (raw) => renderMarkdown(node, raw), () => fillSay(node, node.dataset.raw));
        view.callNodes?.add(node);
        if (!view.replaying) freshly(node);           // it comes in softly, then grows as it is written
      }
      feed(view.text, ev.delta);
      working("writing");
      break;
    case "assistant":
      closeBlocks();
      endGroup();
      add(sayNode(ev.text, ev.cut ? "say cut" : "say"));
      break;
    case "reasoning":
    case "thought":
      // Work is described by tool titles; keep reasoning in session data, not in the conversation UI.
      break;
    case "block_end":
      // Providers can split one reply across text items, even inside a Markdown fence.
      // Finish the pacing, but let the next text item resume the same Markdown source and node.
      if (view.text) {
        view.text.node.dataset.raw = view.text.raw;
        closePaced(view.text);
      }
      break;
    case "tool_start": {
      view.callNodes = new Set();
      closeBlocks();
      const tool = addTool(ev);
      if (ev.call_id) view.tools.set(ev.call_id, tool);
      else view.tool = tool;
      // Fast commands finish before the next status tick; keep their purpose through the following model call.
      const description = toolDescription(ev.args, ev.name);
      view.workDescription = description || view.workDescription;
      working(description || "working");
      // The model edits its context with a command like any other, and the edit is only known once the command
      // has ended. A command that names the transcript is the best sign of one under way; if it was only a look,
      // the line goes away again.
      if (/transcript\.json/.test(tool.command)) {
        endGroup();
        view.editing = add(contextLine("The model is editing its context", "", "live"));
      }
      break;
    }
    case "tool_output": {
      const tool = ev.call_id ? view.tools.get(ev.call_id) : view.tool;
      if (tool) {
        const output = tool.output;
        const follow = output.scrollHeight - output.clientHeight - output.scrollTop < 24;
        tool.live = (tool.live + ev.delta).slice(-6000);
        output.textContent = tool.live;
        if (follow) output.scrollTop = output.scrollHeight;
      }
      break;
    }
    case "tool_end": {
      const tool = ev.call_id ? view.tools.get(ev.call_id) : view.tool;
      if (ev.name === "subagent" && ev.call_id && Number.isInteger(ev.parent_turn)
          && tool !== view.jobParents.get(parentKey(ev.parent_turn, ev.call_id))) break;
      if (tool) endTool(tool, ev);
      if (ev.call_id) view.tools.delete(ev.call_id);
      else view.tool = null;
      const active = [...view.tools.values()].at(-1) || view.tool;
      working(active ? toolDescription(active.args, active.file) || "working" : "thinking");
      if (!view.replaying) refreshChangedSoon();      // workspace overview follows files changed by commands
      break;
    }
    case "tool":
      closeBlocks();
      view.workDescription = toolDescription(ev.args, ev.name) || view.workDescription;
      endTool(addTool(ev), ev);
      break;
    case "compaction_start":
      closeBlocks();
      add(el("div", "note", "Compacting context…"));
      break;
    case "compaction":
      closeBlocks();
      endGroup();
      add(el("div", "note", ev.note));
      if (ev.state) setState(ev.state);
      break;
    case "context_edit": {
      closeBlocks();
      endGroup();
      if (ev.viewed) {
        add(el("div", "note viewed", `The model looked at ${ev.note}`));
      } else {
        const line = ev.you ? contextLine("You edited the context", ev.note)
          : contextLine("The model edited its context", ev.note, "own");
        if (view.editing) {                           // in its place, and in its place in the order of things
          line.dataset.seq = view.editing.dataset.seq;
          view.editing.replaceWith(line);
        } else add(line);
      }
      if (view.editing) view.editing.remove();
      view.editing = null;
      if (ev.state) setState(ev.state);
      break;
    }
    case "finish":
      closeBlocks();
      endGroup();
      if (ev.summary.trim()) add(sayNode(ev.summary, "say finish"));
      break;
    case "changes":
      closeBlocks();
      endGroup();
      add(el("div", "note")).append(filesChip(ev));
      if (!view.replaying) refreshChanged();
      break;
    case "external": {                                // another Freehand process works on this session
      if (view.replaying) break;
      const top = log.scrollTop, stick = nearBottom();
      drawHistory(ev.history, atWork(ev.state));
      setState(ev.state);
      if (!stick) { view.stuck = false; log.scrollTop = top; syncLatest(); }   // where the person was reading
      // "send it once that turn is done": it is done, and the note would stay to say otherwise
      if (!ev.state.elsewhere && $("notice").textContent.includes("another Freehand window or terminal")) notice("");
      refreshChanged();
      refreshOverview();
      if (ev.done) {
        announce("The model is done.");
        ended(view.session, view.state && view.state.title, "The model is done.", true);
      }
      break;
    }
    case "flags":                                     // pinned or archived in another tab
      applyFlags(ev.state);
      break;
    case "interrupt":
      closeBlocks();
      endGroup();
      add(el("div", "receipt", "Stopped"));
      break;
    case "stopping":
      setStopping(true);
      break;
    case "retry":
      rollbackCall();
      retryState(ev);
      working("thinking");
      break;
    case "retry_end":
      break;
    case "transport_fallback":
      rollbackCall();
      transportNotice(ev);
      working("thinking");
      break;
    case "turn_end": {
      const foldAnchor = view.replaying ? null : captureFoldAnchor();
      if (ev.state && !view.replaying) setState(ev.state);
      if (["error", "stopped_usage_limit", "stopped_refusal", "context_full"].includes(ev.status)) rollbackCall();
      view.callNodes = new Set();
      const cut = ev.status === "interrupted" && view.text && !view.replaying ? view.text.node : null;
      closeBlocks(Boolean(cut));                      // stopped: what it had is there at once, not still flowing
      if (cut) {                                      // what it had written stays in the conversation, for it too
        cut.classList.add("cut");
        cut.after(el("div", "note", ev.kept ? "Stopped mid-reply: the model has what it wrote so far."
          : "Stopped mid-reply: the model does not keep this part, and it is gone on a reload."));
      }
      if (view.tool) { endTool(view.tool, { ok: false, status: "stopped", output: view.tool.live }); view.tool = null; }
      for (const tool of view.tools.values()) endTool(tool, { ok: false, status: "stopped", output: tool.live });
      view.tools.clear();
      endGroup();
      const good = ev.status === "replied" || ev.status === "done";
      if (!Array.isArray(view.state?.queued_messages)) {
        view.waiting = view.waiting.filter((note) => {
          if (good && note.dataset.mode === "queue") return true;
          note.remove();
          return false;
        });
      }
      syncOutbox();
      foldTurn(view.clock, foldAnchor);
      view.workDescription = "";
      const text = good ? "" : ev.summary || ENDINGS[ev.status] || "The turn failed.";
      if (text) {
        const receipt = add(withLinks(el("div", "receipt " + (ev.status === "interrupted" ? "" : "err")), text));
        if (ev.status === "error" && ev.retry_id && !ev.not_sent?.length) {
          receipt.dataset.retryId = ev.retry_id;
          receipt.dataset.at = view.clock;
          if (Number.isInteger(view.asked)) receipt.dataset.n = view.asked;
          view.retryReceipt = receipt;
        }
      }
      showNotSent(ev, view.replaying ? false : undefined);
      if (!view.replaying) {
        announce(good ? "The model is done." : text);
        ended(view.session, view.state && view.state.title, good ? "The model is done." : text, good);
      }
      break;
    }
    default:
      break;
  }
}

let noticeAudio = null, lastNoticeSound = 0;
async function playNoticeSound(ok) {
  const now = Date.now();
  if (now - lastNoticeSound < 400) return;
  lastNoticeSound = now;
  try {
    noticeAudio?.pause();
    noticeAudio = new Audio(ok ? "/notify-done.wav" : "/notify-question.wav");
    await noticeAudio.play();
  } catch { /* * Browser autoplay policy can block sound even when notifications are allowed. */ }
}

// A turn ended in session *id*: while the person is elsewhere the Dock (or taskbar) says so, and with notifications
// on, the system does; a click on it brings the window up on that session.
function ended(id, title, body, ok) {
  const away = document.hidden || !document.hasFocus();
  if (away && desktop && desktop.attention) desktop.attention();
  if (view.notify !== "system") return;
  if (!away) {                                        // in sight: only one the person is not looking at is said
    if (id !== view.session) {
      toast(`“${title || "a session"}” is done`, ["Open", () => guard(openSession)(id)], "done");
    }
    return;
  }
  if (desktop && desktop.notify) {                    // the app's own card (desktop/notice.js), in the page's look
    desktop.notify(title || "Freehand", body, id, { ok,
      dark: getComputedStyle(document.documentElement).colorScheme === "dark", lang: document.documentElement.lang });
    return;
  }
  if (!window.Notification || Notification.permission !== "granted") return;
  try {
    const note = new Notification(title || "Freehand", { body, tag: `freehand-${id}` });
    void playNoticeSound(ok);
    note.onclick = () => {
      window.focus();
      if (desktop && desktop.focus) desktop.focus();
      note.close();
      if (id && id !== view.session) guard(openSession)(id);
    };
  } catch { /* a browser that only shows them from a service worker */ }
}

// An error often names the page that fixes it (credits, keys, status): its links can be followed.
function withLinks(node, text) {
  for (const [i, part] of text.split(/(https?:\/\/[^\s<>"']+[^\s<>"'.,;:!?)])/).entries()) {
    if (i % 2 === 0) { if (part) node.append(part); continue; }
    const a = el("a", "", part);
    a.href = part;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    node.append(a);
  }
  return node;
}

function drawHistory(history, busy = false, options = null) {
  cancelHistoryReplay();
  cancelPacing();
  const token = ++historyReplay;
  resetJobCards();
  clearTimeout(view.retryTimer);
  view.retry = null;
  view.callNodes = new Set();
  view.text = view.tool = view.group = view.editing = null;
  view.tools.clear();
  view.workDescription = "";
  view.paced = new Set();
  view.waiting = [];
  syncOutbox();
  view.userMessages = new Set();
  view.sent = [];
  view.asked = null;
  view.retryReceipt = null;
  view.clock = 0;
  setWorking(false);
  log.replaceChildren();
  if (!history.length) {
    view.partialLog = false;
    view.replaying = false;
    if (log.dataset) delete log.dataset.replaying;
    syncLogLock();
    log.append(welcome());
    if (!options?.deferScroll) toBottom();
    return true;
  }
  view.replaying = true;
  view.partialLog = true;
  if (log.dataset) log.dataset.replaying = "1";
  syncLogLock();
  function stepEvent(ev) {
    if (busy && ev.type === "tool" && ev.active) {
      show({ ...ev, type: "tool_start" });
      const tool = ev.call_id ? view.tools.get(ev.call_id) : view.tool;
      if (ev.started_at) tool.started = ev.started_at * 1000;
    } else {
      show(ev);
    }
  }
  function finishReplay() {
    if (token !== historyReplay) return false;
    closeBlocks();
    if (!busy) { endGroup(); foldTurn(); }
    view.replaying = false;
    view.partialLog = false;
    if (log.dataset) delete log.dataset.replaying;
    syncLogLock();
    if (view.background.size) drawBackground();
    if (busy) { ensureLive(); foldLive(); view.clock = Date.now(); }
    if (view.paced.size) pace();
    if (!options?.deferScroll) toBottom();
    log.classList.add("arriving");
    clearTimeout(view.arriving);
    view.arriving = setTimeout(() => log.classList.remove("arriving"), 260);
    return true;
  }

  // * Keep short histories synchronous and yield between batches so navigation can cancel a long replay.
  let index = 0;
  const chunkMs = options?.chunkMs || 12;
  const isCurrent = options?.isCurrent || (() => true);
  function slice() {
    const start = replayNow();
    while (index < history.length) {
      stepEvent(history[index++]);
      if (index >= 32 && (index & 15) === 0 && replayNow() - start >= chunkMs) break;
    }
  }
  try {
    if (!options?.chunked) {
      for (const ev of history) stepEvent(ev);
      return finishReplay();
    }
    slice();
    if (index === history.length) return finishReplay();
  } catch (error) {
    if (token === historyReplay) cancelHistoryReplay();
    throw error;
  }
  return new Promise((resolve, reject) => {
    historyReplayResolve = resolve;
    function runChunk() {
      if (token !== historyReplay) { resolve(false); return; }
      historyReplayTimer = 0;
      try {
        if (!isCurrent()) { cancelHistoryReplay(); return; }
        slice();
        if (index < history.length) {
          historyReplayTimer = setTimeout(runChunk, 0);
          return;
        }
        historyReplayResolve = null;
        resolve(finishReplay());
      } catch (error) {
        if (token === historyReplay) {
          historyReplayResolve = null;
          cancelHistoryReplay();
        }
        reject(error);
      }
    }
    historyReplayTimer = setTimeout(runChunk, 0);
  });
}

// Toolbars and images have state of their own: keep focus, loaded pixels and pending requests as tokens arrive.
function renderMarkdown(node, text) {
  if (!node.firstChild) {
    clearTimeout(node._renderTimer);
    node.innerHTML = markdown(text);
    bindReplyImages(node);
    return;
  }
  const selected = getSelection();
  if (!selected.isCollapsed && node.contains(selected.anchorNode)) {
    clearTimeout(node._renderTimer);
    node._renderTimer = setTimeout(() => { if (node.isConnected) renderMarkdown(node, text); }, 200);
    return;
  }
  clearTimeout(node._renderTimer);
  const template = document.createElement("template");
  template.innerHTML = markdown(text);
  // Moving a live image into a template's inert document restarts its load, even if its src is unchanged.
  const content = document.adoptNode(template.content);
  const focus = node.contains(document.activeElement) ? document.activeElement : null;
  const old = [...node.querySelectorAll(".code")];
  const scrolls = old.map((block) => block.querySelector("pre").scrollLeft);
  content.querySelectorAll(".code").forEach((block, i) => {
    const previous = old[i];
    if (!previous) return;
    const code = previous.querySelector("code"), next = block.querySelector("code");
    if (code.innerHTML !== next.innerHTML) code.innerHTML = next.innerHTML;
    previous.querySelector(".code-bar > span").textContent = block.querySelector(".code-bar > span").textContent;
    block.replaceWith(previous);
  });
  const images = new Map();
  const imageKey = (img) => JSON.stringify([img.dataset.path, img.alt ?? img.dataset.alt]);
  for (const img of node.querySelectorAll("img.md-img, code.md-img-error")) {
    const key = imageKey(img), matches = images.get(key) || [];
    matches.push(img);
    images.set(key, matches);
  }
  content.querySelectorAll("img.md-img").forEach((img) => {
    // Each occurrence owns a node, including failed loads so each token cannot start another failing request.
    const previous = images.get(imageKey(img))?.shift();
    if (previous) img.replaceWith(previous);
  });
  const foot = node.querySelector(":scope > .foot"), copyButton = node.querySelector(":scope > .copy-all");
  const changed = node.querySelector(":scope > .note.changed");   // folded in by foldTurn while it still flowed
  node.replaceChildren(content);
  old.forEach((block, i) => { block.querySelector("pre").scrollLeft = scrolls[i]; });
  if (copyButton) node.prepend(copyButton);
  if (changed) node.append(changed);
  if (foot) node.append(foot);
  if (focus?.isConnected) focus.focus({ preventScroll: true });
  bindReplyImages(node);
}

// Keep a character at the same screen height when wrapping changes, not merely the old scrollTop in pixels.
function readingPosition() {
  if (nearBottom()) return { bottom: true };
  const bounds = log.getBoundingClientRect();
  const x = Math.min(bounds.right - 28, bounds.left + Math.max(50, bounds.width * .4));
  const y = bounds.top + 32;
  const range = document.caretRangeFromPoint?.(x, y);
  if (range && log.contains(range.startContainer) && range.startContainer.nodeType === Node.TEXT_NODE) {
    const count = range.startContainer.length;
    if (count) {
      const at = Math.min(range.startOffset, count - 1);
      range.setStart(range.startContainer, at);
      range.setEnd(range.startContainer, at + 1);
      return { range, top: range.getBoundingClientRect().top };
    }
  }
  const element = [...log.children].find((n) => n.getBoundingClientRect().bottom > bounds.top + 4);
  return element ? { element, top: element.getBoundingClientRect().top } : null;
}
function restoreReading(position) {
  if (!position) return;
  if (position.bottom) { if (nearBottom()) toBottom(); return; }
  const target = position.range || position.element;
  const connected = position.range ? log.contains(position.range.startContainer) : position.element.isConnected;
  if (!connected) return;
  const rect = target.getBoundingClientRect();
  if (!rect.height) return;                           // its fold was intentionally closed
  log.scrollTop += rect.top - position.top;
  lastScrollTop = log.scrollTop;
}

let drawerRequest = 0;
const fileTabs = [];
let activeFile = null, fileTabSequence = 0;
const savePreviewScroll = () => {
  if (activeFile?.panel && !activeFile.panelLoading && !activeFile.panel.hidden) {
    activeFile.scroll = activeFile.panel.scrollTop;
  }
};
function refreshFile(tab) {
  if (tab.sid !== view.session) return;
  if (activeFile === tab) savePreviewScroll();
  tab.panel?.remove();
  tab.panel = null;
  delete tab.data;
  delete tab.error;
  tab.requested = false;
  tab.loading = true;
  previewFile(tab.sid, tab.path);
}
function previewIcon(name, label, action) {
  const button = el("button", "icon");
  button.type = "button";
  button.title = label;
  button.setAttribute("aria-label", label);
  button.append(icon(name));
  button.addEventListener("click", action);
  return button;
}
function previewFile(sid, path) {
  if (sid !== view.session) return;
  if (isImagePath(path)) {
    void showPicture(authURL(`/api/sessions/${sid}/file?path=${encodeURIComponent(path)}`), baseName(path));
    return;
  }
  drawerRequest++;
  let tab = fileTabs.find((t) => t.sid === sid && t.path === path);
  if (!tab) {
    tab = { sid, path, loading: true, source: false, scroll: 0, id: ++fileTabSequence };
    fileTabs.push(tab);
    if (fileTabs.length > 12) fileTabs.shift().panel?.remove();
  }
  if (activeFile === tab && view.drawer === "files" && tab.panel?.isConnected && !tab.loading) return;
  if (view.drawer === "files") savePreviewScroll();
  activeFile = tab;
  drawFilePreview();
  if (tab.data || tab.error || tab.requested) return;
  tab.requested = true;
  api(`/api/sessions/${sid}/file-preview?path=${encodeURIComponent(path)}`).then((data) => {
    tab.data = tab.info = data;
  }).catch((err) => { tab.error = err.message; tab.info = err.file; }).finally(() => {
    tab.loading = false;
    if (view.session === sid && view.drawer === "files" && activeFile === tab) drawFilePreview();
  });
}
function drawFilePreview() {
  const tab = activeFile;
  if (!tab || tab.sid !== view.session) return;
  // A document-looking symlink can resolve to an image; the server's classification takes precedence.
  if (tab.data?.kind === "image") {
    fileTabs.splice(fileTabs.indexOf(tab), 1);
    tab.panel?.remove();
    activeFile = fileTabs.filter((t) => t.sid === tab.sid).at(-1) || null;
    if (activeFile) drawFilePreview(); else closeDrawer();
    void showPicture(authURL(`/api/sessions/${tab.sid}/file?path=${encodeURIComponent(tab.data.path)}`), tab.data.name);
    return;
  }
  const focusTabs = $("drawer-tools").contains(document.activeElement);
  const previewKey = `${tab.sid}:${tab.path}`;
  if (view.drawer === "files" && $("drawer-body").dataset.previewKey === previewKey) {
    savePreviewScroll();
  }
  const tabs = el("div", "file-tabs");
  tabs.setAttribute("role", "tablist");
  tabs.setAttribute("aria-label", "Previewed files");
  const available = fileTabs.filter((t) => t.sid === tab.sid);
  available.forEach((t, i) => {
    const item = el("span", "file-tab" + (t === tab ? " current" : ""));
    const select = el("button", "tab-name");
    select.innerHTML = fileIcon(t.path);
    select.append(el("span", "file-name", baseName(t.path)));
    select.type = "button";
    select.title = t.path;
    select.setAttribute("role", "tab");
    select.id = `file-tab-${t.id}`;
    select.setAttribute("aria-controls", `file-preview-panel-${t.id}`);
    select.setAttribute("aria-selected", String(t === tab));
    select.tabIndex = t === tab ? 0 : -1;
    select.addEventListener("click", () => previewFile(t.sid, t.path));
    select.addEventListener("contextmenu", (event) => {
      event.preventDefault(); void fileMenu(select, t.sid, t.path);
    });
    select.addEventListener("keydown", (event) => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      event.preventDefault();
      const n = event.key === "Home" ? 0 : event.key === "End" ? available.length - 1
        : (i + (event.key === "ArrowLeft" ? available.length - 1 : 1)) % available.length;
      previewFile(available[n].sid, available[n].path);
      $("drawer-tools").querySelector('[role="tab"][aria-selected="true"]')?.focus();
    });
    const close = el("button", "icon", "×");
    close.type = "button";
    close.setAttribute("aria-label", `Close ${baseName(t.path)}`);
    close.addEventListener("click", () => {
      savePreviewScroll();
      fileTabs.splice(fileTabs.indexOf(t), 1);
      t.panel?.remove();
      if (t === activeFile) activeFile = available[i + 1] || available[i - 1] || null;
      if (activeFile) {
        drawFilePreview();
        $("drawer-tools").querySelector('[role="tab"][aria-selected="true"]')?.focus();
      } else closeDrawer();
    });
    item.append(select, close);
    tabs.append(item);
  });
  const toolbar = el("div", "preview-toolbar");
  const files = previewIcon("folder", "Browse files", () => window.freehandWorkbench?.open("files"));
  const breadcrumb = el("div", "preview-breadcrumb");
  const fullPath = tab.info?.path || tab.path;
  breadcrumb.title = fullPath;
  const parent = baseName(fullPath.replaceAll("\\", "/").split("/").slice(0, -1).join("/"));
  if (parent && parent !== "/") breadcrumb.append(el("span", "preview-parent file-name", parent),
    el("span", "preview-separator", "›"));
  const filename = el("span", "preview-filename file-name", baseName(tab.path));
  breadcrumb.append(filename);
  breadcrumb.addEventListener("contextmenu", (event) => {
    event.preventDefault(); void fileMenu(breadcrumb, tab.sid, tab.path);
  });
  const tools = el("div", "preview-tools");
  const refresh = previewIcon("refresh", "Refresh", () => refreshFile(tab));
  refresh.disabled = tab.loading;
  const more = previewIcon("more", "File actions", () => {
    const extra = tab.data?.kind === "pdf" ? ["-", [tab.pdfControls ? "Hide PDF controls" : "Show PDF controls", () => {
      tab.pdfControls = !tab.pdfControls;
      tab.panel?.remove();
      tab.panel = null;
      drawFilePreview();
    }]] : [];
    void fileMenu(more, tab.sid, tab.path, extra);
  });
  more.setAttribute("aria-haspopup", "menu");
  if (tab.info?.can_browse) {
    tools.append(previewIcon("external", "Open in browser", () => fileAction(tab.sid, tab.path, "browser")));
  }
  tools.append(refresh, more);
  toolbar.append(files, breadcrumb, tools);
  if (!tab.panel || tab.panelLoading !== tab.loading) {
    tab.panelLoading = tab.loading;
    tab.panel?.remove();
    const panel = tab.panel = el("div", "file-preview");
    panel.id = `file-preview-panel-${tab.id}`;
    panel.setAttribute("aria-labelledby", `file-tab-${tab.id}`);
    panel.setAttribute("role", "tabpanel");
    panel.tabIndex = 0;
    panel.setAttribute("aria-label", baseName(tab.path));
    panel.setAttribute("aria-busy", String(tab.loading));
    if (tab.loading) panel.append(el("p", "lede", "Loading file…"));
    else if (tab.error) {
      const empty = el("div", "preview-unavailable");
      const type = el("span", "preview-file-icon");
      type.innerHTML = fileIcon(tab.path);
      empty.append(type, el("h3", "", "Preview unavailable"), el("p", "preview-error", tab.error));
      const actions = el("div", "preview-fallback-actions");
      if (tab.info?.can_open || tab.info?.can_browse) {
        const open = el("button", "btn", tab.info.can_browse ? "Open in browser" : "Open with default app");
        open.type = "button";
        open.addEventListener("click", () => fileAction(tab.sid, tab.path, tab.info.can_browse ? "browser" : "open"));
        actions.append(open);
      }
      if (tab.info) {
        const download = el("button", "btn", "Download");
        download.type = "button";
        download.addEventListener("click", () => { void downloadFile(tab.sid, tab.path, tab.info.name); });
        actions.append(download);
      }
      empty.append(actions);
      panel.append(empty);
    } else if (tab.data.kind === "html" && !tab.source) {
      const frame = el("iframe", "preview-html");
      frame.title = tab.data.name;
      frame.setAttribute("sandbox", "allow-scripts");
      frame.referrerPolicy = "no-referrer";
      frame.src = tab.data.preview_url;
      panel.classList.add("html-document");
      panel.append(frame);
    } else if (tab.data.kind === "pdf") {
      const frame = el("iframe", "preview-pdf");
      frame.title = tab.data.name;
      // Keep Chromium's native, selectable PDF renderer; its navigation chrome is opt-in, not another nested app.
      frame.src = authURL(`/api/sessions/${tab.sid}/pdf?path=${encodeURIComponent(tab.path)}`)
        + `#toolbar=${tab.pdfControls ? 1 : 0}&navpanes=0&pagemode=none&view=FitH`;
      panel.classList.add("pdf-document");
      panel.append(frame);
    } else if (tab.data.kind === "csv") {
      const table = el("table", "data-table");
      for (const [i, row] of tab.data.rows.entries()) {
        const tr = el("tr");
        tr.append(el("th", "", i + 1), ...row.map((cell) => el(i === 0 ? "th" : "td", "", cell)));
        table.append(tr);
      }
      panel.append(el("p", "lede", "Read only · first 1,000 rows / 100 columns"), table);
      if (tab.data.cut) panel.append(el("p", "lede", "More rows available in the downloaded file."));
    } else {
      const md = /\.(md|markdown)$/i.test(tab.data.name);
      const body = el("div", md && !tab.source ? "say preview-markdown" : "preview-source");
      if (md && !tab.source) {
        body.innerHTML = markdown(tab.data.text);
        bindReplyImages(body);
      } else body.innerHTML = codeBlock(tab.data.text, tab.data.name.split(".").pop());
      panel.append(el("p", "lede", `Read only · ${fileSize(tab.data.size)}`), body);
    }
  }
  if (tab.data?.kind === "html" || (tab.data?.kind === "text" && /\.(md|markdown)$/i.test(tab.data.name))) {
    const mode = el("button", "preview-mode", tab.source ? "Rendered" : "Source");
    mode.type = "button";
    const language = tab.data.kind === "html" ? "HTML" : "Markdown";
    mode.setAttribute("aria-label", tab.source ? `Show rendered ${language}` : `Show ${language} source`);
    mode.addEventListener("click", () => {
      savePreviewScroll();
      tab.source = !tab.source;
      tab.panel?.remove();
      tab.panel = null;
      drawFilePreview();
    });
    tools.prepend(mode);
  }
  // Inactive documents stay mounted: detaching a PDF iframe loses its page, selection and zoom.
  const host = $("drawer-body").querySelector(".preview-content") || el("div", "preview-content");
  for (const t of fileTabs) {
    if (!t.panel || t.sid !== tab.sid) { t.panel?.remove(); continue; }
    if (t.panel.parentNode !== host) host.append(t.panel);
    t.panel.hidden = t !== tab;
  }
  openDrawer("files", "File preview", [tabs], [toolbar, host]);
  tab.panel.scrollTop = tab.scroll;
  $("drawer-body").dataset.previewKey = previewKey;
  const selectedTab = tabs.querySelector('[aria-selected="true"]');
  if (focusTabs) selectedTab?.focus({ preventScroll: true });
  selectedTab?.scrollIntoView({ block: "nearest", inline: "nearest" });
}

// The line a search found, cut so the match is in view however long the line, and the match marked. *before* is
// how much leads up to the match: less in the narrow sidebar than in Go anywhere.
function hitLine(line, q, before = 24) {
  let at = q ? line.toLowerCase().indexOf(q) : -1;
  if (at > before) { line = "…" + line.slice(at - before); at = before + 1; }
  const node = el("span", "line");
  if (at < 0) { node.textContent = line; return node; }
  node.append(line.slice(0, at), el("mark", "", line.slice(at, at + q.length)), line.slice(at + q.length));
  return node;
}

function commandPalette() {
  closeMenus();
  openDialog((box, done) => {
    box.setAttribute("aria-label", "Quick switcher");
    box.append(el("h2", "", "Go anywhere"));
    const search = el("input", "palette-search");
    search.type = "search";
    search.placeholder = "Search sessions, projects and actions…";
    search.setAttribute("aria-label", search.placeholder);
    search.setAttribute("role", "combobox");
    search.setAttribute("aria-expanded", "true");
    search.setAttribute("aria-autocomplete", "list");
    search.setAttribute("aria-controls", "palette-results");
    search.autocomplete = "off";
    const results = el("div", "palette-results");
    results.id = "palette-results";
    results.setAttribute("role", "listbox");
    results.setAttribute("aria-label", "Quick switcher results");
    const status = el("p", "lede");
    status.setAttribute("role", "status");
    let choices = [], at = 0, generation = 0, timer;
    let pressing = false, redraw = false, pendingFound = null;
    results.addEventListener("pointerdown", () => { pressing = true; });
    const release = () => {
      pressing = false;
      // Preserve the pressed row until its click fires, even if a search finishes between down and up.
      setTimeout(() => {
        if (redraw && box.open && search.isConnected) draw(pendingFound);
        redraw = false; pendingFound = null;
      });
    };
    box.addEventListener("pointerup", release);
    box.addEventListener("pointercancel", release);
    const run = (item) => { done(null); item.run(); };
    const mark = () => {
      results.querySelectorAll('[role="option"]').forEach((row, i) => {
        row.classList.toggle("on", i === at);
        row.setAttribute("aria-selected", String(i === at));
        if (i === at) {
          search.setAttribute("aria-activedescendant", row.id);
          row.scrollIntoView({ block: "nearest" });
        }
      });
      if (!choices.length) search.removeAttribute("aria-activedescendant");
    };
    const draw = (found = null) => {
      if (pressing) { redraw = true; pendingFound = found; return; }
      const q = search.value.trim().toLowerCase();
      const matches = (text) => text.toLowerCase().includes(q);
      const projects = view.overview?.projects || [];
      const sessions = found ? found.hits : sessionGroups(view.overview).flatMap((p) => p.sessions || [])
        .sort((a, b) => (b.updated || 0) - (a.updated || 0));
      const groups = [
        ["Sessions", sessions.filter((s) => found || matches(s.title || "")).slice(0, 40).map((s) => ({
          label: s.title || "(no title)", detail: s.project || "No project", line: found ? s.line : "",
          run: () => guard(openSession)(s.id),
        }))],
        ["Projects", (found ? found.projects : projects.filter((p) => matches(p.name))).filter((p) => !p.missing)
          .slice(0, 20).map((p) => ({ label: p.name, detail: short(p.path), run: () => guard(openFolder)(p.path) }))],
        ["Actions", [
          ...(matches("Filter sessions") ? [{ label: "Filter sessions", detail: "Search in the sidebar",
            run: filterSessions }] : []),
          ...(view.overview?.no_project?.archived && matches("Archived conversations")
            ? [{ label: "Archived conversations", detail: String(view.overview.no_project.archived),
              run: () => showArchived(view.overview.no_project) }] : []),
          ...(matches("New conversation Start without a project") ? [{ label: "New conversation",
            detail: "Start without a project", run: () => newConversation() }] : []),
          ...(window.freehandWorkbench?.actions() || []).filter((a) => matches(a.label + " " + a.detail)),
          ...COMMANDS.filter(([name, desc]) => matches(name + " " + desc)).map(([name, detail]) => ({
            label: name, detail, hint: name === "/new" ? `${MOD}N` : "", run: () => runCommand(name),
          })),
        ]],
      ];
      choices = [];
      results.replaceChildren();
      for (const [title, items] of groups) {
        if (!items.length) continue;
        results.append(el("h3", "model-heading", title));
        for (const item of items) {
          const i = choices.length;
          choices.push(item);
          const button = el("button", "palette-option");
          button.type = "button";
          button.tabIndex = -1;
          button.id = `palette-option-${i}`;
          button.setAttribute("role", "option");
          // a row's own shortcut is always shown; the Enter mark only on the row Enter would open
          const name = el("span", "name", item.label);
          // found in the conversation, not the title: the line it is in tells two sessions with like titles apart
          const main = item.line ? el("span", "main") : name;
          if (item.line) { button.classList.add("hit"); main.append(name, hitLine(item.line, q)); }
          button.append(main, el("small", "", item.detail), el("kbd", item.hint ? "" : "enter", item.hint || "↵"));
          button.addEventListener("click", () => run(item));
          button.addEventListener("pointermove", () => { at = i; mark(); });
          results.append(button);
        }
      }
      at = 0;
      status.textContent = choices.length ? "↑ ↓ to choose · Enter to open · Esc to close" : "No matches";
      mark();
    };
    search.addEventListener("input", () => {
      const mine = ++generation, q = search.value.trim();
      clearTimeout(timer);
      draw();
      if (!q) return;
      status.textContent = "Searching conversations…";
      timer = setTimeout(async () => {
        try {
          const found = await api(withCwd(`/api/search?q=${encodeURIComponent(q)}`));
          if (mine === generation && box.open && search.isConnected) draw(found);
        } catch (err) { if (mine === generation && search.isConnected) status.textContent = err.message; }
      }, 160);
    });
    search.addEventListener("keydown", (event) => {
      if (event.isComposing) return;
      if (["ArrowDown", "ArrowUp"].includes(event.key)) {
        event.preventDefault();
        at = (at + (event.key === "ArrowDown" ? 1 : choices.length - 1)) % Math.max(1, choices.length);
        mark();
      } else if (event.key === "Enter") { event.preventDefault(); if (choices[at]) run(choices[at]); }
      else if (event.key === "Escape") { event.preventDefault(); done(null); }
    });
    box.append(search, results, status);
    draw();
    setTimeout(() => search.focus());
  }, "palette");
}

function initPanelResize() {
  for (const [id, prop, min, max, direction] of [
    ["side", "--sidebar-width", 210, 420, 1], ["drawer", "--drawer-width", 340, 900, -1],
  ]) {
    const panel = $(id), handle = el("div", `resize-handle resize-${id}`);
    handle.tabIndex = 0;
    handle.setAttribute("role", "separator");
    handle.setAttribute("aria-label", `Resize ${id === "side" ? "sessions sidebar" : "details panel"}`);
    handle.setAttribute("aria-orientation", "vertical");
    const set = (size, save = true) => {
      const reading = readingPosition();
      const limit = id === "drawer" ? Math.min(max, innerWidth - 350) : max;
      size = Math.round(Math.max(min, Math.min(limit, size)));
      $("app").style.setProperty(prop, `${size}px`);
      handle.setAttribute("aria-valuemin", String(min));
      handle.setAttribute("aria-valuemax", String(Math.max(min, limit)));
      handle.setAttribute("aria-valuenow", String(size));
      if (save) keep(`freehand.${id}Width`, size);
      restoreReading(reading);
    };
    const stored = recall(`freehand.${id}Width`, null);
    if (typeof stored === "number") set(stored, false);
    else {
      handle.setAttribute("aria-valuemin", String(min));
      handle.setAttribute("aria-valuemax", String(max));
      handle.setAttribute("aria-valuenow", String(id === "side" ? 264 : 500));
    }
    handle.addEventListener("pointerdown", (event) => {
      if (event.button !== 0) return;
      event.preventDefault();
      const start = event.clientX, width = panel.getBoundingClientRect().width;
      handle.setPointerCapture(event.pointerId);
      document.body.classList.add("resizing");
      const move = (e) => set(width + direction * (e.clientX - start));
      const end = () => {
        document.body.classList.remove("resizing");
        handle.removeEventListener("pointermove", move);
        handle.removeEventListener("lostpointercapture", end);
      };
      handle.addEventListener("pointermove", move);
      handle.addEventListener("lostpointercapture", end);
    });
    handle.addEventListener("keydown", (event) => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      event.preventDefault();
      set(event.key === "Home" ? min : event.key === "End" ? max
        : panel.getBoundingClientRect().width + (event.key === "ArrowLeft" ? -20 : 20) * direction);
    });
    handle.addEventListener("dblclick", () => {
      const reading = readingPosition();
      $("app").style.removeProperty(prop);
      keep(`freehand.${id}Width`, null);
      handle.setAttribute("aria-valuenow", String(Math.round(panel.getBoundingClientRect().width)));
      restoreReading(reading);
    });
    panel.append(handle);
  }
  let reading = null;
  $("latest").addEventListener("click", () => {
    if (fromBottom() < 2 || matchMedia("(prefers-reduced-motion: reduce)").matches) {
      // * At the clamped bottom no scroll event refreshes the anchor for the next resize.
      toBottom();
      reading = readingPosition();
      return;
    }
    composerClamp = null;
    view.stuck = true;
    view.unseenContent = false;
    lastScrollTop = log.scrollTop;
    log.scrollTo({ top: log.scrollHeight, behavior: "smooth" });
  });
  log.addEventListener("scroll", () => { reading = readingPosition(); }, { passive: true });
  log.addEventListener("load", () => restoreReading(reading), true);
  log.addEventListener("click", (event) => {
    const summary = event.target.closest("summary");
    if (summary) {
      const before = readingPosition(), fold = summary.parentElement;
      requestAnimationFrame(() => {
        restoreReading(before); reading = readingPosition();
        if (fold.open) {                              // only what the person opened: live work is never animated
          fold.classList.add("unfolding");
          setTimeout(() => fold.classList.remove("unfolding"), 260);
        }
      });
    }
  }, true);
  const resized = new ResizeObserver(() => { restoreReading(reading); reading = readingPosition(); });
  resized.observe(log);
}

// ---- state: the header, the composer's bar ------------------------------------------------------------------------
// One button: send; while the model works and the input is empty, stop. With something typed it sends that to the
// model as it works (steering it where the service can, else for its next step).
function drawSendButton() {
  const busy = Boolean(view.state && view.state.busy);
  const stopping = Boolean(busy && view.state && view.state.stopping);
  const typed = Boolean($("input").value.trim() || view.images.length || view.files.length
                        || pendingAttachments().length);
  const stop = busy && !typed;
  const send = $("send");
  send.hidden = Boolean(view.composerCollapsed && !stop);
  send.disabled = send.hidden || Boolean(view.loadingSession) || (stop && stopping)
    || Boolean(pendingAttachments().length);
  send.classList.toggle("stopping", stop && stopping);
  send.classList.toggle("empty", !busy && !typed);
  if (send.classList.contains("stop") !== stop || !send.firstChild) {
    send.classList.toggle("stop", stop);
    send.replaceChildren(icon(stop ? "stop" : "send"));
  }
  send.title = stop ? (stopping ? "Stopping…" : "Stop (Esc)")
    : busy ? "Steer (Enter)"
      : view.state && view.state.elsewhere ? "The model works on this session elsewhere; send once it is done"
        : "Send (Enter)";
  send.setAttribute("aria-label", stop ? (stopping ? "Stopping…" : "Stop") : "Send");
}
function drawStopping() {
  // State refreshes must use the same label path as tool events, not overwrite a model-provided description.
  tick();
  drawSendButton();
  hint();
}
function setStopping(on) {
  if (!view.state) return;
  view.state = { ...view.state, stopping: Boolean(on && view.state.busy) };
  drawStopping();
  drawKeepAlive();
}
function setState(state) {
  const previous = view.state;
  view.state = state;
  drawTryAgain();
  for (const job of state?.background_jobs || []) updateJob(job);
  // * Switching an open conversation must not start a request to its new service.
  if (syncModels() && state && !state.legacy && previous?.id !== state.id) prefetchModels();
  $("legacy-session").hidden = !state?.legacy;
  $("composer").hidden = Boolean(state?.legacy);
  if (state?.legacy) $("legacy-session").querySelector("span").textContent = state.legacy;
  syncWaiting(state);
  queueMicrotask(() => dispatchEvent(new Event("freehand-state")));   // workspace tools follow the current session
  const busy = atWork(state);
  if (!$("title").isContentEditable) {                // being renamed: what the person types stays
    $("title").textContent = state?.title || (document.documentElement.lang === "zh-CN" ? "新建会话" : "New conversation");
  }
  $("title").classList.toggle("archived", Boolean(state && state.archived));
  drawTitle();
  drawStopping();
  // how long the turn has run, from when it started (the server knows; a page opened mid-turn does not)
  if (busy && state.since) view.turnStart = state.since * 1000;
  setWorking(busy);
  $("composer").classList.toggle("busy", busy);
  $("crumb").textContent = state ? (state.project === null ? "No project" : baseName(state.project || state.cwd)) : "";
  $("crumb").title = state?.cwd || "";
  drawModel(state && previous && state.id === previous.id && state.models_scope !== previous.models_scope);
  $("more").disabled = !state;
  if (state) $("new").removeAttribute("aria-current"); else $("new").setAttribute("aria-current", "page");
  if (!state) setChanges(null);
  drawTodos();
  drawUsage();
  drawKeepAlive();
}

// The tab's title: the session's, after a mark while a session works (● ) or one finished unseen (✓ ).
function drawTitle() {
  const st = view.state;
  const rows = activityRows();
  const looking = (id) => id === view.session && !document.hidden;
  // the open session by its live state: its row is only as fresh as the last overview
  const busy = atWork(st) || rows.some((r) => r.background_active || (r.busy && r.id !== view.session));
  const unseen = rows.some((r) => !r.busy && r.id in seen && r.updated > seen[r.id] + 1 && !looking(r.id));
  document.title = (busy ? "● " : unseen ? "✓ " : "") + (st && st.title ? `${st.title} · Freehand` : "Freehand");
}

// The model and the effort of this session. Before there is one: those a session started here would get, or those
// chosen for it (kept here, and set once the first message makes the session).
// A model's name as people say it: "claude-opus-5-5" is Claude Opus 5.5, a gateway's prefix ("acme-dev-anthropic-")
// and a date suffix dropped. The full name stays in the chip's tooltip and in the picker.
function modelLabel(id) {
  let name = String(id || "").split("/").pop();
  if (/^o\d/i.test(name)) return name;                                   // o3, o4-mini: their own spelling
  const family = name.match(/(claude|gpt|gemini|deepseek|qwen|kimi|grok|llama|mistral|glm|o\d)(?=[-.\d]|$)/i);
  if (family) name = name.slice(family.index);
  name = name.replace(/-(\d{8}|\d{4}-\d{2}-\d{2}|latest|preview)$/i, "");
  const words = name.split("-").filter(Boolean);
  const out = [];
  for (const word of words) {
    const prev = out[out.length - 1];
    if (/^\d{1,2}$/.test(word) && prev && /(^|\D)\d{1,2}$/.test(prev) && !/^gpt$/i.test(prev)) {
      out[out.length - 1] += "." + word;                                   // opus-4-1 is 4.1, k2-0905 a date
    } else out.push(word);
  }
  const brand = { gpt: "GPT", glm: "GLM", deepseek: "DeepSeek", qwen: "Qwen" };
  const label = out.map((w, i) => i === 0 && /^o\d/i.test(w) ? w.toLowerCase()
    : i === 0 && brand[w.toLowerCase()] ? brand[w.toLowerCase()]
    : /^gpt$/i.test(out[i - 1] || "") && /^\d/.test(w) ? w : w.charAt(0).toUpperCase() + w.slice(1)).join(" ")
    .replace(/^GPT (\d)/, "GPT-$1");
  return label || String(id || "");
}

// where a model's name comes from, when a gateway puts its own word before it: "acme" for
// acme-gpt-6.1-sol. Two services offering a model of one name are told apart by it.
function modelSource(id) {
  const name = String(id || "").split("/").pop();
  const family = name.match(/(claude|gpt|gemini|deepseek|qwen|kimi|grok|llama|mistral|glm|o\d)(?=[-.\d]|$)/i);
  const prefix = family ? name.slice(0, family.index).replace(/[-_.]+$/, "") : "";
  return prefix.split(/[-_.]/)[0] || (id.includes("/") ? id.split("/")[0] : "");
}

// A model's brand icon before its name: Claude's spark, OpenAI's mark. The server works out which (modelicons.py,
// from public catalogs, not a list here); names are asked for in one batch and kept for the page's life.
const modelIcons = new Map();                         // name -> icon ("" for none), once answered
const iconsWanted = new Set(), iconWaiters = new Set();
let iconsAsking = false;
function wantIcons(names, redraw) {
  names.forEach((n) => { if (n && !modelIcons.has(n)) iconsWanted.add(n); });
  if (!iconsWanted.size) return;
  if (redraw) iconWaiters.add(redraw);
  if (iconsAsking) return;
  iconsAsking = true;
  queueMicrotask(async () => {
    const asked = [...iconsWanted];
    iconsWanted.clear();
    const data = await api("/api/model-icons", { models: asked }).catch(() => ({}));
    asked.forEach((n) => modelIcons.set(n, (data.icons && data.icons[n]) || ""));
    iconsAsking = false;
    const waiting = [...iconWaiters];
    iconWaiters.clear();
    waiting.forEach((f) => f());
    wantIcons([]);                                    // what was asked for meanwhile
  });
}

function modelLogo(name, redraw) {
  if (!modelIcons.has(name)) { wantIcons([name], redraw); return null; }
  const slug = modelIcons.get(name);
  if (!slug) return null;
  // a one-colour mark takes the text's colour (light and dark themes); a coloured one keeps its own
  const logo = el("span", slug.endsWith("-color") ? "model-logo" : "model-logo mono");
  logo.style.setProperty("--logo", `url("/api/model-icons/${encodeURIComponent(slug)}.svg")`);
  logo.setAttribute("aria-hidden", "true");
  return logo;
}

function modelName(name, text) {
  const span = el("span", "name");
  const logo = name ? modelLogo(name, () => { if (span.isConnected) span.prepend(modelLogo(name) || ""); }) : null;
  if (logo) span.append(logo);
  span.append(text);
  return span;
}

// The service beside Settings. Where it reports what is left of a plan (/api/workbench/limits), a ring shows its
// shortest limit and hovering lists them all; a service that reports nothing is a name only.
const serviceLimits = { name: null, item: null, items: [], at: 0, asking: false, drawn: "" };
function limitName(w) {
  return w.minutes >= 10080 ? "Weekly limit" : w.minutes >= 1440 ? `${Math.round(w.minutes / 1440)}-day limit`
    : w.minutes ? `${Math.round(w.minutes / 60)}h limit` : "Limit";
}
function resetsIn(t) {
  const mins = Math.max(0, Math.round((t * 1000 - Date.now()) / 60000)), d = Math.floor(mins / 1440);
  const h = Math.floor(mins % 1440 / 60), m = mins % 60;
  return `Resets in ${d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : `${m}m`}`;
}
function paintService() {
  const name = serviceLimits.name, item = serviceLimits.item, node = $("service"), card = $("service-card");
  const windows = item && item.state === "ok" ? item.windows : [];
  const left = (w) => Math.round(100 - w.used_percent);
  const ring = (n) => {
    const mark = el("span", "quota-ring" + (n <= 10 ? " low" : ""));
    mark.style.setProperty("--left", String(n));
    return mark;
  };
  // the button is rebuilt only when what it shows changed: one rebuilt under the pointer loses the click in progress
  const drawn = JSON.stringify([name, windows.map(left)]);
  if (drawn !== serviceLimits.drawn) {
    serviceLimits.drawn = drawn;
    $("service-wrap").hidden = !name;
    node.replaceChildren(el("span", "name", name || ""));
    node.title = windows.length ? "" : "The service this conversation uses";
    // the shortest window is the one a long task runs into first: of five hours and a week, the five hours
    const first = [...windows].sort((a, b) => (a.minutes || Infinity) - (b.minutes || Infinity))[0];
    if (first) node.prepend(ring(left(first)));
  }
  card.hidden = !windows.length;
  if (!windows.length) return;
  card.replaceChildren(el("b", "", item.plan ? `${name} · ${item.plan}` : name));
  for (const w of windows) {
    const row = el("span", "row");
    row.append(ring(left(w)), el("span", "what", limitName(w)), el("span", "left", `${left(w)}% left`));
    card.append(row);
    if (w.resets_at) card.append(el("span", "when", resetsIn(w.resets_at)));
  }
}
async function drawService(name, fresh = false, cachedOnly = false) {
  const changed = name !== serviceLimits.name;
  if (changed) {
    const item = serviceLimits.items.find((entry) => entry.service === name) || null;
    Object.assign(serviceLimits, { name, item, at: 0 });
  }
  paintService();
  // * A route pick uses the last quota report. Hover or focus can refresh it independently.
  if (cachedOnly) return;
  if (!name || serviceLimits.asking || !(changed || (fresh && Date.now() - serviceLimits.at > 60000))) return;
  serviceLimits.asking = true;
  try {
    const found = await api("/api/workbench/limits");
    if (name !== serviceLimits.name) return;
    serviceLimits.items = found.items || [];
    serviceLimits.item = serviceLimits.items.find((item) => item.service === name) || null;
    serviceLimits.at = Date.now();
    paintService();
  } catch { /* the name stays; a ring that cannot be read is not drawn */ } finally { serviceLimits.asking = false; }
}

function drawModel(switched = false) {
  const from = view.state || (view.overview && view.overview.ready ? view.overview : {});
  const chip = $("model");
  // what was chosen while the model works shows as what the next message gets
  const next = (view.state ? view.state.pending : view.next) || {};
  const model = next.model || from.model || "", effort = next.reasoning_effort || from.reasoning_effort;
  chip.replaceChildren(modelName(model, modelLabel(model)));
  const offered = effortsFor(model);
  if (effort && offered.length) chip.append(el("span", "effort", effortName(effort, offered)));
  chip.title = [model, !(next.model || next.reasoning_effort) ? "Model and reasoning effort"
    : view.state ? "Set when the model is done, for your next message" : "For the session your message starts",
  view.state?.account || ""].filter(Boolean).join("\n");
  chip.append(icon("down"));
  // whose plan or key the open conversation uses (or a new one would), beside Settings where it is changed
  drawService(from.service || "", false, switched);
  chip.hidden = !from.model;
}

function hint() {
  const busy = view.state && view.state.busy;
  const stopping = busy && view.state && view.state.stopping;
  const left = stopping ? "Stopping…"
    : busy ? (view.state && view.state.steer ? `Enter steers · ${MOD}Enter queues · Esc stops`
      : `Enter sends for the next step · ${MOD}Enter queues · Esc stops`)
    : view.state && view.state.elsewhere ? "Working in another Freehand window or terminal: followed here as it goes"
      : `Enter sends · ${MOD}Enter queues · Shift+Enter new line`;
  $("composer-shortcuts").textContent = left;
}

function drawTodos() {
  const box = $("todo-progress");
  const todos = view.state?.todos || [];
  box.replaceChildren();
  box.hidden = !todos.length && !view.state?.todos_error;
  if (box.hidden) return;
  if (view.state.todos_error) {
    box.append(el("span", "todo-warning", "Could not read the task plan. Check todos.json."));
    return;
  }
  const done = todos.filter((item) => item.status === "completed").length;
  const blocked = todos.filter((item) => item.status === "blocked").length;
  const current = todos.find((item) => item.status === "in_progress");
  const line = el("div", "todo-line");
  const meter = el("progress");
  meter.max = todos.length;
  meter.value = done;
  meter.setAttribute("aria-label", "Completed tasks");
  line.append(meter, el("span", "", `${done}/${todos.length} completed`));
  if (blocked) line.append(el("span", "todo-warning", `${blocked} blocked`));
  if (current) {
    const title = el("bdi", "todo-current raw", current.title);
    title.title = current.title;
    line.append(title);
  }
  box.append(line);
  if (view.state.todos_preserved) box.append(el("div", "", "The rewind kept this task plan."));
}

function drawCompacted(state, label) {
  const meter = $("session-compaction");
  const value = $("session-compacted");
  const saved = state.compacted_tokens || 0;
  const count = state.compacted_checkpoints || 0;
  if (!count) {
    value.textContent = saved ? `≈${saved.toLocaleString()}` : "0";
    meter.title = label("Estimated tokens freed by summaries and context edits this session");
    return;
  }
  const number = (n) => n.toLocaleString(document.documentElement.lang);
  const checkpoints = (n, items) => {
    const name = `${number(n)} checkpoint${n === 1 ? "" : "s"}`;
    return label(items == null ? name : `${name} (${number(items)} item${items === 1 ? "" : "s"})`);
  };
  const missing = state.compacted_unestimated_checkpoints;
  const missingItems = state.compacted_unestimated_items;
  const measured = count - missing;
  // * A cut can round to zero tokens, for example when it only removes unsent reasoning.
  const showEstimate = saved > 0 || (measured > 0 && missing > 0);
  value.textContent = showEstimate ? `≈${tokens(saved)}${missing ? ` + ${checkpoints(missing)}` : ""}`
    : `· ${checkpoints(count, state.compacted_items)}`;
  const lines = [];
  if (saved || measured) lines.push(`${label("Estimated tokens freed this session")} · ${number(saved)}`);
  if (measured) {
    const included = checkpoints(measured, state.compacted_items - missingItems);
    lines.push(`${included} · ${label("Included in the estimate")}`);
  }
  if (missing) lines.push(`${checkpoints(missing, missingItems)} · ${label("No token estimate recorded")}`);
  meter.title = lines.join("\n");
}

function drawUsage() {
  const state = view.state;
  $("session-usage").hidden = !state;
  if (!state) return;
  const context = $("session-context");
  const used = state.context_tokens;
  context.textContent = state.context_window ? `${tokens(used)} / ${tokens(state.context_window)}`
    : used ? tokens(used) : "—";
  context.title = state.context_share == null ? "" : `${Math.round(state.context_share * 100)}%`;
  const label = (text) => window.freehandTranslate?.(text) ?? text;
  drawCompacted(state, label);
  $("run-cost").textContent = state.run_cost || "—";
  const team = state.subagents_count > 0;
  $("session-cost-label").textContent = label(team ? "Root cost" : "Session cost");
  $("session-cost").textContent = label((team && state.root_cost_text) || state.cost || "—");
  const delegates = $("session-subagents");
  delegates.hidden = !team;
  delegates.title = state.subagents_text || "";
  $("subagents-label").textContent = team && state.subagents_cost_text
    ? label(`Subagents (${state.subagents_count})`) : "";
  $("subagents-cost").textContent = team ? label(state.subagents_cost_text || state.subagents_text || "—") : "";
  $("session-team").hidden = !team || !state.team_cost_text;
  $("team-label").textContent = team ? label("Team total") : "";
  $("team-cost").textContent = team ? label(state.team_cost_text || "") : "";
}

const keepAliveMoney = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
const keepAliveReasons = {
  output_cap_unsupported: "This route does not accept an output token cap.",
  custom_request_unsupported: "This route uses request fields that Keep-Alive cannot safely replay.",
  cache_miss: "Keep-Alive stopped after a cache miss.", cost_limit: "Keep-Alive reached its cost limit.",
  duration_limit: "Keep-Alive reached its duration limit.", ping_limit: "Keep-Alive reached its ping limit.",
  credential_changed: "Keep-Alive stopped because the API key changed or is unavailable.",
  transport_error: "Keep-Alive request failed.", usage_unavailable: "The provider did not report token usage.",
};
let keepAliveAt = 0, keepAliveSnapshot = null;
const keepAlivePending = new Set();
const warmTurn = (state) => state?.arm_turn || state?.turn;
let warmReminder = null;

function silenceWarmReminder() {
  if (!warmReminder) return;
  clearInterval(warmReminder.timer);
  warmReminder.events?.abort();
  warmReminder.audio?.close();
  warmReminder = null;
}

function prepareWarmReminder(turn) {
  if (!desktop || view.notify !== "system" || !window.AudioContext) return;
  // * The arm click supplies the user gesture required for playback after the run finishes.
  try {
    const audio = new AudioContext();
    warmReminder = { turn, audio };
    void audio.resume().catch(() => {
      if (warmReminder?.audio === audio) silenceWarmReminder();
    });
  } catch {
    // * An unavailable audio device must not break the warming controls.
    silenceWarmReminder();
  }
}

function remindWhileWarm(state) {
  if (!warmReminder) return;
  if (state?.arm_turn === warmReminder.turn && (state.armed || keepAlivePending.has(state.arm_turn))) return;
  if (!state?.active || state.turn !== warmReminder.turn || view.notify !== "system") {
    silenceWarmReminder();
    return;
  }
  if (warmReminder.timer) return;
  warmReminder.events = new AbortController();
  for (const event of ["focus", "pointerdown", "pointermove", "keydown", "wheel"]) {
    window.addEventListener(event, silenceWarmReminder, { passive: true, signal: warmReminder.events.signal });
  }
  warmReminder.timer = setInterval(() => {
    if (view.notify !== "system") return silenceWarmReminder();
    const { audio } = warmReminder;
    if (audio.state !== "running") return;
    const note = audio.createOscillator(), volume = audio.createGain();
    note.frequency.value = 660;
    volume.gain.setValueAtTime(0.04, audio.currentTime);
    volume.gain.exponentialRampToValueAtTime(0.0001, audio.currentTime + 0.35);
    note.connect(volume).connect(audio.destination);
    note.start();
    note.stop(audio.currentTime + 0.35);
  }, 20000);
}

function keepAliveSpend(state) {
  if (state.cost_usd == null) return state.pings ? "Unknown" : "$0.00";
  return keepAliveMoney.format(state.cost_usd) + (state.unknown_pings ? " + ?" : "");
}

function tickKeepAlive() {
  const box = $("keepalive-status");
  const state = view.state?.keepalive;
  if (!box || !state) return;
  const left = (value) => Math.max(0, value - (Date.now() - keepAliveAt) / 1000);
  const clock = box.querySelector(".keepalive-countdown");
  if (clock) {
    const time = clock.querySelector("time");
    const label = state.auto_stop_in_s == null ? state.expires_in_s : state.auto_stop_in_s;
    const value = duration(left(label));
    if (time.textContent !== value) time.textContent = value;
    const tooltip = `Expires in ${duration(left(state.expires_in_s))}`;
    if (clock.title !== tooltip) clock.title = tooltip;
  }
  const warm = box.querySelector(".keepalive-start");
  if (warm) {
    warm.hidden = left(Math.min(state.start_window_s ?? state.expires_in_s, state.auto_stop_in_s ?? Infinity)) <= 0;
    const repeat = box.querySelector(".keepalive-repeat");
    if (repeat && !state.repeat) repeat.hidden = warm.hidden;
  }
}

function drawKeepAlive() {
  const usage = $("session-usage");
  let box = $("keepalive-status");
  const state = view.state?.keepalive;
  remindWhileWarm(state);
  if (keepAliveSnapshot !== state) {
    keepAliveSnapshot = state;
    keepAliveAt = Date.now();
  }
  if (!state) { box?.remove(); return; }
  const id = view.session;
  const status = state.armed ? "armed" : state.mode === "idle" && state.active ? "active" : null;
  if (warmRows.get(id) !== status) {
    // * A poll started before this event could undo it just after navigation.
    warmingRequest = null;
    warmRows.set(id, status);
    for (const row of $("sessions").querySelectorAll(".row[data-session]")) {
      if (row.dataset.session === id) markWarming(row, status);
    }
  }
  if (!box) {
    box = el("div", "keepalive-status");
    box.id = "keepalive-status";
    usage.prepend(box);
  }
  const working = atWork(view.state);
  const idle = !working && state.mode === "idle" && state.turn;
  const nodes = [];
  const turn = warmTurn(state);
  const requestKey = turn || state.repeat_id;
  const action = (label, operation, name = operation) => {
    const button = el("button", `keepalive-action keepalive-${name}`, label);
    button.type = "button";
    if (operation === "start") button.title = "Warming continues in the background. Pings may incur charges.";
    button.disabled = keepAlivePending.has(requestKey);
    button.addEventListener("click", async () => {
      if (view.session !== id || keepAlivePending.has(requestKey)) return;
      if (operation !== "once") {
        silenceWarmReminder();
        if (state.arm_turn && operation !== "stop") prepareWarmReminder(turn);
      }
      keepAlivePending.add(requestKey);
      for (const control of box.querySelectorAll("button")) control.disabled = true;
      try {
        const result = await api(at("keepalive"), {
          turn: operation === "once" ? state.repeat_id : turn, action: operation,
        });
        if (view.session !== id) refreshWarming();
        else if (view.state?.keepalive === state) {
          view.state = { ...view.state, keepalive: result.keepalive };
        }
      } catch (error) {
        if (warmReminder?.turn === turn) silenceWarmReminder();
        if (view.session === id) notice(keepAliveReasons[error.code?.replace(/^keepalive_/, "")] || error.message);
      } finally {
        keepAlivePending.delete(requestKey);
        if (view.session === id) drawKeepAlive();
      }
    });
    return button;
  };
  const toolWarming = working && state.mode === "tools" && state.active && (state.pings || state.in_flight);
  if ((idle && state.active) || toolWarming) {
    const badge = el("span", "keepalive-badge");
    badge.append(el("span", "", idle ? "Warm" : "Tool cache warming"), " · ",
      el("span", "", `${state.pings} pings`), " · ", el("span", "", keepAliveSpend(state)));
    const countdown = el("span", "keepalive-countdown");
    countdown.append(" · ", el("span", "", state.auto_stop_in_s == null ? "Expires in" : "Auto-stop in"), " ",
      el("time", ""));
    badge.append(countdown);
    nodes.push(badge);
    if (idle) nodes.push(action("Stop warming", "stop"));
  } else if (idle && state.eligible) nodes.push(action("Keep warm", "start"));
  else if ((idle || working && state.mode === "tools") && keepAliveReasons[state.reason]) {
    nodes.push(el("span", "keepalive-detail", keepAliveReasons[state.reason]));
  }
  if (view.state.busy && !view.state.stopping && state.arm_turn) {
    nodes.push(state.armed ? action("Cancel warm-up", "stop", "disarm")
      : action("Keep warm after run", "start", "arm"));
  }
  if (state.repeat || nodes.some((node) => node.tagName === "BUTTON")) {
    const repeat = action("∞", state.repeat ? "once" : "repeat", "repeat");
    repeat.setAttribute("aria-pressed", String(Boolean(state.repeat)));
    repeat.setAttribute("aria-label", "Keep warm after every eligible reply");
    repeat.title = state.repeat ? "Turn off repeat without stopping this warm-up."
      : "Warm after every eligible reply in this chat. Background pings may incur charges.";
    nodes.push(repeat);
  }
  if (state.totals?.pings) {
    const total = el("span", "keepalive-detail", `Keep-Alive ${keepAliveSpend(state.totals)}`);
    const discount = state.totals.cache_discount_usd;
    total.title = `${state.totals.pings} pings` + (discount == null ? ""
      : ` · Estimated cache-read discount on pings ${keepAliveMoney.format(discount)}`);
    nodes.push(total);
  }
  if (state.profile_warning === "inherited_route_ttl") {
    nodes.push(el("span", "keepalive-detail",
      `Keep-Alive uses a manual TTL (${state.profile_ttl_s}s) saved for another route of this model.`));
  } else if (state.profile_warning === "ambiguous_route_ttl") {
    const candidates = (state.profile_ttl_candidates || []).map((v) => `${v}s`).join(", ");
    nodes.push(el("span", "keepalive-detail",
      `Saved routes for this model have different manual TTLs (${candidates}); set a TTL for this route.`));
  } else if (state.profile_warning === "other_route_profile") {
    nodes.push(el("span", "keepalive-detail",
      "This route has no TTL profile; another route profile exists for this model."));
  }
  box.replaceChildren(...nodes);
  tickKeepAlive();
}

window.addEventListener("pagehide", silenceWarmReminder);

// ---- the sidebar --------------------------------------------------------------------------------------------------
// Projects past the first few dozen, and the sessions of a project past its first few dozen, are asked for when the
// person asks to see them ("Show more"): the list is complete, and what is polled stays small.
async function loadOverview(cwd, current = () => true, signal, onApplied = null) {
  const explicit = cwd !== undefined;
  if (!explicit && loadOverview.navPromise) {
    // * A refresh needs the confirmed folder, even when another navigation supersedes this one.
    if (!loadOverview.queuedPassive) {
      loadOverview.queuedPassive = (async () => {
        while (loadOverview.navPromise) await loadOverview.navPromise;
        loadOverview.queuedPassive = null;
        return loadOverview(undefined);
      })();
    }
    return loadOverview.queuedPassive;
  }
  if (explicit) {
    const myNav = (loadOverview.navSeq = (loadOverview.navSeq || 0) + 1);
    loadOverview.releaseNav?.();
    let releaseNav;
    loadOverview.navPromise = new Promise((resolve) => { releaseNav = resolve; });
    loadOverview.releaseNav = releaseNav;
    try {
      const data = await fetchOverview(cwd, signal);
      if (myNav === loadOverview.navSeq && current()) {
        applyOverview(data);
        onApplied?.();
      }
      return data;
    } finally {
      if (myNav === loadOverview.navSeq) {
        loadOverview.navPromise = null;
        loadOverview.releaseNav = null;
      }
      releaseNav();
    }
  }
  const seenNav = loadOverview.navSeq || 0;
  const req = (loadOverview.passiveReq = (loadOverview.passiveReq || 0) + 1);
  const data = await fetchOverview(view.cwd, signal);
  if (seenNav !== (loadOverview.navSeq || 0) || loadOverview.navPromise
      || req !== loadOverview.passiveReq || !current()) return data;
  applyOverview(data);
  onApplied?.();
  return data;
}

// * Only automatic refreshes share a slot. Actions need their own response, including the model scope.
async function refreshOverview() {
  if (loadOverview.refreshing) {
    loadOverview.refreshAgain = true;
    return;
  }
  loadOverview.refreshing = true;
  try {
    do {
      // * Events during navigation belong to the same pending read of the confirmed folder.
      while (loadOverview.navPromise) await loadOverview.navPromise;
      loadOverview.refreshAgain = false;
      const controller = new AbortController();
      const { signal } = controller;
      let timer;
      try {
        // * Release the slot even if abort is slow to settle. A late snapshot must not trigger notifications.
        const timeout = new Promise((resolve) => {
          timer = setTimeout(() => { controller.abort(); resolve(); }, 45000);
          // * A pending background read alone should not keep a Node event loop alive.
          timer?.unref?.();
        });
        await Promise.race([loadOverview(undefined, () => !signal.aborted, signal), timeout]);
      } catch {
        // * The next event or poll retries a failed background read.
      } finally {
        clearTimeout(timer);
      }
    } while (loadOverview.refreshAgain);
  } finally {
    loadOverview.refreshing = false;
  }
}

function fetchOverview(where, signal) {
  const query = new URLSearchParams();
  if (where === null) query.set("no_project", "1");
  else if (where) query.set("cwd", where);
  if (view.projectsShown) query.set("projects", String(view.projectsShown));
  if (view.unfolded.size) query.set("all", [...view.unfolded].filter((p) => p !== null).join("\n"));
  if (view.unfolded.has(null)) query.set("all_no_project", "1");
  return api("/api/state" + (String(query) ? `?${query}` : ""), undefined, { signal });
}

function applyOverview(data) {
  noticeFinished(data);
  if (view.cwd !== data.cwd) loadCommands(data.cwd);
  view.overview = data;
  if (view.next?.model && view.next.models_scope !== data.models_scope) {
    delete view.next.model;                          // a draft's model belongs to the connection it was picked on
    delete view.next.models_scope;
    keep("next", view.next);
  }
  syncModels();
  const moved = view.cwd !== data.cwd;
  view.cwd = data.cwd;
  if (moved) queueMicrotask(() => dispatchEvent(new Event("freehand-state")));
  if (!view.models) prefetchModels();               // so the model picker opens with its list
  try { localStorage.setItem("freehand.cwd", data.cwd); } catch { /* not kept */ }
  applyTheme(data.theme);
  if (!view.state) drawModel();
  $("about").textContent = "";                        // the version is in Settings, About
  drawSessions();
}

function sessionGroups(data) {
  return [...(data?.no_project ? [data.no_project] : []), ...(data?.projects || [])];
}

const activityRows = () => [
  ...sessionGroups(view.overview).flatMap((g) => g.sessions), ...(view.overview?.pinned || []),
];

// Sessions that worked when the sidebar was last drawn and do not now: finished, here or elsewhere. The open one
// says so itself (its turn_end); the others, with notifications on, through the system.
function noticeFinished(data) {
  const rows = sessionGroups(data).flatMap((p) => p.sessions);
  const busy = new Set(rows.filter((r) => r.busy).map((r) => r.id));
  const before = view.busyIds;
  view.busyIds = busy;
  if (!before) return;
  for (const id of before) {
    const row = rows.find((r) => r.id === id);
    if (!busy.has(id) && row && id !== view.session) ended(id, row.title, "The model is done.", true);
  }
}

// The slash commands that are messages (the person's own, the project's, the skills), for the / menu.
async function loadCommands(cwd = view.cwd) {
  const query = new URLSearchParams(cwd === null ? { no_project: "1" } : { cwd: cwd || "" });
  if (view.session) query.set("session", view.session);
  try {
    view.commands = (await api(`/api/commands?${query}`)).commands || [];
  } catch {
    view.commands = [];
  }
}

const SHOWN = 6;                                      // leave room for both conversations and projects

// Which sessions the person has seen finished, kept in this browser: a session that ends while they are elsewhere
// gets a green dot until they open it. One met for the first time counts as seen as it is.
const seen = (() => { try { return JSON.parse(localStorage.getItem("freehand.seen") || "{}"); } catch { return {}; } })();
function markSeen(id, at) {
  seen[id] = Math.max(seen[id] || 0, at || Date.now() / 1000);
  try { localStorage.setItem("freehand.seen", JSON.stringify(seen)); } catch { /* private mode: in memory only */ }
}

// Undoing "Mark reviewed" in Activity: the time it was seen goes back to what it was (0, never, makes it unread).
function unmarkSeen(id, at) {
  seen[id] = at || 0;
  try { localStorage.setItem("freehand.seen", JSON.stringify(seen)); } catch { /* private mode: in memory only */ }
}

// * Navigation includes jobs that outlive a reply. Turn controls and completion notifications use foreground state.
const rowActive = (s) => Boolean(s.busy || s.background_active);
const backgroundLabel = () => document.documentElement.lang === "zh-CN" ? "后台任务运行中" : "Background job running";

// what sessionRow is about to show: a session met for the first time, or open in sight, counts as seen
const unreadRow = (s) => !rowActive(s) && s.id in seen && s.updated > seen[s.id] + 1
  && !(s.id === view.session && !document.hidden);

// Something left in a session's input, kept in this browser (the server does not know of it)
function hasDraft(id) {
  return Boolean((drafts[id] || "").trim() || draftImages[id]?.length || draftFiles[id]?.length);
}

// Status takes precedence over recency, so a finished or reviewed session cannot split the working ones.
// Within each status, keep pinned sessions first and otherwise retain the server's order.
function orderSessions(sessions) {
  const rank = (s) => rowActive(s) ? 0 : unreadRow(s) ? 1 : hasDraft(s.id) ? 2 : 3;
  return [...sessions].sort((a, b) => rank(a) - rank(b) || Number(Boolean(b.pinned)) - Number(Boolean(a.pinned)));
}

let warmRows = new Map(), warmingRequest = null, warmingLoaded = false;

function markWarming(row, status) {
  const label = status === "armed" ? "Keep warm after run" : status === "active" ? "Warm" : "";
  row.title = [row.dataset.sessionTitle, label].filter(Boolean).join(" · ");
  if (label) {
    row.dataset.warming = status;
    row.setAttribute("aria-description", label);
  } else {
    delete row.dataset.warming;
    row.removeAttribute("aria-description");
  }
}

async function refreshWarming() {
  // * Background sessions have no event stream here. Update their rows without replacing focused controls
  // * or competing with a project change for the overview request.
  const request = warmingRequest = api("/api/warming").catch(() => null);
  const data = await request;
  if (request !== warmingRequest) return;
  warmingRequest = null;
  if (!data) return;
  warmingLoaded = true;
  const next = new Map(Object.entries(data));
  if (view.session && view.state?.keepalive) next.set(view.session, warmRows.get(view.session));
  warmRows = next;
  for (const row of $("sessions").querySelectorAll(".row[data-session]")) {
    const status = warmRows.get(row.dataset.session);
    if (row.dataset.warming !== (status || undefined)) markWarming(row, status);
  }
}

function sessionRow(s, meta) {
  if (s.id !== view.loadingSession && (!(s.id in seen) || (s.id === view.session && !document.hidden))) {
    markSeen(s.id, s.updated);
  }
  const active = rowActive(s);
  const unread = !active && s.updated > seen[s.id] + 1;
  const drafted = !active && !unread && hasDraft(s.id);
  const row = el("div", "row" + (active ? " busy" : "") + (s.pinned ? " pinned" : ""));
  row.setAttribute("role", "button");
  markSessionRow(row, s.id);
  row.classList.toggle("unread", unread);
  row.tabIndex = 0;
  if (active || unread) {
    const dot = el("span", "dot " + (active ? "working" : "unread"));
    // the sidebar is drawn again every few seconds: the flow keeps its phase from the clock, so it never jumps
    if (active) dot.style.animationDelay = `-${(Date.now() % 5200) / 1000}s`;
    dot.title = s.busy ? "working" : s.background_active ? backgroundLabel() : "finished since you last looked";
    dot.setAttribute("role", "img");
    dot.setAttribute("aria-label", dot.title);
    row.append(dot);
  } else if (drafted) {                              // in the dot's place: the dots say more, and win
    const pen = icon("pencil");
    pen.classList.add("draft");
    pen.setAttribute("role", "img");
    pen.setAttribute("aria-label", "draft in its input");
    pen.removeAttribute("aria-hidden");
    row.append(pen);
  }
  row.classList.toggle("drafted", drafted);
  const more = el("button", "icon x");
  more.type = "button";
  more.setAttribute("aria-label", `Menu of ${s.title || "this session"}`);
  more.dataset.menu = `session:${s.id}`;
  if (document.querySelector(".pop") && view.menuFrom?.dataset.menu === more.dataset.menu) more.classList.add("open");
  more.append(icon("more"));
  more.addEventListener("click", (event) => {
    event.stopPropagation();
    popMenu(more, sessionMenu(s.id, s.title, s, more));
  });
  const name = el("span", "name", s.title || "(no title)");
  if (s.pinned) {
    const pin = icon("pin");
    pin.setAttribute("aria-label", "pinned");
    pin.setAttribute("role", "img");
    name.prepend(pin);
  }
  // the dot already says a conversation is working: the row keeps its time rather than repeating it in words
  row.append(name, el("span", "meta", s.archived ? `archived · ${meta}` : meta), more);
  const open = () => { $("app").classList.remove("nav"); drawSideButtons(); guard(openSession)(s.id); };
  row.addEventListener("click", open);
  // a right-click (or the keyboard's menu key) opens the row's own menu, where a desktop app has it
  row.addEventListener("contextmenu", (event) => {
    event.preventDefault();
    closeMenus();
    popMenu(more, sessionMenu(s.id, s.title, s, more));
  });
  row.dataset.session = s.id;
  row.dataset.sessionTitle = s.title || "";
  markWarming(row, warmingLoaded || warmRows.has(s.id) ? warmRows.get(s.id) : s.warming);
  row.addEventListener("keydown", (event) => {
    if (event.target !== row) return;
    if (event.key === "Enter" || event.key === " ") { event.preventDefault(); open(); }
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {    // through the list, as in a menu
      event.preventDefault();
      const rows = [...$("sessions").querySelectorAll(".row")];
      const next = rows[rows.indexOf(row) + (event.key === "ArrowDown" ? 1 : -1)];
      if (next) next.focus(); else if (event.key === "ArrowUp" && !find.parentNode.hidden) find.focus();
    }
  });
  return row;
}

function projectHead(p, open) {
  const head = el("div", "proj-head");
  head.setAttribute("role", "button");
  head.tabIndex = 0;
  head.title = short(p.path) + (p.missing ? " (this folder is gone)" : "");
  const tools = el("span", "tools");
  const tool = (name, label, action) => {
    const button = el("button", "icon");
    button.type = "button";
    button.title = label;
    button.setAttribute("aria-label", label);
    button.append(icon(name));
    button.addEventListener("click", (event) => { event.stopPropagation(); action(button); });
    tools.append(button);
  };
  tool("more", "Project menu", (button) => popMenu(button, [
    ...(p.missing ? [] : [["New conversation here", () => openFolder(p.path)]]),
    ["Copy its path", () => copy(p.path, "path copied")],
    ...(p.archived ? [[`Archived sessions (${p.archived})…`, () => showArchived(p)]] : []),
    "-", ["Remove from the sidebar", () => removeProject(p)],
  ]));
  tools.querySelector("button").dataset.menu = `project:${p.path}`;
  if (!p.missing) tool("plus", `New conversation in ${p.name}`, () => openFolder(p.path));
  // a closed folder for a folded project, an open one for a project whose conversations show
  const mark = icon(open ? "folderOpen" : "folder");
  mark.classList.add("fold-mark");
  head.append(mark, el("span", "name", p.name), tools);
  // folded, a project still says that a conversation in it is working, or has finished since it was looked at:
  // its rows, which say so, are out of sight
  if (!open) {
    const working = p.sessions.filter(rowActive).length;
    const fresh = p.sessions.filter((s) => !rowActive(s) && s.id in seen && s.updated > seen[s.id] + 1).length;
    if (working || fresh) {
      const dot = el("span", "dot " + (working ? "working" : "unread"));
      if (working) dot.style.animationDelay = `-${(Date.now() % 5200) / 1000}s`;
      dot.title = working ? `${plural(working, "conversation")} working`
        : `${plural(fresh, "conversation")} finished since you last looked`;
      if (p.sessions.some((s) => s.background_active)) dot.title += ` · ${backgroundLabel()}`;
      dot.setAttribute("role", "img");
      dot.setAttribute("aria-label", dot.title);
      head.querySelector(".name").after(dot);
    }
  }
  const fold = () => {
    if (open) view.folded.add(p.path); else view.folded.delete(p.path);
    keep("folded", [...view.folded]);
    drawSessions();
  };
  head.addEventListener("click", fold);
  head.addEventListener("contextmenu", (event) => {
    event.preventDefault();
    closeMenus();
    tools.querySelector("button").click();
  });
  head.addEventListener("keydown", (event) => {
    if ((event.key === "Enter" || event.key === " ") && event.target === head) { event.preventDefault(); fold(); }
  });
  return head;
}

function appendSessions(box, group) {
  const sessions = orderSessions(group.sessions);
  const at = sessions.findIndex((s) => s.id === view.session);
  const count = view.unfolded.has(group.path) ? sessions.length : Math.max(SHOWN, at + 1);
  for (const s of sessions.slice(0, count)) box.append(sessionRow(s, when(s.updated)));
  if (!group.sessions.length) {
    const kind = group.path === null ? "conversations" : "sessions";
    box.append(el("div", "none", group.archived ? `Only archived ${kind}` : `No ${kind} yet`));
  }
  if (group.count > count) {
    const all = el("button", "all", `Show ${group.count - count} more`);
    all.type = "button";
    all.addEventListener("click", guard(async () => {
      const had = view.unfolded.has(group.path);
      view.unfolded.add(group.path);
      if (had || group.sessions.length >= group.count) drawSessions();
      else { all.disabled = true; await loadOverview(); }      // the rest of them, from the server
    }));
    box.append(all);
  } else if (view.unfolded.has(group.path) && group.count > SHOWN) {
    const fewer = el("button", "all", "Show fewer");
    fewer.type = "button";
    fewer.addEventListener("click", () => { view.unfolded.delete(group.path); drawSessions(); });
    box.append(fewer);
  }
}

function drawSessions() {
  const active = document.activeElement, root = $("sessions"), scroll = root.scrollTop;
  const focused = root.contains(active) ? active.closest?.(".row") : null;
  const menu = focused?.querySelector("[data-menu]")?.dataset.menu;
  drawSessionLists();
  if (menu) {
    const button = [...root.querySelectorAll("[data-menu]")].find((b) => b.dataset.menu === menu);
    const target = active.tagName === "BUTTON" ? button : button?.closest(".row");
    target?.focus({ preventScroll: true });
    root.scrollTop = scroll;
  }
}

function drawSessionLists() {
  const conversations = $("conversation-list"), list = $("project-list"), results = $("session-search");
  const pinnedList = $("pinned-list");
  pinnedList.replaceChildren();
  conversations.replaceChildren();
  list.replaceChildren();
  results.replaceChildren();
  const q = view.filter.trim().toLowerCase();
  // conversations outside a project are listed once there are some: an empty heading is not worth its room
  const loose = view.overview?.no_project;
  const none = !loose || (!loose.sessions.length && !loose.archived);
  const pinned = view.overview?.pinned || [];
  $("pinned").hidden = Boolean(q) || !pinned.length;
  $("conversations").hidden = Boolean(q) || none;
  $("projects").hidden = Boolean(q);
  results.hidden = !q;
  stackHeads();
  const projects = view.overview?.projects || [];
  if (q) {                                            // search spans both lists, including their archived sessions
    const found = view.found && view.found.q === q ? view.found : null;
    const named = found ? found.projects : projects.filter((p) => p.name.toLowerCase().includes(q) && !p.missing);
    for (const p of named) {
      const row = el("div", "row project");
      row.setAttribute("role", "button");
      row.tabIndex = 0;
      row.title = short(p.path);
      row.append(icon("chev"), el("span", "name", p.name), el("span", "meta", plural(p.count || 0, "session")));
      const go = () => { search(false); openFolder(p.path); };
      row.addEventListener("click", go);
      row.addEventListener("keydown", (event) => { if (event.key === "Enter") { event.preventDefault(); go(); } });
      results.append(row);
    }
    const hits = found ? found.hits.map((s) => [s, s.project])
      : sessionGroups(view.overview).flatMap((p) => p.sessions.filter((s) => (s.title || "").toLowerCase().includes(q)
        || p.name.toLowerCase().includes(q)).map((s) => [s, p.name])).sort((a, b) => b[0].asked - a[0].asked);
    for (const [s, name] of hits) {
      const row = results.appendChild(sessionRow(s, name));
      if (s.line) { row.classList.add("hit"); row.querySelector(".name").after(hitLine(s.line, q, 12)); }
    }
    if (!hits.length && !named.length) results.append(el("div", "empty", found ? "No session matches." : "Searching…"));
    drawActivity();
    return;
  }
  for (const s of orderSessions(pinned)) pinnedList.append(sessionRow(s, s.project));
  if (!none) appendSessions(conversations, loose);
  for (const p of projects) {
    const open = !view.folded.has(p.path);
    const box = el("section", "proj" + (open ? " open" : "") + (p.path === view.cwd ? " here" : ""));
    box.append(projectHead(p, open));
    if (open) appendSessions(box, p);
    list.append(box);
  }
  if (!projects.length) list.append(el("div", "none", "No projects yet"));
  const more = (view.overview?.projects_total || 0) - projects.length;
  if (more > 0) {                                     // the projects past the first ones
    const all = el("button", "all projects", `Show ${plural(more, "more project")}`);
    all.type = "button";
    all.addEventListener("click", guard(async () => {
      all.disabled = true;
      view.projectsShown = projects.length + 60;
      await loadOverview();
    }));
    list.append(all);
  }
  drawActivity();
  drawTitle();
  markStuck();
}

// The sidebar's three headings stay in sight: one whose list is above the fold stacks at the top, one whose list is
// below it at the bottom. Clicked there it scrolls to its list; in its place it folds the list away.
const SECTIONS = ["pinned", "conversations", "projects"];
function stackHeads() {
  const shown = SECTIONS.filter((id) => !$(id).hidden);
  for (const id of SECTIONS) {
    const head = $(id).querySelector(".side-head"), at = shown.indexOf(id);
    head.style.setProperty("--above", String(Math.max(at, 0)));
    head.style.setProperty("--below", String(Math.max(shown.length - 1 - at, 0)));
  }
}

// where a heading is now against where it would be without sticking: "top", "bottom" or ""
function stuck(id) {
  const head = $(id).querySelector(".side-head"), mark = $(id).querySelector(".side-mark");
  if (!mark || $(id).hidden) return "";
  const at = head.getBoundingClientRect().top, natural = mark.getBoundingClientRect().bottom;
  return natural > at + 1 ? "bottom" : natural < at - 1 ? "top" : "";
}

function markStuck() {
  for (const id of SECTIONS) {
    if ($(id).hidden) continue;
    const where = stuck(id), head = $(id).querySelector(".side-head");
    head.classList.toggle("stuck-top", where === "top");
    head.classList.toggle("stuck-bottom", where === "bottom");
  }
}

function setupSection(id) {
  const box = $(id), head = box.querySelector(".side-head"), root = $("sessions");
  head.before(el("div", "side-mark"));
  head.querySelector("h2").after(icon("chev"));    // after the name, as a hint: the name keeps its place
  head.setAttribute("role", "button");
  head.tabIndex = 0;
  const fold = (on) => {
    box.classList.toggle("folded", on);
    head.setAttribute("aria-expanded", String(!on));
    if (on) view.sectionsFolded.add(id); else view.sectionsFolded.delete(id);
    keep("sectionsFolded", [...view.sectionsFolded]);
  };
  const act = () => {
    const where = stuck(id);
    if (where) {                                      // out of its place: bring its list into sight, unfolded
      if (box.classList.contains("folded")) fold(false);
      const above = Number(head.style.getPropertyValue("--above") || 0);
      const offset = box.querySelector(".side-mark").getBoundingClientRect().bottom - root.getBoundingClientRect().top;
      root.scrollTo({ top: root.scrollTop + offset - above * head.offsetHeight, behavior: "smooth" });
    } else fold(!box.classList.contains("folded"));
    markStuck();
  };
  head.addEventListener("click", (event) => { if (!event.target.closest(".side-tools")) act(); });
  head.addEventListener("keydown", (event) => {
    if ((event.key === "Enter" || event.key === " ") && event.target === head) { event.preventDefault(); act(); }
  });
  box.classList.toggle("folded", view.sectionsFolded.has(id));
  head.setAttribute("aria-expanded", String(!view.sectionsFolded.has(id)));
}

// Activity, in the navigation, counts what may want a look: conversations working, or finished since they were
// seen. With none it says nothing.
function drawActivity() {
  const ids = new Set();
  let busy = false;
  for (const s of activityRows()) {
    if (rowActive(s) || (s.id in seen && s.updated > seen[s.id] + 1)) ids.add(s.id);
    busy ||= rowActive(s);
  }
  const link = $("inbox");
  let badge = link.querySelector(".badge");
  if (!badge) { badge = el("span", "badge"); link.append(badge); }
  badge.textContent = ids.size > 99 ? "99+" : String(ids.size || "");
  badge.hidden = !ids.size;
  link.classList.toggle("quiet-nav", !ids.size);
  // something working: the logo's colours flow along the trace and round the count; only finished ones waiting to
  // be read: green and still, as their dots in the sidebar
  link.classList.toggle("live", busy);
  link.classList.toggle("unread", !busy && ids.size > 0);
}

// Archived sessions stay out of both lists until restored from their menu.
const showArchived = guard(async (p) => {
  const { hits } = await api(p.path === null ? "/api/archived?no_project=1"
    : `/api/archived?path=${encodeURIComponent(p.path)}`);
  const title = p.path === null ? "Archived conversations" : `Archived in ${p.name}`;
  const id = await choose(title, "Open one, then Unarchive it from its menu to list it again.",
    hits.map((s) => ({ value: s.id, label: s.title || "(no title)", detail: when(s.updated) })));
  if (id) await openSession(id);
});

function sessionMenu(id, title, flags = {}, anchor = $("more"), extra = []) {
  const path = flags.transcript_path || flags.session_folder_path;
  const copyLabel = flags.transcript_path ? "Copy transcript path" : "Copy session folder path";
  return [
    ["Rename", () => renameSession(id, title)],
    ...(flags.archived ? [] : [[flags.pinned ? "Unpin" : "Pin to the top", () => flagSession(id, "pinned",
                                                                                         !flags.pinned)]]),
    [flags.archived ? "Unarchive" : "Archive", () => flagSession(id, "archived", !flags.archived)],
    ...(path ? [[copyLabel, () => copy(path, flags.transcript_path ? "file path copied" : "folder path copied")]] : []),
    [extra.length ? "More actions…" : "Export…", () => popMenu(anchor, [
      ...extra,
      ["Export as a web page", () => { void exportSession(id); }],
      ["Export as Markdown", () => { void exportSession(id, "md"); }],
    ])],
    "-",
    ["Delete", () => deleteSession(id, title), "danger"],
  ];
}

function applyFlags({ pinned, archived }) {
  // * A flag snapshot can predate a rename delivered on another request.
  if (view.state) setState({ ...view.state, pinned, archived });
}

const flagSession = guard(async (id, name, on, undone = false) => {
  const data = await api(`/api/sessions/${id}/flag`, { name, on });
  if (id === view.session) applyFlags(data.state);
  await loadOverview();
  if (view.found) find.dispatchEvent(new Event("input"));     // a search showing it: found again, as it now is
  // archiving takes the session out of sight: one click brings it back, without a search for it
  toast(name === "pinned" ? (on ? "pinned to the top of the list" : "unpinned")
    : on ? "archived: out of the list, and found by search" : "back in the list",
  name === "archived" && on && !undone ? ["Undo", () => flagSession(id, name, false, true)] : null);
});

const renameSession = guard(async (id, title) => {
  const name = await askText("Rename", "A title for this session.", title || "", { action: "Rename" });
  if (!name) return;
  const data = await api(`/api/sessions/${id}/title`, { title: name });
  if (id === view.session) setState({ ...view.state, title: data.state.title });
  await loadOverview();
});

const deleteSession = guard(async (id, title) => {
  const sure = await confirmDialog("Delete this session?", `“${title || id}”\nIt is moved to the trash folder in `
    + "Freehand's home, not erased. The files it changed stay as they are.", "Delete", { danger: true });
  if (!sure) return;
  view.deleting = id;                                 // its "deleted" event is this tab's own doing
  await api(`/api/sessions/${id}/delete`, {});
  const wasOpen = id === view.session;
  if (wasOpen) clearSession();
  await loadOverview();
  toast("moved to the trash", ["Undo", guard(async () => {
    const back = await api("/api/workbench/restore", { session: null, id });
    await loadOverview();
    if (wasOpen && !view.session) await openSession(back.id);
    toast("restored");
  })]);
});

const NEEDS_MODEL = "Connect a model to send this. Your message stays here until you do.";

// *still*: the same page drawn again in place (after Settings changed), not a new session arriving: it does not write
// itself again
function welcome(still = false) {
  const box = el("div", "welcome");
  const brand = el("div", "welcome-brand");
  for (const theme of ["light", "dark"]) {
    const logo = el("img", `on-${theme}`);
    logo.src = `logo-on-${theme}.svg`;
    logo.alt = "Freehand";
    brand.append(logo);
  }
  box.append(brand);
  const ready = !view.overview || view.overview.ready;
  if (ready && $("notice").querySelector("[data-needs-model]")) notice("");   // connected: said and done
  if (!ready) {
    box.append(el("h2", "welcome-title", "Welcome to Freehand"));
    // the services as Models offers them, each with its brand; one opens Models on adding it
    const setup = el("div", "setup");
    setup.append(el("p", "setup-lede", "Pick the service you have an account with to start."));
    const tiles = el("div", "setup-tiles");
    for (const [name, detail, tab] of [
      ["ChatGPT", "Use your ChatGPT plan", "chatgpt"],
      ["OpenAI", "API key", "openai"],
      ["OpenRouter", "API key", "openrouter"],
      ["Kimi Coding", "Subscription key", "kimi-coding"]]) {
      const tile = el("button", "setup-tile");
      tile.type = "button";
      tile.dataset.service = tab;
      const mark = serviceTile(tab, name.slice(0, 1));
      const words = el("span", "words");
      words.append(el("b", "", name), el("span", "", detail));
      tile.append(mark, words, icon("chev"));
      tile.addEventListener("click", () => connect(tab));
      tiles.append(tile);
    }
    const compatible = el("button", "btn", "More services");
    compatible.title = "Local or compatible server";
    compatible.addEventListener("click", () => connect("more"));
    setup.append(tiles, compatible, el("p", "setup-note",
      "Freehand talks to the service directly, with your own account or key."));
    box.append(setup);
    return box;
  }
  const title = el("h2", "welcome-title welcome-tagline");
  const lettering = el("img");
  lettering.src = "welcome-tagline.svg";
  lettering.alt = "Give the model a freehand!";
  title.append(lettering);
  box.append(title);
  if (!still) window.freehandWelcomeMotion?.(box);
  if (view.overview) {                                // the next session's project, or its own persistent folder
    const where = el("button", "chip where");
    where.type = "button";
    const pending = view.openingCwd !== undefined;
    const shownCwd = pending ? view.openingCwd : view.cwd;
    if (pending && view.opening !== false) {
      where.classList.add("loading");
      where.setAttribute("aria-busy", "true");
    }
    where.title = shownCwd === null ? "Each conversation has its own local folder" : short(shownCwd);
    // no project is just a conversation, not a place to "work in"
    if (shownCwd === null) where.append(icon("folder"), el("b", "", "Conversation"), icon("chev"));
    else where.append(icon("folder"), el("span", "", "Work in"), el("b", "", baseName(shownCwd)), icon("chev"));
    where.addEventListener("click", () => pickProject(where));
    box.append(where);
  }
  return box;
}

// The welcome page's project picker: a panel of its own, as the model picker is, so that a long list scrolls under
// a search while "Add a project…" stays in reach, and it opens on whichever side of the chip has room.
function pickProject(anchor) {
  if (toggleMenuClosed(anchor)) return;
  closeMenus();
  view.menuFrom = anchor;
  anchor.setAttribute("aria-expanded", "true");
  const projects = sessionGroups(view.overview).filter((p) => !p.missing);
  const pop = el("div", "pop projects-menu");
  pop.setAttribute("role", "dialog");
  pop.setAttribute("aria-label", "Choose a project");
  pop.tabIndex = -1;
  const search = el("input");
  search.type = "search";
  search.placeholder = "Search projects";
  search.setAttribute("aria-label", "Search projects");
  search.autocomplete = "off";
  const list = el("div", "project-list");
  list.setAttribute("role", "listbox");
  list.setAttribute("aria-label", "Projects");
  const add = el("button", "project-add");
  add.type = "button";
  add.append(icon("plus"), el("span", "menu-label", "Add a project…"));
  add.addEventListener("click", () => { closeMenus(); addProject(); });
  let shown = [], at = -1;
  const pick = (p) => { closeMenus(); openFolder(p.path); };
  const mark = () => list.querySelectorAll("button").forEach((b, i) => {
    b.classList.toggle("on", i === at);
    if (i === at) b.scrollIntoView({ block: "nearest" });
  });
  const draw = () => {
    const q = search.value.trim().toLowerCase();
    shown = projects.filter((p) => !q || `${p.name} ${p.path || ""}`.toLowerCase().includes(q));
    list.replaceChildren();
    shown.forEach((p, i) => {
      const current = p.path === view.cwd;
      const row = el("button", (current ? "current" : "") + (p.path === null ? " loose" : ""));
      row.type = "button";
      row.tabIndex = -1;
      row.setAttribute("role", "option");
      row.setAttribute("aria-selected", String(current));
      row.title = p.path === null ? "Each conversation has its own local folder" : p.path;
      const text = el("span", "project-text");
      text.append(el("span", "menu-label", p.path === null ? "Conversation" : p.name),
                  el("span", "overview-hint", p.path === null ? "Its own folder" : short(p.path)));
      row.append(icon("folder"), text);
      if (current) row.append(icon("check"));
      row.addEventListener("click", () => pick(p));
      row.addEventListener("pointermove", () => { if (at !== i) { at = i; mark(); } });
      list.append(row);
    });
    if (!shown.length) list.append(el("p", "empty", "No project matches"));
    at = q ? (shown.length ? 0 : -1) : shown.findIndex((p) => p.path === view.cwd);
    mark();
  };
  const keys = (event) => {
    if (event.isComposing) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (shown.length) at = (at + (event.key === "ArrowDown" ? 1 : shown.length - 1 + (at < 0 ? 1 : 0)))
        % shown.length;
      mark();
    } else if (event.key === "Enter" && shown[at] && !event.target.closest?.(".project-add")) {
      event.preventDefault();
      pick(shown[at]);
    }
  };
  pop.addEventListener("keydown", keys);
  search.addEventListener("input", draw);
  const searchable = projects.length > 6;             // a handful is read at a glance; a search would only crowd it
  if (searchable) pop.append(search);
  pop.append(list, add);
  draw();
  document.body.append(pop);
  const box = anchor.getBoundingClientRect();
  const chrome = pop.offsetHeight - list.offsetHeight;
  const want = Math.min(list.scrollHeight, 320);
  const roomBelow = innerHeight - box.bottom - 16, roomAbove = box.top - 16;
  // below the chip, as its chevron says, over the composer, when a fair part of the list fits there: above, it
  // would cover the page's title
  const below = roomBelow >= Math.min(want + chrome, 260) || roomBelow >= roomAbove;
  list.style.maxHeight = `${Math.max(96, Math.min(want, (below ? roomBelow : roomAbove) - chrome))}px`;
  const left = Math.min(Math.max(box.left + box.width / 2 - pop.offsetWidth / 2, 8), innerWidth - pop.offsetWidth - 8);
  pop.style.left = `${left}px`;
  pop.style.top = `${below ? box.bottom + 6 : Math.max(box.top - pop.offsetHeight - 6, 8)}px`;
  growFrom(pop, box, left, below);
  mark();
  (searchable ? search : pop).focus({ preventScroll: true });
  watchMenu(pop, anchor);
  return pop;
}

// ---- sessions -----------------------------------------------------------------------------------------------------
let sessionLoad = 0;
let sessionAbort = null;
let changesAbort = null;
let changedTimer = 0;
let sessionReady = null;
let historyReplay = 0, historyReplayTimer = 0, historyReplayResolve = null;
const replayNow = () => typeof performance !== "undefined" && typeof performance.now === "function"
  ? performance.now() : Date.now();

function cancelPacing() {
  if (typeof pacer === "undefined") return;
  if (pacer && typeof cancelAnimationFrame === "function") cancelAnimationFrame(pacer);
  pacer = pacedAt = 0;
}

function syncLogLock() {
  if (typeof log !== "undefined" && "inert" in log) {
    log.inert = Boolean(view.replaying || view.partialLog || view.loadingSession || view.failedSession);
  }
}

function cancelHistoryReplay() {
  historyReplay++;
  if (historyReplayTimer) clearTimeout(historyReplayTimer);
  historyReplayTimer = 0;
  view.replaying = false;
  // * An interrupted replay leaves incomplete turns visible until the next history replaces them.
  if (!view.partialLog && log.dataset) delete log.dataset.replaying;
  syncLogLock();
  const done = historyReplayResolve;
  historyReplayResolve = null;
  done?.(false);
}

const switchingSession = () => Boolean(view.loadingSession && view.loadingSession !== view.session);

function markSessionRow(row, id) {
  const loading = id === view.loadingSession;
  const current = id === view.session && (!view.loadingSession || loading);
  row.classList.toggle("loading", loading);
  row.classList.toggle("current", current);
  if (loading) row.setAttribute("aria-busy", "true"); else row.removeAttribute("aria-busy");
  if (current) row.setAttribute("aria-current", "page"); else row.removeAttribute("aria-current");
}

function showSessionLoad(failedId = null) {
  view.failedSession = failedId;
  syncLogLock();
  const id = view.loadingSession;
  const loading = switchingSession();
  input.disabled = loading;
  if (typeof document === "undefined") return;
  const attachButton = document.getElementById?.("attach");
  if (attachButton) attachButton.disabled = loading;
  if (typeof drawSendButton === "function") drawSendButton();
  for (const row of document.querySelectorAll?.("#sessions [data-session]") || []) {
    markSessionRow(row, row.dataset.session);
  }
  const status = document.getElementById?.("session-loading");
  const main = document.querySelector?.("main");
  if (!status || !main) return;
  status.hidden = !loading && !failedId;
  main.classList.toggle("loading-session", !status.hidden);
  if (loading) log.setAttribute("aria-busy", "true"); else log.removeAttribute("aria-busy");
  status.replaceChildren();
  if (failedId) {
    const retry = el("button", "", "Try again");
    retry.type = "button";
    retry.addEventListener("click", () => guard(openSession)(failedId));
    status.append(el("span", "", "Could not open this conversation."), retry);
  } else if (loading) {
    status.append(el("span", "session-spinner"), el("span", "", "Loading conversation…"));
    const target = sessionGroups(view.overview).flatMap((group) => group.sessions).find((s) => s.id === id);
    const title = document.getElementById("title");
    if (title && !title.isContentEditable) title.textContent = target?.title || "";
    if (target?.title) status.append(el("span", "name", target.title));
  }
}

function resetJobCards() {
  if (view.background?.size) {
    view.background.clear();
    drawBackground();
  }
  view.jobParents = new Map();
  view.jobCards = new Map();
  view.background = new Map();
}

function stopListening(cancelOverview = true) {
  cancelHistoryReplay();
  if (cancelOverview) {
    loadOverview.navSeq = (loadOverview.navSeq || 0) + 1;
    loadOverview.releaseNav?.();
    loadOverview.navPromise = null;
    loadOverview.releaseNav = null;
    if (view.openingCwd !== undefined) moveAttachmentReads(null);
    view.opening = null;
    view.openingCwd = undefined;
  }
  sessionLoad += 1;                                  // even two loads of the same session can finish out of order
  sessionAbort?.abort();
  sessionAbort = null;
  clearTimeout(changedTimer);
  changedTimer = 0;
  changesAbort?.abort();
  changesAbort = null;
  view.loadingSession = null;
  view.failedSession = null;
  clearTimeout(view.assetTimer);
  view.assetTimer = null;
  view.assetTicket = "";
  notice("");
  if (dialog.open && dialog.classList.contains("rewind-dialog")) dialogResolve?.(null);
  view.reconnecting = false;
  if (view.stream) view.stream.close();
  view.stream = null;
  if (sessionReady) sessionReady();                   // close() does not settle a wait for the first event
  return sessionLoad;
}

// What is typed (and the images attached) belongs to the session it was typed in, a new session included: switching
// keeps it there and brings back the other one's. The text outlives a reload (localStorage), the images do not.
const drafts = (() => { try { return JSON.parse(localStorage.getItem("freehand.drafts") || "{}"); } catch { return {}; } })();
const draftImages = recall("freehand.draftImages", {}), draftFiles = recall("freehand.draftFiles", {});
for (const images of Object.values(draftImages)) {
  for (const image of images) image.url = `data:image/${/\.png$/i.test(image.name) ? "png" : "jpeg"};base64,${image.data}`;
}
// * A folder's provisional composer has no storage key until the server confirms its canonical path.
const newDraftKey = () => `new:${view.cwd || ""}`;
const draftKey = () => view.openingCwd !== undefined ? null
  : view.session || (view.loadingSession ? null : newDraftKey());
const attachmentReads = [];
function moveAttachmentReads(from, to) {
  for (let i = attachmentReads.length - 1; i >= 0; i--) {
    const read = attachmentReads[i];
    if (read.key !== from) continue;
    if (to === undefined) {
      read.cancelled = true;
      attachmentReads.splice(i, 1);
    } else read.key = to;
  }
}
let draftTimer = 0;
const draftsTouched = new Set();                      // only these are this tab's to write: another tab has its own
function saveDrafts() {
  clearTimeout(draftTimer);
  try {
    const stored = JSON.parse(localStorage.getItem("freehand.drafts") || "{}");
    for (const key of draftsTouched) { if (key in drafts) stored[key] = drafts[key]; else delete stored[key]; }
    draftsTouched.clear();
    const keys = Object.keys(stored);
    for (const key of keys.slice(0, Math.max(0, keys.length - 40))) delete stored[key];   // bounded
    localStorage.setItem("freehand.drafts", JSON.stringify(stored));
    keep("freehand.draftImages", draftImages);
    keep("freehand.draftFiles", draftFiles);
  } catch { /* full or private */ }
}
addEventListener("storage", (event) => {               // typed in another tab: known here, for a switch to it
  if (event.key !== "freehand.drafts") return;
  try {
    const stored = JSON.parse(event.newValue || "{}");
    for (const key of Object.keys(drafts)) if (!(key in stored) && !draftsTouched.has(key)) delete drafts[key];
    for (const [key, text] of Object.entries(stored)) {
      if (!draftsTouched.has(key) && key !== draftKey()) drafts[key] = text;
    }
    if (view.overview) drawSessions();               // a pen may have come or gone
  } catch { /* not ours to read */ }
});
// a reload or a closed window within the wait would lose the last words typed
addEventListener("pagehide", saveDrafts);
function keepDraft() {
  const key = draftKey();
  if (key === null) return;
  window.freehandSuggestions?.draftChanged();
  const had = hasDraft(key);
  if ((drafts[key] || "") !== input.value) draftsTouched.add(key);
  if (input.value) drafts[key] = input.value; else delete drafts[key];
  if (view.images.length || pendingAttachments().some((r) => r.image)) draftImages[key] = view.images;
  else delete draftImages[key];
  if (view.files.length || pendingAttachments().some((r) => !r.image)) draftFiles[key] = view.files;
  else delete draftFiles[key];
  clearTimeout(draftTimer);
  draftTimer = setTimeout(saveDrafts, 300);
  // the first character typed, or the last one taken out, moves the session in the sidebar and puts its pen on or off
  if (view.session && view.overview && had !== hasDraft(key)) drawSessions();
}
function bringDraft(shown, previousKey) {
  hidePopup();
  const key = draftKey();
  backlog.at = -1;
  view.popupDismissed = null;
  // * The previous text stays available for an immediate send. Its attachment arrays stay with that folder.
  const saved = drafts[key ?? newDraftKey()] || "";
  const images = key === null ? [] : draftImages[key] || [];
  const files = key === null ? [] : draftFiles[key] || [];
  if (shown === undefined) input.value = saved;
  else {
    if (key !== previousKey) {
      const typed = input.value === shown ? "" : input.value;
      input.value = saved && typed ? `${saved}\n\n${typed}` : saved || typed;
    }
    images.push(...view.images);
    files.push(...view.files);
    moveAttachmentReads(null, key);
  }
  view.images = images;
  view.files = files;
  drawThumbs();
  grow();
}

// Text that comes back to the input (a rewound message, messages a stop left unsent) goes before what is being
// typed there, never in its place.
function putInInput(text) {
  const typed = input.value;
  setInput(text + (typed.trim() ? "\n\n" + typed : ""), text.length);
  backlog.at = -1;
  grow();
}

// *loading*: the page has just loaded, and the input is empty because nothing has been brought to it yet, not
// because the draft of the new session was taken out
function clearSession(loading = false, pendingCwd = undefined) {
  if (view.composerCollapsed) setComposerCollapsed(false);
  cancelPacing();
  resetJobCards();
  if (!loading) silenceWarmReminder();
  window.freehandSuggestions?.leave();
  if (!loading) keepDraft();
  keep("freehand.lastSession", "");
  const keepInitialOverview = pendingCwd === undefined && view.openingCwd === undefined && view.cwd === undefined;
  stopListening(!keepInitialOverview);
  view.openingCwd = pendingCwd;
  view.partialLog = false;
  if (log.dataset) delete log.dataset.replaying;
  showSessionLoad();
  clearTimeout(view.retryTimer);
  Object.assign(view, { retry: null, callNodes: new Set(), session: null, stream: null,
    text: null, tool: null, group: null, waiting: [],
                       userMessages: new Set(), sent: [], workDescription: "" });
  bringDraft();
  setWorking(false);
  closeDrawer();
  if (location.hash) history.pushState(null, "", location.pathname);
  log.replaceChildren(welcome());
  toBottom();
  setState(null);
  window.freehandSuggestions?.resume();
  if (view.overview) drawSessions();
  // drawn again under a menu opened meanwhile (a project that has loaded): the menu keeps the focus, and stays open
  if (!document.querySelector(".pop")) $("input").focus();
}

// carry: the session is being made for what is in the input (picking a model, sending): the text and the images
// stay where they are, instead of the input showing the new session's empty draft
async function openSession(id, carry = false, owner = null, returnedDrafts = new Set()) {
  window.freehandSuggestions?.leave();
  const focusStart = typeof document === "undefined" ? null : document.activeElement;
  const switching = view.session !== id;
  if (switching && view.composerCollapsed) setComposerCollapsed(false);
  // * At startup the empty input has not yet received the new conversation's stored draft.
  if (switching && !carry && (view.session || input.value || view.images.length || view.files.length)) keepDraft();
  const load = stopListening();
  if (owner) owner.load = load;
  const current = () => load === sessionLoad;
  const controller = typeof AbortController === "function" ? new AbortController() : null;
  sessionAbort = controller;
  const signal = controller?.signal;
  view.loadingSession = id;
  if (!carry) view.sentPics = null;
  if (switching && !carry) {
    view.session = null;
    silenceWarmReminder();
    closeDrawer();
    resetJobCards();
    setState(null);
    hidePopup();
    input.value = "";
    view.images = [];
    view.files = [];
    drawThumbs();
    grow();
  }
  showSessionLoad();
  let data;
  try {
    data = await api(`/api/sessions/${id}`, undefined, { signal });
    if (!current()) return false;
    if (!data.asset_ticket) {
      throw new Error("This page is from a server that does not issue session tickets; reload it.");
    }
    view.assetTicket = String(data.asset_ticket);
    const replayed = await drawHistory(data.history, atWork(data.state), {
      chunked: true, deferScroll: true, isCurrent: current,
    });
    if (!current()) return false;
    if (replayed === false) {
      view.loadingSession = null;
      showSessionLoad();
      return false;
    }
  } catch (err) {
    if (!current()) return false;
    sessionAbort = null;
    view.loadingSession = null;
    const aborted = err?.name === "AbortError" || err?.code === "aborted";
    if (!aborted) {
      if (view.session) keepDraft();
      view.session = null;
      closeDrawer();
      resetJobCards();
      setState(null);
      if (!carry) bringDraft();
      if (view.overview) drawSessions();
    }
    showSessionLoad(aborted ? null : id);
    window.freehandSuggestions?.resume();
    if (aborted) return false;
    throw err;
  }
  view.loadingSession = null;
  if (switching) {
    if (carry) {
      silenceWarmReminder();
      closeDrawer();
      const from = draftKey();
      delete drafts[from];
      draftsTouched.add(from);
      delete draftImages[from];
      delete draftFiles[from];
      moveAttachmentReads(from, id);
      view.session = id;
      keepDraft();
    } else {
      view.session = id;
      bringDraft();
    }
  }
  scheduleAssetTicket(id, data.asset_ticket_expires_in);
  markSeen(id);
  keep("freehand.lastSession", id);
  if (location.hash !== `#${id}`) history.pushState(null, "", `#${id}`);    // Back goes to the one before
  setState(data.state);
  showSessionLoad();
  // * The hidden log has no measurable scroll height until the loading overlay closes.
  toBottom();
  window.freehandSuggestions?.resume();
  // Focus the loaded conversation now, not after the stream handshake: the person may navigate while it connects.
  if (typeof document === "undefined" || document.activeElement === focusStart
    || document.activeElement === document.body) $("input").focus();
  const project = data.state.project === undefined ? data.state.cwd : data.state.project;
  loadCommands(project);
  // * The composer is already visible during the project lookup. A quick reply or conversion notice can
  // * otherwise fall between the history snapshot and the first event subscription.
  let signalReady, helloTimer;
  const subscribed = new Promise((resolve) => { signalReady = resolve; });
  const ready = () => {
    if (sessionReady === ready) {
      clearTimeout(helloTimer);
      sessionReady = null;
      view.streamReady = null;
    }
    signalReady();
  };
  sessionReady = ready;
  view.streamReady = subscribed;
  // a session whose folder is gone still opens: the sidebar then stays where it was
  if (project !== view.cwd) {
    await loadOverview(project, current, signal).catch(() => { if (current()) drawSessions(); });
  }
  else drawSessions();
  if (!current()) return false;
  if (typeof refreshChangedSoon === "function") refreshChangedSoon();
  else refreshChanged();
  {
    const cursor = Number.isSafeInteger(data.job_seq) ? `?jobs_after=${data.job_seq}` : "";
    const stream = new EventSource(authURL(`/api/sessions/${id}/events${cursor}`));
    view.stream = stream;
    let greeted = false, pending = null;
    function failResync(error) {
      pending = null;
      if (current() && view.stream === stream) {
        stream.close();
        view.stream = null;
        view.reconnecting = false;
        showSessionLoad(id);
        notice(error?.message || "Could not reload the conversation history.");
      }
      ready();
    }
    function returnDraft(event) {
      const texts = event.type === "turn_end" ? event.give_back : event.texts;
      const images = event.type === "turn_end" ? event.returned_images : event.images;
      if (!texts?.length && !images?.length) return;
      if (Number.isSafeInteger(event.seq)) {
        // * Automatic reconnects can replay a return. A restored chat can reuse the same sequence numbers.
        if (returnedDrafts.has(event.seq)) return;
        returnedDrafts.add(event.seq);
      }
      show({ type: "returned", seq: event.seq, texts, images, not_sent: event.not_sent, liveDraft: true });
    }
    stream.onmessage = async (message) => {
      if (!current() || view.session !== id || view.stream !== stream) {
        stream.close();
        ready();
        return;
      }
      const ev = JSON.parse(message.data);
      // * The snapshot cursor covers journal history only. Save ephemeral drafts before any await or switch.
      if (ev.type === "hello") {
        clearTimeout(helloTimer);
        for (const event of ev.returned || []) returnDraft(event);
      }
      if (ev.type === "returned" || ev.type === "turn_end") {
        returnDraft(ev);
        if (ev.type === "returned") return;
      }
      if (pending) {
        if (ev.type === "hello") {
          if (typeof notice === "function" && view.reconnecting) { view.reconnecting = false; notice(""); }
          if (!ev.resumed || ev.jobs_resync) {
            guard(openSession)(id, false, null, returnedDrafts);
            return;
          }
          return;
        }
        pending.push(ev);
        return;
      }
      if (typeof notice === "function" && view.reconnecting) { view.reconnecting = false; notice(""); }
      if (ev.type === "hello" && greeted) {
        if (ev.resumed) {                             // server replayed missed events via Last-Event-ID
          show(ev);
          ready();
          return;
        }
        guard(openSession)(id, false, null, returnedDrafts);
        return;
      }
      if (ev.type === "hello") greeted = true;
      if (ev.type === "hello" && ev.jobs_resync) {
        // * Stay subscribed during the second snapshot. Opening another stream would recreate the same gap.
        pending = [];
        let snapshot;
        try {
          snapshot = await api(`/api/sessions/${id}`, undefined, { signal });
        } catch (error) {
          return failResync(error);
        }
        if (!current() || view.stream !== stream) {
          pending = null;
          ready();
          return;
        }
        if (snapshot) {
          const top = log.scrollTop, stick = nearBottom();
          let replayed;
          try {
            replayed = await drawHistory(snapshot.history, atWork(snapshot.state), {
              chunked: true, deferScroll: true, isCurrent: () => current() && view.stream === stream,
            });
          } catch (error) {
            return failResync(error);
          }
          if (!current() || view.stream !== stream) {
            pending = null;
            ready();
            return;
          }
          if (replayed === false) {
            const drained = pending || [];
            pending = null;
            for (const event of drained) {
              if (!current() || view.stream !== stream) break;
              if (snapshot && event.type !== "hello" && event.seq <= snapshot.job_seq) {
                if (event.type === "turn_end" && event.not_sent?.length) showNotSent(event);
                if (event.type === "user" && !event.queued && !event.pics) view.sentPics = null;
                continue;
              }
              if (event.type !== "hello") show(event);
            }
            ready();
            return;
          }
          setState(snapshot.state);
          if (snapshot.state?.retry && atWork(snapshot.state)) retryState(snapshot.state.retry);
          if (stick) toBottom();
          else { view.stuck = false; log.scrollTop = top; syncLatest(); }
        } else return failResync();
        for (const event of ev.returned || []) {
          if (event.not_sent?.length) showNotSent(event, true);
        }
        const drained = pending || [];
        pending = null;
        for (const event of drained) {
          if (!current() || view.stream !== stream) break;
          if (snapshot && event.type !== "hello" && event.seq <= snapshot.job_seq) {
            if (event.type === "turn_end" && event.not_sent?.length) showNotSent(event);
            if (event.type === "user" && !event.queued && !event.pics) view.sentPics = null;
            continue;
          }
          // * The cursor precedes the journal read, so a newly started delegation may already have a card.
          if (snapshot && event.type === "tool_start" && event.name === "subagent"
              && view.jobParents.has(parentKey(event.parent_turn, event.call_id))) continue;
          show(event);
        }
        ready();
        return;
      }
      show(ev);
      ready();
    };
    const reconnect = () => {
      if (current() && view.stream === stream) {
        view.reconnecting = true;
        notice("Connection interrupted — reconnecting…");
        // * A closed EventSource leaves recovery to the page, even before the first hello.
        if (stream.readyState === EventSource.CLOSED) watchServer(id, stream, returnedDrafts);
      }
      if (!pending) ready();
    };
    stream.onerror = () => {
      if (!greeted && current() && view.stream === stream && stream.readyState !== EventSource.CLOSED) {
        // * Give automatic reconnection a chance to subscribe before sending, but bound the wait across errors.
        helloTimer ??= setTimeout(reconnect, 2500);
        return;
      }
      reconnect();
    };
  }
  await subscribed;
  return current() && view.failedSession !== id;
}

function watchServer(id, stream, returnedDrafts) {
  const check = async () => {
    if (view.stream !== stream || view.session !== id) return;
    try {
      await api("/api/ping");
      if (view.stream !== stream || view.session !== id) return;
      view.reconnecting = false;
      notice("");
      guard(openSession)(id, false, null, returnedDrafts);
    } catch (err) {
      if (view.stream !== stream || view.session !== id) return;
      notice(err.message);
      if (err.code === "gone") setTimeout(check, 3000);
    }
  };
  setTimeout(check, 1000);
}

function navigationCancelled() {
  const err = new Error("Cancelled because the selected conversation or project changed.");
  err.cancelled = true;
  return err;
}

async function createSession(expected = sessionLoad) {
  const extra = window.freehandNewSession?.() || {};      // a worktree of its own, chosen under the message
  const made = (id) => {
    if (sessionLoad !== expected || view.session) throw navigationCancelled();
    dispatchEvent(new CustomEvent("freehand-session-created", { detail: { id, ...extra } }));
    return id;
  };
  try {
    return made((await api("/api/sessions", { ...locationBody(), ...extra })).id);
  } catch (err) {
    if (err.code !== "needs_trust") throw err;
    if (sessionLoad !== expected) throw navigationCancelled();
    // the folder on a line of its own, where it can be read, and what trusting it does and does not mean
    const about = el("div");
    const folder = el("div", "trust-folder");
    folder.title = err.project;
    folder.append(icon("folder"), el("span", "", short(err.project)));
    about.append(folder, el("p", "", "Either way, commands run with your permissions: Freehand has no sandbox. "
      + "Use a container for code you do not trust."));
    const trusted = await choose("Do you trust the files in this folder?", about, [
      { value: true, label: "Yes, I trust this folder", detail: "Its AGENTS.md and project skills are loaded" },
      { value: false, label: "No", detail: "Its AGENTS.md and project skills are left out" }]);
    if (trusted === null) return null;
    if (sessionLoad !== expected) throw navigationCancelled();
    await api("/api/trust", { cwd: view.cwd, trusted });
    if (sessionLoad !== expected) throw navigationCancelled();
    return made((await api("/api/sessions", { ...locationBody(), ...extra })).id);
  }
}

async function ensureSession(owner = { load: sessionLoad }) {
  if (view.loadingSession) return false;
  if (view.session) {
    if (view.streamReady) await view.streamReady;
    return owner.load === sessionLoad && Boolean(view.session) && view.failedSession !== view.session;
  }
  if (view.opening && !(await view.opening)) return false;
  if (view.openingCwd !== undefined) return false;
  if (sessionLoad !== owner.load || view.loadingSession || view.session) throw navigationCancelled();
  owner.key = draftKey();
  const id = await createSession(owner.load);
  if (!id) return false;
  if (sessionLoad !== owner.load || view.session) throw navigationCancelled();
  if (!(await openSession(id, true, owner))) return false;
  if (sessionLoad !== owner.load) throw navigationCancelled();
  const chosen = view.next || {};                     // picked on the new-session page: now the session's
  view.next = null;
  keep("next", null);
  for (const key of ["model", "reasoning_effort"]) {
    if (chosen[key] && chosen[key] !== view.state[key]
        && (key !== "model" || chosen.models_scope === view.state.models_scope)) {
      const result = await api(at("config"), { key, value: chosen[key] });
      if (sessionLoad !== owner.load) throw navigationCancelled();
      setState(result.state);
    }
  }
  return true;
}

// ---- the composer -------------------------------------------------------------------------------------------------
const input = $("input");

// ↑ and ↓ go through what you sent, as in a shell and in the terminal: this session's messages first (read back from
// the session, so in any browser), then what this browser sent in other sessions. Past the newest, ↓ brings back
// what you were typing.
const SENT_KEY = "freehand.sent";
const backlog = { at: -1, list: [], draft: "" };
function sentElsewhere() {
  try {
    const all = JSON.parse(localStorage.getItem(SENT_KEY) || "[]");
    return Array.isArray(all) ? all.filter((t) => typeof t === "string") : [];
  } catch {
    return [];
  }
}
function rememberSent(text) {
  const all = sentElsewhere().filter((t) => t !== text);
  all.push(text);
  try { localStorage.setItem(SENT_KEY, JSON.stringify(all.slice(-100))); } catch { /* full or private */ }
}
// Returns whether it moved through the history; when not, the key moves the caret as usual.
function backlogStep(older) {
  const before = input.value.slice(0, input.selectionStart), after = input.value.slice(input.selectionEnd);
  // a draft is left only from its very start (a long line wraps: ↑ first goes up its rows); a recalled message
  // from its first line, as before
  if (older && backlog.at < 0 && before) return false;
  if (older ? before.includes("\n") : backlog.at < 0 || after.includes("\n")) return false;
  if (backlog.at < 0) {
    backlog.list = [...new Set([...view.sent.slice().reverse(), ...sentElsewhere().reverse()])];
    backlog.draft = input.value;
  }
  const next = backlog.at + (older ? 1 : -1);
  if (next >= backlog.list.length) return false;
  backlog.at = next;
  setInput(next < 0 ? backlog.draft : backlog.list[next]);
  grow();
  backlog.at = next;
  return true;
}
// What the page puts in the input, through the editing commands, so Cmd+Z takes it back.
function setInput(text, caret = text.length) {
  if (text !== input.value) view.popupDismissed = null;
  window.freehandSuggestions?.editing();
  view.settingInput = true;
  focusComposer();
  input.setSelectionRange(0, input.value.length);
  const done = text ? document.execCommand("insertText", false, text) : document.execCommand("delete");
  if (!done) input.value = text;
  input.setSelectionRange(caret, caret);
  view.popupCaret = input.selectionStart;
  view.settingInput = false;
}

function resizeInput() {
  input.style.height = "auto";
  input.style.height = `${Math.min(input.scrollHeight, innerHeight * 0.4)}px`;
}

function setComposerCollapsed(collapsed) {
  const top = log.scrollTop;
  view.composerCollapsed = collapsed;
  $("composer").classList.toggle("collapsed", collapsed);
  const toggle = $("composer-toggle");
  toggle.title = collapsed ? "Expand input" : "Collapse input";
  toggle.setAttribute("aria-label", toggle.title);
  toggle.setAttribute("aria-expanded", String(!collapsed));
  toggle.replaceChildren(icon(collapsed ? "up" : "down"));
  if (collapsed) {
    hidePopup();
    toggle.append(el("span", "", toggle.title));
  } else resizeInput();
  drawSendButton();
  if (collapsed) {
    composerClamp = !nearBottom() && log.scrollTop < top ? { top, expected: log.scrollTop } : null;
  } else if (composerClamp && top === composerClamp.expected && !nearBottom()) {
    log.scrollTop = composerClamp.top;
    composerClamp.expected = log.scrollTop;
  } else composerClamp = null;
  if (composerClamp) lastScrollTop = composerClamp.expected;
}

function focusComposer() {
  if (view.composerCollapsed) setComposerCollapsed(false);
  input.focus();
}

function grow() {
  if (!view.composerCollapsed) resizeInput();
  $("composer").classList.toggle("shell", input.value.startsWith("!"));
  drawSendButton();
  keepDraft();
}

// Shift+Enter inside a list: the next line starts with the next marker ("1. " -> "2. ", "- " -> "- "), and on an
// item left empty it ends the list instead, as text editors do. Returns null outside a list.
function continueList(text, at) {
  const start = text.lastIndexOf("\n", at - 1) + 1;
  const end = text.indexOf("\n", at) < 0 ? text.length : text.indexOf("\n", at);
  const m = /^(\s*)(?:(\d{1,3})([.)])|([-*•]))( +)/.exec(text.slice(start, end));
  if (!m || at < start + m[0].length) return null;
  if (!text.slice(start + m[0].length, end).trim()) {
    return { text: text.slice(0, start) + text.slice(start + m[0].length), at: start };
  }
  const marker = m[2] !== undefined ? `${Number(m[2]) + 1}${m[3]}` : m[4];
  const insert = `\n${m[1]}${marker}${m[5]}`;
  return { text: text.slice(0, at) + insert + text.slice(at), at: at + insert.length };
}

function drawThumbs() {
  drawSendButton();
  keepDraft();
  const box = $("thumbs");
  box.replaceChildren();
  box.hidden = !view.images.length && !view.files.length && !attachmentReads.some((r) => r.key === draftKey());
  view.files.forEach((file, i) => {
    if (file.path) { box.append(localFileCard(file, i)); return; }
    const chip = el("span", "file");
    chip.title = `${file.name} · ${file.text.length.toLocaleString()} characters, sent with the message`;
    const type = el("span", "attachment-type");
    type.innerHTML = fileIcon(file.name);
    chip.append(type, el("span", "", file.name),
                el("small", "sub", `Contents · ${file.size ? fileSize(file.size) : file.text.length + " chars"}`));
    const remove = el("button", "", "×");
    remove.type = "button";
    remove.setAttribute("aria-label", `Remove ${file.name}`);
    remove.addEventListener("click", () => { view.files.splice(i, 1); drawThumbs(); input.focus(); });
    chip.append(remove);
    box.append(chip);
  });
  view.images.forEach((image, i) => {
    const figure = el("figure", "image-thumb");
    const preview = el("button", "image-preview");
    preview.type = "button";
    preview.title = image.name + (image.size ? " · " + fileSize(image.size) : "");
    preview.setAttribute("aria-haspopup", "dialog");
    const img = el("img");
    img.src = image.url;
    img.alt = image.name;
    preview.append(img);
    preview.addEventListener("click", viewPicture);
    const remove = el("button", "icon image-remove");
    remove.type = "button";
    remove.title = "Remove";
    remove.setAttribute("aria-label", `Remove the image ${image.name}`);
    remove.append(icon("close"));
    remove.addEventListener("click", () => {
      const [gone] = view.images.splice(i, 1);
      if (gone?.url?.startsWith("blob:")) URL.revokeObjectURL(gone.url);
      drawThumbs();
      input.focus();
    });
    figure.append(preview, remove);
    box.append(figure);
  });
  for (const read of attachmentReads.filter((r) => r.key === draftKey())) {
    const chip = el("span", "file" + (read.error ? " bad" : " reading"));
    chip.append(el("span", "", read.name), el("small", "", read.error || "Reading contents…"));
    const remove = el("button", "", "×");
    remove.type = "button";
    remove.setAttribute("aria-label", `Remove ${read.name}`);
    remove.addEventListener("click", () => {
      read.cancelled = true;
      attachmentReads.splice(attachmentReads.indexOf(read), 1);
      drawThumbs();
    });
    chip.append(remove);
    box.append(chip);
  }
}

// Local file cards keep paths out of the editable message. Only the path goes to the model, not the thumbnail;
// images and text keep their existing content-attachment behavior. Shift-drop explicitly inserts editable paths.
const filePreviews = new WeakMap();
function localFileCard(file, index) {
  const card = el("figure", "file-card");
  card.title = file.path;
  const preview = el("img", "file-card-preview");
  preview.alt = "";
  preview.hidden = true;
  const showPreview = (url) => {
    if (!/^data:image\/png;base64,/.test(url || "")) return;
    preview.onload = () => { preview.hidden = false; };
    preview.onerror = () => { preview.hidden = true; };
    preview.src = url;
  };
  showPreview(file.preview);
  filePreviews.get(file)?.then(showPreview);
  const caption = el("figcaption", "file-card-caption");
  const type = el("span", "file-card-type");
  type.innerHTML = fileIcon(file.name);
  const info = el("div", "file-card-info");
  const ext = (file.name.match(/\.([a-z0-9]{1,10})$/i) || [])[1];
  const meta = el("small", "file-card-meta");
  const details = [ext?.toUpperCase(), Number.isFinite(file.size) ? fileSize(file.size) : ""].filter(Boolean);
  meta.append(el("span", "", "Local file"), document.createTextNode(details.length ? " · " + details.join(" · ") : ""));
  info.append(el("span", "file-card-name file-name", file.name), meta);
  const remove = el("button", "icon file-card-remove");
  remove.type = "button";
  remove.title = "Remove";
  remove.setAttribute("aria-label", `Remove ${file.name}`);
  remove.append(icon("close"));
  remove.addEventListener("click", () => { view.files.splice(index, 1); drawThumbs(); input.focus(); });
  caption.append(type, info, remove);
  card.append(preview, caption);
  return card;
}

// A browser cannot tell the page where a binary file lives. Desktop references never read it as text or upload it.
const TEXT_MAX = 200_000;
const TEXTISH = new RegExp("\\.(txt|md|markdown|rst|log|csv|tsv|json|jsonl|ya?ml|toml|ini|cfg|conf|env|xml|html?|css|"
  + "scss|less|js|mjs|cjs|jsx|ts|tsx|py|rb|go|rs|java|kt|kts|swift|c|h|cc|cpp|hpp|cs|m|mm|php|pl|lua|r|sql|sh|bash|"
  + "zsh|fish|ps1|bat|vue|svelte|tex|bib|diff|patch|proto|graphql|gradle|make|mk|cmake|dockerfile|gitignore|lock)$",
                         "i");
// Match text media types, not substrings: Office ZIP containers also have "openxmlformats" in their MIME type.
const TEXT_MIME =
  /^application\/(?:(?:[\w.-]+\+)?(?:json|xml)|(?:x-)?(?:yaml|toml|javascript|typescript|sh|sql))(?:;|$)/i;
const isText = (file) => /^text\//.test(file.type)
  || TEXT_MIME.test(file.type) || TEXTISH.test(file.name)
  || /^(Makefile|Dockerfile|LICENSE|README|Gemfile|Procfile)$/i.test(file.name);
const pathOf = (file) => (desktop && desktop.pathFor ? desktop.pathFor(file) : "");

const quotePath = (path) => /\s/.test(path) ? JSON.stringify(path) : path;
function insertPaths(paths) {
  const at = input.selectionStart, text = paths.map(quotePath).join(" ");
  const before = input.value.slice(0, at), after = input.value.slice(input.selectionEnd);
  const pad = before && !/\s$/.test(before) ? " " : "";
  setInput(before + pad + text + (after.startsWith(" ") ? "" : " ") + after, (before + pad + text).length + 1);
  grow();
}

const pendingAttachments = () => attachmentReads.filter((r) => r.key === draftKey() && !r.error);
const fileSize = (n) => n < 1000 ? `${n} B` : n < 1e6 ? `${(n / 1000).toFixed(1)} KB` : `${(n / 1e6).toFixed(1)} MB`;
function attach(files, asPaths = false) {
  if (switchingSession()) return;
  const paths = [], key = draftKey(), texts = view.files, images = view.images;
  for (const file of files) {
    const path = pathOf(file);
    if (path && asPaths) { paths.push(path); continue; }
    const image = /^image\/(png|jpeg|gif|webp)$/.test(file.type);
    const text = !/^image\//.test(file.type) && isText(file);
    if (!text && !image) {
      if (path) {
        if (texts.some((f) => f.path === path)) continue;
        const attached = { name: file.name, size: file.size, path };
        texts.push(attached);
        if (desktop?.thumbnailFor) {
          // A slow/unavailable system preview must not block sending, move drafts, or resurrect a removed file.
          const preview = Promise.resolve().then(() => desktop.thumbnailFor(file)).catch(() => "").then((url) => {
            if (texts.includes(attached) && /^data:image\/png;base64,/.test(url || "")) {
              attached.preview = url;
              saveDrafts();
            }
            return url;
          });
          filePreviews.set(attached, preview);
        }
        continue;
      }
      attachmentReads.push({ key, name: file.name, error: "Requires a local file path" });
      toast(`${file.name}: only images and text files go with a message here. Put it in the project and mention `
        + "it with @, or attach it as a local file in the desktop app");
      continue;
    }
    const read = { key, name: file.name || "image", image };
    attachmentReads.push(read);
    const limit = image ? 4e6 : TEXT_MAX;
    if (file.size > limit) { read.error = `Too large · limit ${fileSize(limit)}`; continue; }
    if (image && images.length + pendingAttachments().filter((r) => r.image).length > 8) {
      read.error = "Eight images at most";
      continue;
    }
    const promise = text ? file.text() : new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result));
      reader.onerror = () => reject(new Error("Could not read this image"));
      reader.readAsDataURL(file);
    });
    promise.then((data) => {
      if (read.cancelled) return;
      if (text && data.includes("\u0000")) throw new Error("Not a text file");
      // * A read can outlive folder confirmation or the transfer of that draft to a new session.
      const target = read.key === null ? (text ? texts : images) : (text ? draftFiles : draftImages)[read.key];
      if (text) target.push({ name: file.name, size: file.size, text: data });
      else target.push({ name: read.name, size: file.size, data: data.split(",")[1], url: URL.createObjectURL(file) });
      attachmentReads.splice(attachmentReads.indexOf(read), 1);
    }).catch((err) => { if (!read.cancelled) read.error = err.message || "Could not read this file"; })
      .finally(() => {
        if (read.cancelled) return;
        if (read.key !== null) saveDrafts();
        if (draftKey() === read.key) drawThumbs();
      });
  }
  if (paths.length) { insertPaths(paths); toast("Paths inserted only — file contents are not attached"); }
  drawThumbs();
}

// Keep the existing model-facing representation: local paths, or text contents fenced under their name.
function withFiles(text, files) {
  const blocks = files.map((f) => {
    if (f.path) return quotePath(f.path);
    const longest = Math.max(2, ...[...f.text.matchAll(/`+/g)].map((m) => m[0].length));
    const fence = "`".repeat(longest + 1);
    const lang = (f.name.match(/\.(\w+)$/) || [])[1] || "";
    return `${f.name}:\n${fence}${lang.toLowerCase()}\n${f.text.replace(/\r?\n$/, "")}\n${fence}`;
  });
  return [text, ...blocks].filter(Boolean).join("\n\n");
}

// Images kept with the session (a message's, given back by a rewind) into the input again.
async function attachStored(names) {
  const sid = view.session, key = draftKey(), images = view.images;
  const reads = (names || []).map((name) => ({ name, key, image: true }));
  attachmentReads.push(...reads);
  draftImages[key] = images;
  drawThumbs();
  for (const read of reads) {
    try {
      const response = await fetch(`/api/sessions/${sid}/images/${read.name}`,
                                   { headers: window.freehandAuthHeaders() });
      if (!response.ok) throw new Error("This image could not be read back");
      const blob = await response.blob();
      const data = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result).split(",")[1]);
        reader.onerror = reject;
        reader.readAsDataURL(blob);
      });
      if (!read.cancelled) {
        images.push({ name: read.name, data, size: blob.size, url: URL.createObjectURL(blob) });
        draftImages[key] = images;
        attachmentReads.splice(attachmentReads.indexOf(read), 1);
      }
    } catch { if (!read.cancelled) read.error = "This image could not be read back"; }
    if (draftKey() === key) drawThumbs();
  }
}

function syncOutbox() {
  const box = $("outbox");
  // Keep focused controls and expanded details attached across routine state refreshes.
  for (const node of [...box.children]) if (!view.waiting.includes(node)) node.remove();
  view.waiting.forEach((node, i) => { if (box.children[i] !== node) box.insertBefore(node, box.children[i] || null); });
  box.hidden = !view.waiting.length;
}

function removeWaiting(ev) {
  const byId = ev.queue_id != null || Array.isArray(view.state?.queued_messages);
  const i = view.waiting.findIndex((n) => byId ? ev.queue_id != null && n.dataset.id === ev.queue_id
    : n.dataset.text === ev.text && (!ev.queued || n.dataset.mode !== "queue"));
  if (i !== -1) {
    const note = view.waiting.splice(i, 1)[0];
    note.remove();
    if (view.state) {
      const queued = [...(view.state.queued || [])], at = queued.indexOf(ev.text);
      if (at !== -1) queued.splice(at, 1);
      view.state = { ...view.state, queued };
      if (view.state.queued_messages) {
        view.state.queued_messages = view.state.queued_messages.filter((e) => e.id !== note.dataset.id);
      }
    }
  }
  syncOutbox();
}

function waitingNode(entry) {
  const sid = view.session;
  const node = el("div", "note queued");
  node.dataset.text = entry.text;
  node.dataset.mode = entry.mode || "";
  if (entry.id) node.dataset.id = entry.id;
  const details = el("details"), summary = el("summary");
  const how = entry.mode === "queue" ? "Queued for after this turn" : "Waiting to be sent";
  const message = splitMessageFiles(entry.text);
  const preview = message.text.split("\n")[0]
    || [...message.files, ...(entry.images || [])].map((file) => file.name).join(", ") || "Attached files";
  summary.append(el("span", "queue-preview", preview));
  summary.setAttribute("aria-label", how + ": " + preview);
  details.addEventListener("toggle", () => {
    summary.setAttribute("aria-label", details.open ? "Collapse queued message" : how + ": " + preview);
  });
  details.append(summary);
  const body = el("div", "queue-body", message.text);
  if (message.files.length) body.append(sentFileList(message.files));
  if (entry.images?.length) {
    const pics = el("div", "pics");
    for (const image of entry.images) {
      const img = el("img");
      img.src = image.url || authURL(`/api/sessions/${sid}/queued-images/${image.picture}`);
      img.alt = image.name;
      pics.append(img);
    }
    pics.addEventListener("click", viewPicture);
    body.append(pics);
  }
  details.append(body);
  const back = el("button", "link", "take back");
  back.type = "button";
  back.title = "Back into the input, before the model reads it";
  back.addEventListener("click", guard(async () => {
    back.disabled = true;
    try {
      // Read attachments before withdrawing: a failed read must leave the message safely in the queue.
      const images = await Promise.all((entry.images || []).map(async (image) => {
        if (image.data) return image;
        const response = await fetch(`/api/sessions/${sid}/queued-images/${image.picture}`,
                                     { headers: window.freehandAuthHeaders() });
        if (!response.ok) throw new Error("This image could not be read back");
        const blob = await response.blob();
        const url = await new Promise((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve(String(reader.result));
          reader.onerror = reject;
          reader.readAsDataURL(blob);
        });
        return { name: image.name, data: url.split(",")[1], url, size: blob.size };
      }));
      const result = await api(`/api/sessions/${sid}/unqueue`, { text: entry.text, queue_id: entry.id });
      if (view.session === sid) {
        if (result.state) setState(result.state); else removeWaiting({ text: entry.text, queue_id: entry.id });
        restoreUserMessage(entry.text);
        view.images.push(...images);
        drawThumbs();
        keepDraft();
        focusComposer();
      } else {
        // A navigation during the request must return input to its own conversation, not discard it.
        drafts[sid] = message.text + (drafts[sid] ? "\n\n" + drafts[sid] : "");
        draftFiles[sid] = [...(draftFiles[sid] || []), ...message.files];
        draftImages[sid] = [...(draftImages[sid] || []), ...images];
        draftsTouched.add(sid);
        saveDrafts();
      }
    } finally { back.disabled = false; }
  }));
  node.append(details, back);
  return node;
}

function syncWaiting(state) {
  if (state && !Array.isArray(state.queued_messages) && !Array.isArray(state.queued)) return;
  const entries = state?.queued_messages || (state?.queued || []).map((text) => ({ text }));
  const previous = [...view.waiting];
  view.waiting = entries.map((entry) => {
    const i = previous.findIndex((n) => entry.id ? n.dataset.id === entry.id : n.dataset.text === entry.text);
    return i < 0 ? waitingNode(entry) : previous.splice(i, 1)[0];
  });
  syncOutbox();
}

// * A late failure can restore the submitted draft only if no newer edit has taken its place.
function changedAttachments(current = [], previous = []) {
  return current.length !== previous.length || current.some((item, i) => item !== previous[i]);
}

function saveOriginalDraft(owner, text, images = [], files = []) {
  const { key } = owner;
  if (key === null || (drafts[key] && drafts[key] !== owner.previousText)
      || changedAttachments(draftImages[key], owner.previousImages)
      || changedAttachments(draftFiles[key], owner.previousFiles) || attachmentReads.some((r) => r.key === key)) {
    return false;
  }
  if (text) drafts[key] = text;
  if (images.length) draftImages[key] = images.concat(draftImages[key] || []);
  if (files.length) draftFiles[key] = files.concat(draftFiles[key] || []);
  draftsTouched.add(key);
  saveDrafts();
  if (view.overview) drawSessions();
  return true;
}

async function send(mode = "steer") {
  if (view.composerCollapsed || view.loadingSession || view.state?.legacy) return;
  if (view.opening === false) {
    notice("Select the folder again before sending.");
    return;
  }
  if (view.sending && view.sendNav?.load === sessionLoad) return;
  if (pendingAttachments().length) { toast("Wait for the attached files to finish reading"); return; }
  if (attachmentReads.some((r) => r.key === draftKey() && r.error)) {
    notice("Some attachments could not be added. Remove or reattach the failed files before sending.");
    return;
  }
  const text = input.value.trim();
  if (!text && !view.images.length && !view.files.length) return;
  if (text) rememberSent(text);
  backlog.at = -1;
  notice("");
  hidePopup();
  if (text.startsWith("!")) return runShell(text);
  if (input.value.startsWith("/")) {                 // " /like this" goes to the model as it is
    const ran = runCommand(text);
    if (ran === "ran") { setInput(""); grow(); return; }
    if (ran === "unknown") return;
  }
  // nothing to send it with yet: the way to connect comes first, before any question about the folder, and what
  // was written stays where it is
  if (!view.session && view.overview && view.overview.ready === false) {
    notice(NEEDS_MODEL);
    $("notice").firstChild.dataset.needsModel = "";  // the language of the page may change its words
    connect("chatgpt");
    return;
  }
  // Development windows can load new UI files against an older service that silently ignores mode.
  if (mode === "queue" && !view.overview?.message_modes?.includes("queue")) {
    notice("This running service cannot queue a separate turn. Your message has not been sent. "
      + "Wait for running tasks to finish, then restart the local service; reloading the window is not enough.");
    return;
  }
  const sendNav = { load: sessionLoad, key: draftKey() };
  view.sendNav = sendNav;
  view.sending = true;
  view.sentAt = Date.now();
  const images = view.images, files = view.files;
  const giveBack = () => {
    if (sendNav.key === null && sendNav.load !== sessionLoad) return false;
    if (sendNav.load !== sessionLoad && draftKey() !== sendNav.key) {
      return saveOriginalDraft(sendNav, text, images, files);
    }
    if ((input.value && input.value !== sendNav.previousText)
        || changedAttachments(view.images, sendNav.previousImages)
        || changedAttachments(view.files, sendNav.previousFiles) || pendingAttachments().length) return false;
    view.popupDismissed = null;
    if (text) putInInput(text);
    if (images.length) view.images.unshift(...images);
    if (files.length) view.files.unshift(...files);
    drawThumbs();
    grow();
    return true;
  };
  view.popupDismissed = null;
  input.value = "";
  view.images = [];
  view.files = [];
  drawThumbs();
  grow();
  try {
    const ensured = await ensureSession(sendNav);
    if (!ensured || sendNav.load !== sessionLoad || view.loadingSession || !view.session) {
      if (!giveBack() && sendNav.key !== null) {
        notice("Cancelled; the unsent message could not replace the newer draft.");
      }
      return;
    }
    log.querySelector(".welcome")?.remove();
    view.sentPics = images.length ? images.map((i) => i.url) : null;
    const body = { mode, text: withFiles(text, files), prompt: text,
                   images: images.map(({ name, data }) => ({ name, data })) };
    const sentSession = view.session, sentState = view.state;
    const { result } = await api(at("message"), body);
    if (sendNav.load !== sessionLoad || view.session !== sentSession) return;
    if (result === "queued") {
      view.sentPics = null;
      // New services publish the authoritative queue over SSE, including to other tabs. Never add a
      // receipt from a late HTTP acknowledgement: the model may already have consumed that message.
      if (!Array.isArray(view.state?.queued_messages)) {
        const entry = { text: body.text || "(see the image)", mode, images };
        view.waiting.push(waitingNode(entry));
        syncOutbox();
      }
    } else {
      view.turnStart = Date.now();
      // The event stream can finish a fast turn before its HTTP acknowledgement reaches this window.
      if (view.state === sentState) setState({ ...view.state, busy: true, stopping: false });
      refreshOverview();                             // on the sidebar's list from its first message
      view.relist = true;                             // and again once it is on disk: see model_call
    }
  } catch (err) {
    if (view.sendNav === sendNav) view.sentPics = null;
    if (err.cancelled || sendNav.load !== sessionLoad) {
      const saved = giveBack();
      notice(saved ? `${err.message} Your message was kept as a draft.`
        : `${err.message} Kept the newer draft instead of restoring the unsent message.`);
      return;
    }
    const restored = giveBack();
    notice(restored ? err.message
      : `${err.message} Kept the newer text or attachments instead of restoring the unsent message.`);
    if (/freehand login/.test(err.message)) connect("chatgpt");
  } finally {
    if (view.sendNav === sendNav) {
      view.sendNav = null;
      view.sending = false;
    }
  }
}

const runShell = async (text) => {
  if (view.loadingSession) return;
  const owner = { load: sessionLoad };
  const share = !text.startsWith("!!");
  const command = text.slice(share ? 1 : 2).trim();
  if (!command) {
    notice("Write a command after ! to run it in your shell (!! keeps its output from the model).");
    return;
  }
  // * A command submitted before folder confirmation must leave the destination's saved draft intact.
  const folder = view.openingCwd;
  const pending = folder !== undefined;
  const original = input.value;
  if (pending) { input.value = ""; grow(); }
  try {
    if (!(await ensureSession(owner))) {
      if (pending && owner.load === sessionLoad && view.openingCwd === folder && input.value === "") {
        input.value = original;
        grow();
      }
      return;
    }
    if (owner.load !== sessionLoad || view.loadingSession || !view.session) return;
    owner.key = view.session;
    if (!pending && input.value.trim() === text) {
      view.popupDismissed = null;
      input.value = "";
      grow();
    }
    log.querySelector(".welcome")?.remove();
    await api(at("shell"), { command, share });
  } catch (err) {
    if (owner.key) {
      const current = owner.key === draftKey();
      // * A leading ! would turn newer draft text into part of the shell command.
      if (current ? input.value.trim() : !saveOriginalDraft(owner, text)) {
        notice(`${err.message} (The command is kept in ↑ history.)`);
        return;
      }
      if (current) {
        putInInput(text);
        keepDraft();
      }
    }
    notice(err.message);
  }
};

// What typing "/" offers. Each does its thing here, in the page; nothing of it goes to the model.
const COMMANDS = [
  ["/new", "start a new session in this folder", () => clearSession()],
  ["/model", "switch the model", () => pickModelAndEffort()],
  ["/effort", "reasoning effort", () => pickEffort($("model"))],
  ["/diff", "what the files changed since your last message", () => showChanges()],
  ["/undo", "put the files back as they were before your last message", () => undo()],
  ["/rewind", "go back to before one of your messages", () => pickRewind()],
  ["/context", "look inside the model's context", () => showContext()],
  ["/rename", "give this session a title",
   () => (view.session ? renameSession(view.session, view.state.title) : toast("there is no session yet"))],
  ["/export", "save this session as a web page",
   () => (view.session ? void exportSession(view.session) : toast("there is no session yet"))],
  ["/copy", "copy the model's last reply", () => copyLast()],
  ["/pin", "pin this session to the top of its project, or unpin it",
   () => (view.session ? flagSession(view.session, "pinned", !view.state.pinned) : toast("there is no session yet"))],
  ["/archive", "archive this session (search still finds it)",
   () => (view.session ? flagSession(view.session, "archived", !view.state.archived)
     : toast("there is no session yet"))],
  ["/skills", "the skills a session here is told about", () => openSettings("skills")],
  ["/login", "sign in, or add an API key", () => openSettings("account")],
  ["/settings", "theme, notifications and the rest", () => openSettings("defaults")],
  ["/help", "keys and commands", () => help()],
];

// "ran", "unknown" (said so, the text stays in the input), or "message": a command that is a message (the server
// puts in its text), or a path such as /usr/local/bin, sent as it is.
function runCommand(text) {
  const name = text.split(/\s/)[0];
  const found = COMMANDS.find((c) => c[0] === name);
  if (found) { found[2](); return "ran"; }
  if (view.commands.some((c) => `/${c.name}` === name.toLowerCase())) return "message";
  const skill = name.match(/^\/([a-z0-9][a-z0-9_-]{0,39})(?![\p{L}\p{N}_/\\-]|\.[\p{L}\p{N}_/\\-]|:[/\\])/iu);
  if (skill && view.commands.some((c) => c.kind === "skill" && c.name === skill[1].toLowerCase())) return "message";
  if (name.slice(1).includes("/") || name === "/") return "message";
  const near = [...COMMANDS.map((c) => c[0]), ...view.commands.map((c) => `/${c.name}`)]
    .find((c) => c.slice(1, 3) === name.slice(1, 3));
  notice(`${name} is not a command here${near ? ` (${near}?)` : ""}. Type / to see them; `
    + "start with a space to send it to the model as it is.");
  return "unknown";
}

let fileQuery = 0, fileSuggestPending = false;
function showPopup(items, pick) {
  if (items.length) window.freehandSuggestions?.cancel();
  const popup = $("popup");
  view.popupItems = items;
  view.popupPick = pick;
  view.popupAt = Math.min(view.popupAt, Math.max(items.length - 1, 0));
  popup.replaceChildren();
  popup.hidden = !items.length;
  items.forEach((item, i) => {
    const button = el("button", i === view.popupAt ? "on" : "");
    button.type = "button";
    button.setAttribute("role", "option");
    button.setAttribute("aria-selected", String(i === view.popupAt));
    button.append(el("span", "k", item.key), el("span", "d", item.detail || ""));
    button.addEventListener("mousedown", (event) => { event.preventDefault(); pick(item); });
    popup.append(button);
  });
  popup.querySelector(".on")?.scrollIntoView({ block: "nearest" });
}

function hidePopup() {
  fileQuery += 1;
  fileSuggestPending = false;
  $("popup").hidden = true;
  view.popupItems = [];
  view.popupAt = 0;
}

const inputCaret = () => input.selectionStart === input.selectionEnd ? input.selectionStart : -1;

function slashToken() {
  if (inputCaret() < 0 || /^[!\s]/.test(input.value)) return null;
  const before = input.value.slice(0, input.selectionStart);
  const slash = before.match(/(?:^|[\s([{'“‘«"])(\/[\w-]*)$/);
  if (!slash) return null;
  const after = input.value.slice(input.selectionStart);
  const suffix = after.match(/^[\w-]*/)[0];
  if (/^(?:[\p{L}\p{N}_/\\:]|\.[\p{L}\p{N}_/\\-])/u.test(after.slice(suffix.length))) return null;
  return { start: before.length - slash[1].length, word: slash[1], token: slash[1] + suffix };
}

function syncSlashPopup() {
  if (view.popupDismissed === input.value) return;
  if (view.settingInput || document.activeElement !== input || view.popupCaret === inputCaret()) return;
  view.popupCaret = inputCaret();
  if (slashToken()) suggest();
  else if (view.popupItems.length || fileSuggestPending) hidePopup();
}

async function suggest() {
  const mine = ++fileQuery, draft = draftKey();
  fileSuggestPending = false;
  view.popupCaret = inputCaret();
  if (view.popupCaret < 0 || input.value.startsWith("!")) { hidePopup(); return; }
  const slash = slashToken();
  if (slash) {
    const rawWord = slash.word, word = rawWord.toLowerCase(), start = slash.start;
    const page = start ? [] : COMMANDS;
    const items = [...page.filter((c) => c[0].startsWith(rawWord)).map(([key, detail, run]) => ({ key, detail, run })),
                   ...view.commands.filter((c) => (!start || c.kind === "skill")
                     && `/${c.name}`.toLowerCase().startsWith(word))
                     .map((c) => ({ key: `/${c.name}`, detail: c.description, message: true }))];
    showPopup(items, (item) => {
      const current = slashToken();
      hidePopup();
      if (!current || current.start !== start || current.word !== slash.word || current.token !== slash.token
          || draft !== draftKey()) return;
      const rest = input.value.slice(current.start + current.token.length);
      if (item.message) {
        const prefix = input.value.slice(0, current.start) + item.key;
        setInput(prefix + (rest || " "), prefix.length + (!rest || /^\s/.test(rest) ? 1 : 0));
        grow();
        return;
      }
      if (rest && !/^\s/.test(rest)) return;
      // the command's word goes; what was written after it stays
      setInput(rest.replace(/^\s+/, ""), 0);
      grow();
      item.run();
    });
    return;
  }
  const before = input.value.slice(0, input.selectionStart);
  const mention = before.match(/(^|\s)@([^\s@]*)$/);
  const workdir = view.state?.cwd || view.cwd;
  if (mention && workdir) {
    fileSuggestPending = true;
    const { files } = await api(`/api/files?cwd=${encodeURIComponent(workdir)}&q=${encodeURIComponent(mention[2])}`)
      .catch(() => ({ files: [] }));
    if (mine !== fileQuery) return;
    fileSuggestPending = false;
    if (draft !== draftKey() || document.activeElement !== input
        || input.value.slice(0, input.selectionStart) !== before) return;
    showPopup(files.map((f) => ({ key: f })), (item) => {
      const start = before.length - mention[2].length - 1;
      setInput(input.value.slice(0, start) + item.key + " " + input.value.slice(input.selectionStart),
               start + item.key.length + 1);
      hidePopup();
      grow();
    });
    return;
  }
  hidePopup();
}

function copyLast() {
  if (view.replaying || view.partialLog || view.loadingSession) return;
  const says = log.querySelectorAll(".say:not(.think)");
  if (says.length) copy(says[says.length - 1].dataset.raw || says[says.length - 1].textContent, "reply copied");
  else toast("nothing to copy yet");
}

function help() {
  openDialog((box, done) => {
    box.append(el("h2", "", "Keys and commands"));
    const list = el("div", "list");
    const rows = [["Enter", "send; while working, steer"], [`${MOD}Enter`, "queue until the current turn finishes"],
      ["Shift+Enter", "a new line"],
                  ["↑ ↓", "what you sent before"], ["Esc", "stop the model; close a menu or panel"],
                  [NEW_KEY, "new session"], [`${MOD}K`, "sessions, projects and actions"],
                  [`${MOD}B`, "show or hide the sidebar"],
                  [`${MOD},`, "settings"], [`${MOD}/`, "this list"], ["F2", "rename this session"],
                  ...(desktop ? [[`${MOD}F`, "find in this conversation"]] : []),
                  ["@", "mention a file"], ["!command", "run in your own shell and share it"],
                  ["!!command", "run without sharing"], ...COMMANDS.map(([k, d]) => [k, d]),
                  ...view.commands.map((c) => [`/${c.name}`, `${c.description} (sent to the model)`])];
    for (const [key, detail] of rows) {
      const row = el("button");
      row.type = "button";
      row.append(el("span", "k", key), el("span", "d", detail));
      list.append(row);
    }
    box.append(list);
    const row = el("div", "row");
    const ok = el("button", "btn ink", "Close");
    ok.addEventListener("click", () => done(null));
    row.append(ok);
    box.append(row);
  });
}

// ---- model and effort ---------------------------------------------------------------------------------------------
// Before there is a session, what is picked is kept here and set when the first message makes one: picking a model
// does not start a session (nor ask whether the folder is trusted).
const nextModel = () => ({ model: view.next?.model || view.overview?.model,
                           reasoning_effort: view.next?.reasoning_effort || view.overview?.reasoning_effort });
const chooseNext = (key, value, scope) => {
  view.next = { ...(view.next || {}), [key]: value };
  if (key === "model") view.next.models_scope = scope ?? view.overview?.models_scope;
  keep("next", view.next);
  drawModel();
};

// One panel from the chip, as model pickers go: a search, the models, and the reasoning effort under them. It opens
// at once with the list fetched last (the server keeps it too: a gateway's takes seconds), and a fresh list, fetched
// as it opens, takes its place.
const fetchModels = () => (view.session ? api(at("models"))
  : api(withCwd("/api/models")).then((got) => ({ ...got, current: nextModel().model })));

const modelsScope = () => (view.session ? view.state?.pending_models_scope || view.state?.models_scope
  : view.overview?.models_scope);
const modelsContext = () => JSON.stringify([view.session, modelsScope()]);

function syncModels() {
  const context = modelsContext();
  if (view.modelsContext === context) return false;
  view.modelsContext = context;
  view.models = null;
  view.modelEfforts = null;
  view.modelsError = null;
  view.modelsLoading = null;
  if (document.querySelector(".pop.models")) closeMenus();
  return true;
}

function prefetchModels() {
  if (view.state?.legacy) return Promise.resolve();
  syncModels();
  if (view.modelsLoading) return view.modelsLoading;
  const context = view.modelsContext, scope = modelsScope();
  // A response can arrive after switching away and back; only this context's latest request may fill its list.
  const current = () => view.modelsLoading === loading && modelsContext() === context;
  const loading = fetchModels()
    .then((got) => {
      if (!current()) return;
      if (got.models_scope && got.models_scope !== scope) {
        refreshOverview();                           // the default connection changed while discovery was in flight
        return;
      }
      view.models = got.models || [];
      view.modelEfforts = got.efforts || {};
      view.modelsError = null;
    })
    .catch((err) => { if (current() && !view.models) view.modelsError = err.message; })
    .finally(() => { if (view.modelsLoading === loading) view.modelsLoading = null; });
  view.modelsLoading = loading;
  return loading;
}

const modelNow = () => (view.state ? view.state.pending?.model || view.state.model : nextModel().model);

// Recent and favorite models are kept per connection: one model ID on two services is two different choices.
// The lists kept before, one for every connection, are what a connection shows until its own list is first
// written, so nothing starred disappears; from then on each connection's lists are its own.
const MODEL_LISTS = { recent: ["freehand.recentByConnection", "freehand.recentModels"],
                      favorites: ["freehand.favoritesByConnection", "freehand.favoriteModels"] };
const pickerConnection = () => (view.state ? view.state.pending?.connection_id || view.state.connection
  : view.overview?.connection) || "current";
const modelLists = (kind) => {
  const all = recall(MODEL_LISTS[kind][0], {});
  return all && typeof all === "object" && !Array.isArray(all) ? all : {};
};
const modelList = (kind, connection = pickerConnection()) => {
  const own = modelLists(kind)[connection];
  const names = Array.isArray(own) ? own : recall(MODEL_LISTS[kind][1], []);
  return Array.isArray(names) ? names.filter((name) => typeof name === "string") : [];
};
const keepModelList = (kind, connection, names) => {
  keep(MODEL_LISTS[kind][0], { ...modelLists(kind), [connection]: names });
};

const rememberModel = (picked, connection = pickerConnection()) => {
  const recent = modelList("recent", connection).filter((n) => n !== picked);
  keepModelList("recent", connection, [picked, ...recent].slice(0, 8));
};

async function savePickerChoice(key, value, scope = modelsScope()) {
  const load = sessionLoad;
  if (view.streamReady) await view.streamReady;
  if (load !== sessionLoad || !view.session) return false;
  const result = await api(at("config"), { key, value, models_scope: scope });
  if (load !== sessionLoad || result.state.id !== view.session) return false;
  // * The stream can already have reported a failed or completed handoff while this request was in flight.
  if (view.lastStateEvent?.id === view.session && view.lastStateEvent.seq > result.seq) return false;
  setState(result.state);
  return true;
}

const chooseModel = guard(async (picked) => {
  closeMenus();
  input.focus();                                      // back to writing the message the model was picked for
  const before = effortNow();
  if (!view.session) {
    chooseNext("model", picked);
    const fitted = fitEffort(before, effortsFor(picked));
    if (fitted !== before) chooseNext("reasoning_effort", fitted);
    toast(`model: ${picked}, for this new session${effortChange(before, picked)}`);
  } else if (picked !== modelNow() || view.state.pending?.model) {
    if (!await savePickerChoice("model", picked)) return;
    toast((view.state.busy ? `model: ${picked}, from your next message` : `model: ${picked}`)
      + (view.state.busy ? "" : effortChange(before, picked)));
  }
  rememberModel(picked);
});

// Picking another connection's model on the new-session page makes that connection the default, as Settings'
// "Make default" does, and keeps the picked model pending for the first message. A connection that has no default
// model (the server's own rule: its saved model, or the provider's default) is activated with the picked model in
// one request; the server sets only the model on the stored profile, so edits made elsewhere are never overwritten.
const chooseConnectionModel = guard(async (connection, model) => {
  if (view.session) {
    const route = { connection_id: connection.id, model };
    if (!await savePickerChoice("route", route, connection.models_scope)) return;
    closeMenus();
    rememberModel(model, connection.id);
    toast(view.state.busy ? `Next message in this conversation: ${connection.name} · ${model}`
      : `This conversation: ${connection.name} · ${model}`);
    input.focus();
    return;
  }
  const hasDefault = Boolean(connection.config.model || connection.default_model);
  await api("/api/workbench/connection", { operation: "activate", id: connection.id,
    ...(hasDefault ? {} : { model }) });
  closeMenus();
  const data = await loadOverview();                // the new default's models and scope, before the pick is set
  chooseNext("model", model, data.models_scope);    // the pick's own answer: a newer reload cannot take it away
  rememberModel(model, connection.id);
  toast(hasDefault ? `New conversations will use ${connection.name} with ${model}`
    : `Saved ${model} as ${connection.name}'s default; new conversations will use ${connection.name}`);
  input.focus();
});

const setEffort = guard(async (effort) => {
  if (!view.session) chooseNext("reasoning_effort", effort);
  else if (!await savePickerChoice("reasoning_effort", effort)) return;
  input.focus();
});
const effortNow = () => (view.state ? view.state.pending?.reasoning_effort || view.state.reasoning_effort
  : nextModel().reasoning_effort);
// The efforts a model takes at this service. The server lists them for the open session's model, the default one
// and every listed model; any other name (typed, or behind a gateway) is offered every level but "none".
function effortsFor(model) {
  if (view.state && model === modelNow() && view.state.efforts) return view.state.efforts;
  if (view.modelEfforts?.[model]) return view.modelEfforts[model];
  if (!view.state && model === view.overview?.model && view.overview?.efforts) return view.overview.efforts;
  return view.overview?.default_efforts || ["low", "medium", "high", "xhigh", "max"];
}
// Said, not done quietly: a model that does not take the effort set gets the nearest one it does.
function effortChange(before, model) {
  const after = effortNow(), offered = effortsFor(model);
  if (!before || !after || after === before || !offered.length) return "";
  return ` · reasoning effort ${effortName(before)} → ${effortName(after, offered)} (${model} takes `
    + `${offered.map((e) => effortName(e, offered)).join(", ")})`;
}

function pickModelAndEffort() {
  if (view.state?.legacy) return;
  syncModels();
  const anchor = $("model");
  if (toggleMenuClosed(anchor)) return;
  closeMenus();
  view.menuFrom = anchor;
  anchor.setAttribute("aria-expanded", "true");
  const pop = el("div", "pop models");
  pop.setAttribute("role", "dialog");
  pop.setAttribute("aria-label", "Model and reasoning effort");
  const search = el("input");
  search.type = "search";
  search.placeholder = "Search models";
  search.setAttribute("aria-label", "Search models");
  search.autocomplete = "off";
  // * The active row names its service so keyboard users can distinguish models with the same ID.
  search.setAttribute("role", "combobox");
  search.setAttribute("aria-expanded", "true");
  search.setAttribute("aria-autocomplete", "list");
  search.setAttribute("aria-controls", "model-list");
  const list = el("div", "model-list");
  list.id = "model-list";
  list.setAttribute("role", "listbox");
  list.setAttribute("aria-label", "Models");
  const groups = el("div", "model-groups");        // appended (role, label and all) only when there are groups
  groups.id = "model-groups";
  let shown = [], at = -1, lastQuery = null, seq = 0;
  let groupOrder = [];                                // the other saved connections, in the overview's order
  let mainName = "";                                  // the default connection's name, once groups are shown
  const groupData = new Map();                        // connection id -> what its group shows, once it answered
  // a star on each model, as bookmarks have it: on the row under the pointer, and kept in sight once starred.
  // From the keyboard, Mod-D stars the highlighted one.
  // Each connection has its own stars: a group row's are that connection's, the list above the one it runs on.
  const starredOn = (connection) => new Set(modelList("favorites", connection?.id ?? pickerConnection()));
  const toggleFavorite = (name, connection = null) => {
    const id = connection?.id ?? pickerConnection(), favorites = starredOn(connection);
    if (favorites.has(name)) favorites.delete(name); else favorites.add(name);
    keepModelList("favorites", id, [...favorites]);
    draw();
    // back to the row that was clicked, not to another connection's row that lists the same model id
    at = shown.findIndex((row) => row.name === name && row.connection === connection);
    mark();
    search.focus();
  };
  // A connection's models with its favorites first, then the ones it used last, then the rest in listed order.
  const ordered = (connection, available) => {
    const favorites = [...starredOn(connection)].filter((name) => available.has(name));
    const recent = modelList("recent", connection?.id ?? pickerConnection()).filter((name) => available.has(name));
    return [...new Set([...favorites, ...recent, ...available])];
  };
  const mark = () => {
    const buttons = [...list.querySelectorAll("button"), ...groups.querySelectorAll("button")];
    buttons.forEach((b, i) => {
      b.classList.toggle("on", i === at);
      if (i === at) b.scrollIntoView({ block: "nearest" });
    });
    const active = at >= 0 ? buttons[at] : null;
    if (active) search.setAttribute("aria-activedescendant", active.id);
    else search.removeAttribute("aria-activedescendant");
  };
  // One row shape for the default list and every group, so the search, the stars and the keyboard behave the same
  // across them. A group row carries its connection and is never marked current: exactly one row is.
  const modelRow = (name, listed, connection, index) => {
    const now = modelNow();
    const current = !connection && name === now;
    const button = el("button", current ? "current" : "");
    button.id = `model-option-${index}`;
    button.type = "button";
    button.tabIndex = -1;
    button.setAttribute("role", "option");
    button.setAttribute("aria-selected", String(current));
    if (connection) button.dataset.connection = connection.id;
    button.append(listed ? modelName(name, modelLabel(name)) : el("span", "name", `Use “${name}”`));
    if (current) button.append(icon("check"));        // by the name, so the sources stay in one column
    const source = listed ? modelSource(name) : "";
    if (source) button.append(el("span", "source", source));
    button.title = name;
    if (listed) {                                     // a name only typed is not one to keep
      const starred = starredOn(connection).has(name);
      const star = el("span", starred ? "star on" : "star");
      star.title = `${starred ? "Remove from favorites" : "Add to favorites"} (${MOD}D)`;
      star.append(icon("star"));
      button.append(star);
    }
    button.addEventListener("click", (event) => {
      if (event.target.closest(".star")) toggleFavorite(name, connection);
      else if (connection) chooseConnectionModel(connection, name);
      else chooseModel(name);
    });
    button.addEventListener("pointermove", () => {
      const i = [...list.querySelectorAll("button"), ...groups.querySelectorAll("button")].indexOf(button);
      if (at !== i) { at = i; mark(); }
    });
    return button;
  };
  const draw = () => {
    const typed = search.value.trim(), q = typed.toLowerCase(), now = modelNow();
    // The highlighted row's identity (name and connection) survives a redraw with the same query, so a late
    // group answer cannot move it. On the first draw and whenever the query changed the initial rule runs: an
    // exact id a group lists first (over the default list's first match), otherwise the first match of the
    // query, otherwise the default connection's current model.
    const queryChanged = lastQuery !== q;
    const prev = !queryChanged && at >= 0 && at < shown.length ? shown[at] : null;
    const matches = (name) => `${name} ${modelLabel(name)}`.toLowerCase().includes(q);
    list.replaceChildren();
    const available = new Set(view.models || []);
    // Where discovery is unavailable, the configured model and explicitly typed names still work, not global history.
    if (view.models && !view.models.length && now) available.add(now);
    const favorites = starredOn(null);
    const recent = modelList("recent").filter((name) => available.has(name));
    // With other connections' groups below, this list is one more group: named for its connection and ordered
    // like the others, as Favorites/Recent/All models headings would read as every connection's.
    const grouped = groupOrder.length > 0;
    if (grouped && !view.session) {
      const heading = el("h3", "model-heading");
      heading.append(mainName, " · ", el("span", "", "Default"));
      list.append(heading);
    } else if (grouped) {
      list.setAttribute("aria-label", mainName);
      list.append(el("h3", "current-connection", mainName));
    }
    if (!view.models) list.append(el("p", "empty", view.modelsError || "Loading models…"));
    shown = ordered(null, available).filter(matches).map((name) => ({ name, connection: null }));
    if (typed && !shown.length) shown.push({ name: typed, connection: null });
    // A deliberate custom ID, never an advertised service model, still applies to the default connection.
    let section = "";
    shown.forEach((row, i) => {
      const name = row.name, listed = available.has(name);
      const group = listed && favorites.has(name) ? "Favorites" : recent.includes(name) ? "Recent" : "All models";
      if ((!grouped || view.session) && group !== section) {
        list.append(el("h3", "model-heading", group));
        section = group;
      }
      list.append(modelRow(name, listed, null, i));
    });
    if (view.models && !view.models.length && !typed) {
      list.append(el("p", "empty", "This service does not list its models. Type a model's name to use it."));
    }
    // The same filter over the other connections' groups, each fetched on its own below. Groups are drawn in the
    // order their answers arrived, the still-loading ones below: a late answer appends its rows, it never inserts
    // them above rows already shown (a click aimed at one row then cannot land on another).
    groups.replaceChildren();
    const settled = groupOrder.filter((connection) => groupData.get(connection.id)?.state !== "loading");
    settled.sort((x, y) => groupData.get(x.id).seq - groupData.get(y.id).seq);
    const loading = groupOrder.filter((connection) => groupData.get(connection.id)?.state === "loading");
    const order = [...settled, ...loading];
    order.forEach((connection) => {
      const data = groupData.get(connection.id);
      const group = el("div", "model-group");
      group.setAttribute("role", "group");
      if (data.state === "loading") {
        group.append(el("p", "empty", "Loading models…"));
      } else if (data.state === "setup") {
        group.append(el("p", "empty", "Add a key or sign in under Settings → Models."));
      } else if (data.state === "error") {
        group.append(el("p", "empty", data.message));   // the server's message, not a silent disappearance
        if (view.session && connection.current && matches(connection.current)) {
          group.append(modelRow(connection.current, true, connection, shown.length));
          shown.push({ name: connection.current, connection });
        }
      } else {
        const listed = new Set(data.models);
        if (!listed.size && data.current) listed.add(data.current);
        group.append(...ordered(connection, listed).filter(matches).map((name) => {
          const index = shown.length;
          shown.push({ name, connection });
          return modelRow(name, listed.has(name), connection, index);
        }));
        if (!data.models.length && !q) group.append(el("p", "empty", "This connection lists no models."));
      }
      if (!group.childElementCount) return;              // the search filtered the group out, heading included
      const heading = el("h3", "model-heading", connection.name);
      heading.id = `model-group-${connection.id}`;      // the group is named by its heading, so a screen reader
      group.prepend(heading);                            // tells apart the same model id in different groups
      group.setAttribute("aria-labelledby", heading.id);
      groups.append(group);
    });
    // The highlight is the row it was on (name and connection) across same-query redraws. Otherwise — the query
    // changed, the row is gone, or nothing was highlighted yet — the initial rule: a namesake in another
    // connection's group is never what Enter picks right after opening the panel.
    at = prev ? shown.findIndex((row) => row.name === prev.name && row.connection === prev.connection) : -1;
    if (at < 0) {
      // An exact id the default connection lists keeps main's behaviour (Enter picks it there); only without
      // one does an exact id another connection lists win — still over "Use “id”" and prefix matches.
      const exactMain = q ? shown.findIndex((row) => !row.connection && available.has(row.name)
        && row.name.toLowerCase() === q) : -1;
      const exactGroup = q ? shown.findIndex((row) => row.connection && row.name.toLowerCase() === q) : -1;
      if (exactMain >= 0) at = exactMain;
      else if (exactGroup >= 0) at = exactGroup;
      else {
        const first = shown.findIndex((row) => !row.connection);
        at = q ? (shown.length ? 0 : -1)
          : Math.max(shown.findIndex((row) => row.name === now && !row.connection), first >= 0 ? first : -1);
      }
    }
    lastQuery = q;
    mark();
  };
  search.addEventListener("input", draw);
  search.addEventListener("keydown", (event) => {
    if (event.isComposing) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (shown.length) at = (at + (event.key === "ArrowDown" ? 1 : shown.length - 1)) % shown.length;
      mark();
    } else if (event.key === "Enter") {
      event.preventDefault();
      const pick = shown[at];
      if (pick) {
        if (pick.connection) chooseConnectionModel(pick.connection, pick.name);
        else chooseModel(pick.name);
      }
    } else if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "d") {
      event.preventDefault();
      const button = [...list.querySelectorAll("button"), ...groups.querySelectorAll("button")][at];
      if (shown[at] && button?.querySelector(".star")) toggleFavorite(shown[at].name, shown[at].connection);
    }
  });
  const efforts = el("div", "efforts");
  efforts.append(el("span", "sub", "Reasoning effort"));
  {
    const row = el("div", "seg");
    row.setAttribute("role", "group");
    row.setAttribute("aria-label", "Reasoning effort");
    const offered = effortsFor(modelNow());
    if (!offered.length) row.append(el("span", "sub", "Set by the model"));
    for (const effort of offered) {
      const button = el("button", effort === effortNow() ? "on" : "", effortName(effort, offered));
      button.type = "button";
      button.setAttribute("aria-pressed", String(effort === effortNow()));
      button.addEventListener("click", () => { closeMenus(); setEffort(effort); });
      row.append(button);
    }
    efforts.append(row);
  }
  pop.append(search, list, efforts);
  const place = () => {
    const box = anchor.getBoundingClientRect();
    const room = Math.max(box.top, innerHeight - box.bottom) - 16;
    if (groupOrder.length) {
      // With groups, both boxes share the room: the list keeps at least 120px and the groups get the rest, up to
      // 220px. Their heights are fixed from here on, so the panel's size and position stay put while the groups
      // load and answers only fill the reserved space.
      const fixed = pop.offsetHeight - list.offsetHeight - groups.offsetHeight;
      const budget = room - fixed;
      groups.style.height = `${Math.max(0, Math.min(220, budget - 120))}px`;
      list.style.maxHeight = `${Math.max(120, Math.min(340, budget - groups.offsetHeight))}px`;
    } else {
      list.style.maxHeight = `${Math.max(120, Math.min(340, room - (pop.offsetHeight - list.offsetHeight)))}px`;
    }
    const below = box.bottom + 6 + pop.offsetHeight < innerHeight;
    const left = Math.min(Math.max(box.right - pop.offsetWidth, 8), innerWidth - pop.offsetWidth - 8);
    pop.style.left = `${left}px`;
    pop.style.top = `${below ? box.bottom + 6 : Math.max(box.top - pop.offsetHeight - 6, 8)}px`;
    growFrom(pop, box, left, below);
  };
  draw();
  document.body.append(pop);
  place();
  search.focus({ preventScroll: true });
  watchMenu(pop, anchor);
  prefetchModels().then(() => { if (pop.isConnected) { draw(); place(); } });
  {
    // The other saved connections' models, one request per connection so a slow one does not hold the others
    // back — the default list's own request included. Only this panel's latest answers are drawn (guarded like
    // prefetchModels is), so an answer arriving after the panel was closed or reopened, or after the context
    // changed, is dropped.
    const context = modelsContext();
    const loadGroups = async () => {
      const current = () => pop.isConnected && modelsContext() === context;
      const appendGroups = () => {
        groups.setAttribute("role", "listbox");
        groups.setAttribute("aria-label", "Other connections' models");
        pop.insertBefore(groups, efforts);
        search.setAttribute("aria-controls", "model-list model-groups");
      };
      let overview;
      try {
        overview = await api(view.session ? `/api/sessions/${view.session}/connections` : "/api/workbench/connections");
      } catch (err) {
        if (current()) {
          appendGroups();
          groups.append(el("p", "empty", err.message));
          place();
        }
        return;
      }
      if (!current()) return;
      // * An edited profile can share the session's ID while pointing to a different endpoint.
      const main = (overview.items || []).find((item) => view.session
        ? item.models_scope === modelsScope() : item.id === overview.active);
      const others = (overview.items || []).filter((item) => item !== main && !item.warning);
      if (!others.length) return;                     // one connection: the panel is exactly as before
      mainName = main?.name || view.state?.service || "Current connection";
      groupOrder = others;
      if (view.session) {
        efforts.append(el("span", "sub", "Your next message shares this conversation with the selected service."));
      }
      others.forEach((connection) => {
        // Without credentials its list cannot be fetched — except an OpenAI-compatible service, which lists
        // without a key (the same rule ui._fetch_models uses; its route error, if any, shows inline).
        const canList = connection.can_list ?? (connection.credential?.ready
          || connection.config.provider === "openai-chat");
        groupData.set(connection.id, canList ? { state: "loading" } : { state: "setup", seq: seq++ });
      });
      appendGroups();
      draw();
      place();
      others.forEach((connection) => {
        if (groupData.get(connection.id).state !== "loading") return;
        const own = () => current() && groupData.get(connection.id)?.state === "loading";
        fetchConnectionModels(connection.id, connection.models_scope).then((got) => {
          if (!own()) return;
          groupData.set(connection.id, { state: "ready", models: got.models || [], current: got.current,
                                         seq: seq++ });
          draw();                                      // the layout is fixed: answers only fill their group's rows
        }).catch((err) => {
          if (!own()) return;
          groupData.set(connection.id, { state: "error", message: err.message, seq: seq++ });
          draw();
        });
      });
    };
    loadGroups();
  }
}

function pickEffort(anchor) {
  const offered = effortsFor(modelNow());
  if (!offered.length) { toast(`The reasoning effort of ${modelNow()} is set by the model`); return; }
  popMenu(anchor, ["reasoning effort", ...offered.map((effort) => [
    effortName(effort, offered).toLowerCase() + (effort === effortNow() ? "  ✓" : ""), () => setEffort(effort)])]);
}

// ---- the drawer: changes, context ---------------------------------------------------------------------------------
let drawerFocusFrom = null;
function openDrawer(kind, title, tools, body) {
  if (!view.drawer) drawerFocusFrom = document.activeElement;
  const reading = readingPosition();
  if (view.drawer === "files" && kind !== "files") savePreviewScroll();
  if (view.drawer !== kind) drawerRequest++;
  view.drawer = kind;
  $("drawer-title").textContent = title;
  $("drawer-tools").replaceChildren(...tools);
  const container = $("drawer-body");
  if (kind === "files") {
    // Replace the header without moving the still-connected document host (PDF viewers reload on reparenting).
    for (const node of [...container.childNodes]) if (!body.includes(node)) node.remove();
    body.forEach((node, i) => { if (container.childNodes[i] !== node) container.insertBefore(node,
      container.childNodes[i] || null); });
  } else container.replaceChildren(...body);
  $("drawer").classList.toggle("document-preview", kind === "files");
  $("drawer-body").scrollTop = 0;
  $("drawer").hidden = false;
  $("app").classList.add("drawer");
  window.freehandPanels?.drawTabs(kind);
  restoreReading(reading);
  $("app").classList.remove("nav");
  drawSideButtons();
}

// an empty panel says what would be there, and how it gets there, in the middle of the space it would fill
function panelEmpty(glyph, title, detail, ...actions) {
  const box = el("div", "panel-empty");
  const mark = el("span", "mark");
  mark.append(icon(glyph));
  box.append(mark, el("h3", "", title));
  if (detail) box.append(el("p", "", detail));
  if (actions.length) {
    const row = el("div", "actions");
    row.append(...actions);
    box.append(row);
  }
  return box;
}

function closeDrawer() {
  const returnFocus = $("drawer").contains(document.activeElement);
  const reading = readingPosition();
  if (view.drawer === "files") savePreviewScroll();
  drawerRequest++;
  view.drawer = null;
  view.drawerCommit = null;
  $("drawer").hidden = true;
  $("app").classList.remove("drawer", "nav");
  window.freehandPanels?.drawTabs(null);
  restoreReading(reading);
  drawSideButtons();
  if (returnFocus) {
    const target = drawerFocusFrom?.isConnected && drawerFocusFrom.checkVisibility()
      && drawerFocusFrom !== document.body ? drawerFocusFrom : document.querySelector(".panel-toggle");
    target?.focus({ preventScroll: true });
  }
  drawerFocusFrom = null;
}

// Overview counts use the same checkpoint as Undo and the Changes panel, not the repository's working-tree count.
const since = (label) => (label ? `since “${label.length > 60 ? label.slice(0, 59) + "…" : label}”`
  : "since your last message");
let changesRequest = 0;
function setChanges(data) {
  changesRequest += 1;
  view.changes = data;
  dispatchEvent(new Event("freehand-changes"));
}
const refreshChanged = guard(async () => {
  changesAbort?.abort();
  changesAbort = null;
  if (view.loadingSession) return;
  if (!view.session) { setChanges(null); return; }
  const load = sessionLoad, request = ++changesRequest;
  const controller = typeof AbortController === "function" ? new AbortController() : null;
  changesAbort = controller;
  const data = await api(at("changes"), undefined, { signal: controller?.signal }).catch(() => ({ files: [] }));
  if (changesAbort === controller) changesAbort = null;
  if (load !== sessionLoad || request !== changesRequest) return;
  setChanges({ files: data.files, label: data.label });
  if (view.drawer === "changes" && !view.drawerCommit) showChanges(null, null, true);
});
const refreshChangedSoon = () => { clearTimeout(changedTimer); changedTimer = setTimeout(refreshChanged, 700); };

const diffPreferences = { split: recall("freehand.diffSplit", false), wrap: recall("freehand.diffWrap", false) };
let diffKey = "", diffData = null;
const showChanges = guard(async (commit, to, background = false) => {
  if (!view.session) { toast("no session yet"); return; }
  const load = sessionLoad;
  const query = commit ? `?commit=${encodeURIComponent(commit)}${to ? `&to=${encodeURIComponent(to)}` : ""}` : "";
  const key = `${view.session}:${commit || ""}:${to || ""}`;
  const same = view.drawer === "changes" && diffKey === key;
  if (!background && !same) {
    view.drawerCommit = commit || null;
    openDrawer("changes", "Changes", [], [el("p", "lede", "Loading changes…")]);
  }
  const request = ++drawerRequest;
  let data;
  try { data = await api(at("changes") + query); }
  catch (error) {
    if (load !== sessionLoad || request !== drawerRequest || view.drawer !== "changes") return;
    if (!background) {
      const retry = el("button", "btn", "Try again");
      retry.addEventListener("click", () => showChanges(commit, to));
      $("drawer-body").replaceChildren(el("p", "lede", error.message), retry);
    }
    return;
  }
  if (load !== sessionLoad || request !== drawerRequest || view.drawer !== "changes") return;
  diffData = { data, commit, to, key };
  drawChanges(same);
});
async function revertFiles(paths) {
  const id = view.session, load = sessionLoad;
  const current = () => load === sessionLoad && view.session === id
    && !view.replaying && !view.partialLog && !view.loadingSession;
  if (!current()) return;
  const sure = await confirmDialog(`Revert ${paths.length === 1 ? paths[0] : plural(paths.length, "file")}?`,
    `Back as ${paths.length === 1 ? "it was" : "they were"} ${since(diffData?.data?.label)}. The other files keep `
    + "their changes; the model is told with your next message.", "Revert", { danger: true });
  if (!sure || !current()) return;
  const done = await api(at("revert-files"), { paths });
  if (!current()) return;
  if (done.state) setState(done.state);
  toast(done.files.length ? `Reverted ${plural(done.files.length, "file")}` : "Nothing to revert");
  await refreshChanged();
}

function drawChanges(preserve = true) {
  const { data, commit, key } = diffData;
  const pane = $("drawer-body"), scroll = preserve ? pane.scrollTop : 0;
  const folded = preserve ? new Set([...pane.querySelectorAll(".d-file:not([open])")].map((n) => n.dataset.path))
    : new Set();
  const horizontal = new Map([...pane.querySelectorAll(".d-file")].map((n) =>
    [n.dataset.path, n.querySelector(".d-body").scrollLeft]));
  const top = pane.getBoundingClientRect().top;
  const old = preserve && [...pane.querySelectorAll(".d-file")].find((n) => n.getBoundingClientRect().bottom > top);
  const anchor = old ? { path: old.dataset.path, y: old.getBoundingClientRect().top } : null;
  const body = [];
  if (data.off) body.push(panelEmpty("pencil", "Changes are not tracked here", data.off));
  else if (!data.files.length) body.push(panelEmpty("pencil", commit ? "Nothing changed" : "No changes yet",
    "No file has changed" + (commit ? " in that turn." : ` ${since(data.label)}. What the model edits shows up `
      + "here, to review before you keep it.")));
  else {
    const added = data.files.reduce((n, f) => n + f.added, 0), deleted = data.files.reduce((n, f) => n + f.deleted, 0);
    const lede = el("p", "lede", `${plural(data.files.length, "file")} · `);
    lede.append(el("span", "plus", `+${added}`), " ", el("span", "minus", `−${deleted}`),
                commit ? " in that turn" : ` ${since(data.label)}`);
    const list = el("div", "d-list");
    const diff = el("div", "diff" + (diffPreferences.wrap ? " wrap" : ""));
    diff.innerHTML = diffHtml(data.patch, diffPreferences.split);
    diff.querySelectorAll(".d-file").forEach((n) => {
      n.open = !folded.has(n.dataset.path);
      n.querySelector(".d-body").scrollLeft = horizontal.get(n.dataset.path) || 0;
      const tools = el("div", "d-tools");
      if (window.freehandWorkbench) {
        const comment = el("button", "quiet review-feedback", "Comment / feedback");
        comment.addEventListener("click", () => window.freehandWorkbench.feedback(n.dataset.path));
        tools.append(comment);
      }
      // one file back as it was before your message; the others stay (undo puts back all of them)
      if (!commit && !(view.state && atWork(view.state))) {
        const back = el("button", "quiet danger", "Revert this file…");
        back.addEventListener("click", () => guard(revertFiles)([n.dataset.path]));
        tools.append(back);
      }
      n.append(tools);
      n.querySelector(".d-body").addEventListener("click", (event) => {
        const num = event.target.closest(".d-num");
        if (!num || !window.freehandWorkbench) return;
        const text = num.parentElement.querySelector(".d-text")?.textContent || "";
        window.freehandWorkbench.feedback(n.dataset.path, num.dataset.line, text);
      });
    });
    const names = { A: "Added", M: "Changed", D: "Removed" };
    for (const f of data.files) {
      const row = el("button");
      row.type = "button";
      row.dataset.path = f.path;
      row.append(el("span", `st ${f.status}`, names[f.status] || f.status), el("span", "path", "\u200e" + f.path),
                 el("span", "plus", f.binary ? "" : `+${f.added}`),
                 el("span", "minus", f.binary ? "bin" : `−${f.deleted}`));
      row.addEventListener("click", () => {
        const target = [...diff.querySelectorAll(".d-file")].find((n) => n.dataset.path === f.path);
        if (target) { target.open = true; target.scrollIntoView({ block: "start" }); }
      });
      list.append(row);
    }
    // what changed, in one line, with the way to take all of it back beside it
    const summary = el("div", "d-summary");
    summary.append(lede);
    if (!commit && !(view.state && atWork(view.state))) {
      const button = el("button", "btn undo-these", "Undo these");
      button.type = "button";
      button.title = `Put every file back as it was ${since(data.label)}`;
      button.addEventListener("click", () => undo());
      summary.append(button);
    }
    // one file needs no list of files: its diff says which it is
    body.push(...(data.files.length > 1 ? [summary, list] : [summary]), diff);
    if (data.cut) body.push(el("p", "lede", "The diff is long; only its beginning is shown."));
  }
  const tools = [];
  for (const [key, label, glyph] of [["split", "Side by side", "columns"], ["wrap", "Wrap long lines", "wrap"]]) {
    const button = el("button", "icon toggle");
    button.type = "button";
    button.append(icon(glyph));
    button.title = label;
    button.setAttribute("aria-pressed", String(diffPreferences[key]));
    button.setAttribute("aria-label", key === "split" ? "Side-by-side diff" : "Wrap diff lines");
    button.addEventListener("click", () => {
      diffPreferences[key] = !diffPreferences[key];
      keep(key === "split" ? "freehand.diffSplit" : "freehand.diffWrap", diffPreferences[key]);
      drawChanges();
      $("drawer-tools").querySelectorAll("button")[key === "split" ? 0 : 1]?.focus({ preventScroll: true });
    });
    if (data.files.length) tools.push(button);
  }
  openDrawer("changes", commit ? "What that turn changed" : cap(`changes ${since(data.label)}`), tools, body);
  view.drawerCommit = commit || null;
  diffKey = key;
  pane.scrollTop = scroll;
  pane.querySelectorAll(".d-file").forEach((n) => {
    n.querySelector(".d-body").scrollLeft = horizontal.get(n.dataset.path) || 0;
  });
  if (anchor) {
    const target = [...pane.querySelectorAll(".d-file")].find((n) => n.dataset.path === anchor.path);
    if (target) pane.scrollTop += target.getBoundingClientRect().top - anchor.y;
  }
  const mark = () => {
    if (view.drawer !== "changes") return;
    const edge = pane.getBoundingClientRect().top + 8;
    const files = [...pane.querySelectorAll(".d-file")];
    const current = files.find((n) => n.getBoundingClientRect().bottom > edge) || files.at(-1);
    pane.querySelectorAll(".d-list button").forEach((n) => {
      if (n.dataset.path === current?.dataset.path) n.setAttribute("aria-current", "true");
      else n.removeAttribute("aria-current");
    });
  };
  pane.onscroll = mark;
  mark();
}

const undo = guard(async () => {
  if (view.replaying || view.partialLog || view.loadingSession) return;
  if (!view.session || !view.state) { toast("no session yet"); return; }
  if (view.state.busy) { toast("this waits until the model is done"); return; }
  const id = view.session, load = sessionLoad;
  const current = () => load === sessionLoad && view.session === id
    && !view.replaying && !view.partialLog && !view.loadingSession;
  const data = await api(at("changes") + "?undo=1");
  if (!current()) return;
  if (data.off) { notice(data.off); return; }
  if (!data.files.length) { toast("no file has changed since your last message"); return; }
  const verbs = { A: "remove ", M: "restore", D: "restore" };
  const lines = data.files.map((f) => `${verbs[f.status] || f.status}  ${f.path}`);
  const listing = el("div", "files-list", lines.join("\n"));
  listing.style.whiteSpace = "pre";
  const about = (data.planned ? `Undo the edits made across attempts for “${data.label}”. `
    : `The files go back to how they were before “${data.label}”. `)
    + "The model is told with your next message.";
  const sure = await confirmDialog("Undo these changes?", about, "Yes, restore these files", { extra: listing });
  if (!sure || !current()) return;
  const done = await api(at("undo"), {});
  if (!current()) return;
  setState(done.state);
  toast(`${plural(done.files.length, "file")} restored`);
  await refreshChanged();
  if (view.drawer === "changes" && !view.drawerCommit) showChanges();   // what is left to undo, if anything
});

async function rewindPreview(id, n) {
  const base = `/api/sessions/${id}`;
  try { return await api(`${base}/rewind-preview?n=${n}`); }
  catch (error) { if (error.httpStatus !== 404) throw error; }
  // Source-mode desktop can show new UI while an older service keeps a turn alive. Its existing diff API
  // can preview a recorded checkpoint; never substitute the latest turn for the message the person chose.
  const { history, state } = await api(base);
  if (state && atWork(state)) throw new Error("This waits until the model is done.");
  const start = history.findIndex(event => event.type === "user" && event.n === n);
  if (start < 0) throw new Error("There is no such message to go back to.");
  const later = history.slice(start + 1);
  const next = later.findIndex(event => event.type === "user" && Number.isInteger(event.n));
  const turn = next < 0 ? later : later.slice(0, next);
  const checkpoint = turn.find(event => event.type === "changes" && /^[a-f0-9]{7,64}$/.test(event.commit || ""));
  if (!checkpoint) {
    if (next < 0) {
      const current = await api(`${base}/changes`);
      if (!current.off && current.label === history[start].text.slice(0, 200) && !current.files.length) return current;
    }
    throw Object.assign(new Error("This running service cannot preview this message. "
      + "You can still choose whether to revert files; they will be checked when you confirm."),
      { code: "preview_unsupported" });
  }
  const owned = new Set(later.filter(event => event.type === "changes")
    .flatMap(event => (event.files || []).map(file => file.path)));
  const data = await api(`${base}/changes?commit=${encodeURIComponent(checkpoint.commit)}`);
  if (!Array.isArray(data.files)) throw new Error("The service returned an invalid file preview.");
  return { ...data, files: data.files.filter(file => owned.has(file.path)), legacy: true,
    partial: later.some(event => event.type === "changes" && event.files?.length >= 200) };
}

function confirmRewind(id, n) {
  return openDialog((box, done) => {
    const form = el("form"), header = el("div", "rewind-header");
    const title = el("h2", "", "Confirm Undo");
    title.id = "rewind-title";
    box.setAttribute("aria-labelledby", title.id);
    const close = el("button", "icon rewind-close");
    close.type = "button";
    close.setAttribute("aria-label", "Close");
    close.append(icon("close"));
    close.addEventListener("click", () => done(null));
    header.append(title, close);
    const about = el("p", "", "The conversation will go back to before this message.");
    const label = el("label", "rewind-option"), files = el("input");
    files.type = "checkbox";
    files.name = "revert-files";
    files.checked = true;
    let desiredFiles = true, loading = true, conflicts = 0;
    label.append(files, el("span", "", "Revert file changes"));
    const listing = el("div", "rewind-files");
    const status = el("p", "rewind-status", "Loading changes…");
    status.setAttribute("role", "status");
    const actions = el("div", "row"), cancel = el("button", "btn", "Cancel");
    cancel.type = "button";
    cancel.addEventListener("click", () => done(null));
    const confirm = el("button", "btn rewind-confirm", "Confirm");
    confirm.type = "submit";
    confirm.disabled = true;
    const enter = el("kbd", "", "↵");
    enter.setAttribute("aria-hidden", "true");
    confirm.append(enter);
    actions.append(cancel, confirm);
    form.append(header, about, label, listing, status, actions);
    if (view.state?.todos?.length) about.after(el("p", "", "The current task plan will be kept."));
    box.append(form);
    const active = () => box.open && form.isConnected && view.session === id;
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const revert = files.checked && !files.disabled;
      if (confirm.disabled || !active()) return;
      done({ what: revert ? "both" : "conversation", force: revert && conflicts > 0 });
    });
    box.onkeydown = (event) => {
      if (event.key === "Enter" && event.target === box && !composing(event)) {
        event.preventDefault();
        if (!confirm.disabled) form.requestSubmit();
      }
    };
    // Overwriting someone else's change to the same lines is a separate, named choice.
    const relabel = () => {
      confirm.firstChild.textContent = conflicts && files.checked && !files.disabled ? "Revert anyway" : "Confirm";
      confirm.classList.toggle("danger", Boolean(conflicts && files.checked && !files.disabled));
    };
    relabel();
    files.addEventListener("change", () => {
      desiredFiles = files.checked;
      listing.classList.toggle("not-restoring", !files.checked);
      confirm.disabled = loading && desiredFiles;
      relabel();
    });
    const load = async () => {
      status.textContent = "Loading changes…";
      status.hidden = false;
      loading = true;
      confirm.disabled = desiredFiles;
      try {
        const data = await rewindPreview(id, n);
        if (!Array.isArray(data.files)) throw new Error("The service returned an invalid file preview.");
        if (!active()) return;
        listing.replaceChildren();
        for (const file of data.files) {
          const row = el("div", "rewind-file");
          const mark = el("span", "rewind-file-icon");
          mark.innerHTML = fileIcon(file.path);
          mark.setAttribute("aria-hidden", "true");
          const name = el("span", "file-name", file.path);
          name.title = file.path;
          row.append(mark, name);
          if (file.conflict) row.append(el("span", "rewind-conflict", "Overwrites your changes"));
          else if (file.kept) row.append(el("span", "rewind-kept", "Keeps your changes"));
          if (file.status === "A") row.append(el("span", "removed", "Delete"));
          else if (file.status === "D") row.append(el("span", "added", "Restore"));
          else if (file.binary) row.append(el("span", "", "Restore"));
          else row.append(el("span", "added", `+${file.added}`), el("span", "removed", `−${file.deleted}`));
          listing.append(row);
        }
        files.disabled = Boolean(data.off) || !data.files.length;
        files.checked = desiredFiles && !files.disabled;
        listing.classList.toggle("not-restoring", !files.checked);
        conflicts = data.files.filter((file) => file.conflict).length;
        relabel();
        status.textContent = data.off || (conflicts
          ? `${plural(conflicts, "file")} also changed after the agent edited ${conflicts > 1 ? "them" : "it"}, in the `
            + "same places. Reverting replaces those changes; you can put them back afterwards."
          : data.partial
          ? "Some file changes may not be listed. Files are checked again when you confirm."
          : data.files.length ? (data.legacy ? "Files are checked again when you confirm." : "")
            : "No file changes to revert.");
        status.hidden = !status.textContent;
      } catch (error) {
        if (!active()) return;
        // A missing preview is not a failed safety check and must not silently change the person's choice.
        files.disabled = false;
        files.checked = desiredFiles;
        recordDiag("rewind-preview", error.message);
        status.replaceChildren(el("span", "", "File preview unavailable. Your selection has not changed."),
          el("span", "rewind-error-detail", error.message));
        const retry = el("button", "btn", "Try again");
        retry.type = "button";
        retry.addEventListener("click", load);
        status.append(retry);
        if (error.code === "preview_unsupported" && window.freehandWorkbench) {
          const health = el("button", "btn", "Service health");
          health.type = "button";
          health.addEventListener("click", () => { done(null); window.freehandWorkbench.open("health"); });
          status.append(health);
        }
      }
      loading = false;
      if (active()) confirm.disabled = false;
    };
    void load();
  }, "rewind-dialog");
}

function restoreUserMessage(text) {
  const message = splitMessageFiles(text);
  if (message.text) putInInput(message.text);
  for (const file of message.files) {
    if (!view.files.some((f) => f.path === file.path)) view.files.push(file);
  }
  drawThumbs();
}

const rewind = guard(async (n, text) => {
  if (view.replaying || view.partialLog || view.loadingSession || !view.session || !view.state) return;
  const id = view.session, load = sessionLoad;
  const current = () => load === sessionLoad && view.session === id;
  // The event stream can lag behind Stop (or a turn started in another window).
  const latest = await api(`/api/sessions/${id}`);
  if (!current()) return;
  setState(latest.state);
  if (atWork(latest.state)) {
    toast(latest.state.stopping ? "still stopping — try again in a moment" : "this waits until the model is done");
    return;
  }
  notice("");
  const choice = await confirmRewind(id, n);
  if (!choice || !current()) return;
  const done = await api(`/api/sessions/${id}/rewind`, { n, what: choice.what, force: choice.force });
  if (!current()) return;
  if (done.conversation) drawHistory(done.history);
  setState(done.state);
  if (done.text || done.pictures?.length) focusComposer();
  if (done.text) restoreUserMessage(done.text);
  if (done.pictures && done.pictures.length) await attachStored(done.pictures);   // its images, back with it
  if (!current()) return;
  keepDraft();
  const overwritten = done.overwritten || [];
  toast(overwritten.length ? `rewound; your changes to ${plural(overwritten.length, "file")} were replaced`
    : done.conversation ? "rewound" : `${plural(done.files, "file")} restored`,
  overwritten.length ? ["Put them back", putBack(id)] : null);
  refreshChanged();
  loadOverview().catch(() => {});
}, true);

// What a forced rewind replaced, back as the person had it.
function putBack(id) {
  return async () => {
    try {
      const done = await api(`/api/sessions/${id}/put-back`, {});
      if (view.session === id) setState(done.state);
      toast(`${plural(done.files.length, "file")} put back`);
      refreshChanged();
    } catch (error) { toast(error.message); }
  };
}

function drawTryAgain() {
  const receipt = view.retryReceipt;
  if (!receipt) return;
  const id = view.session, retryId = view.state?.retry_id;
  const button = receipt.querySelector(".again");
  if (!id || !retryId || receipt.dataset.retryId !== retryId || atWork(view.state)) {
    button?.remove();
    return;
  }
  if (button) return;
  const again = el("button", "link again", "Try again");
  again.type = "button";
  again.title = "Continue from the saved conversation";
  again.addEventListener("click", () => tryAgain(id, retryId));
  receipt.append(again);
}

const tryAgain = guard(async (id, retryId) => {
  if (view.replaying || view.partialLog || view.loadingSession || !id || view.session !== id
      || !retryId || view.state?.retry_id !== retryId || atWork(view.state)
      || (view.sending && view.sendNav?.load === sessionLoad)) return;
  const sentState = view.state, owner = { load: sessionLoad };
  view.sendNav = owner;
  view.sending = true;
  try {
    await api(at("retry"), { retry_id: retryId });
    if (view.session !== id || sessionLoad !== owner.load) return;
    // * A fast response may already have published idle or another failure with a fresh ID.
    if (view.state === sentState) setState({ ...view.state, busy: true, stopping: false, retry_id: null });
    input.focus();
  } finally {
    if (view.sendNav === owner) {
      view.sendNav = null;
      view.sending = false;
    }
  }
}, true);

const continueSession = guard(async () => {
  const id = view.session, load = sessionLoad;
  const current = () => load === sessionLoad && id === view.session && view.state?.legacy;
  if (!current() || view.loadingSession) return;
  const profiles = await api("/api/workbench/connections");
  if (!current()) return;
  const choices = profiles.items.filter((p) => !p.warning && (p.config.model || p.default_model))
    .map((p) => ({ value: p.id, label: p.name, detail: p.config.model || p.default_model }));
  const manage = { label: "Manage connections" };
  choices.push({ value: manage, label: manage.label });
  const cid = await choose("Continue in a new session", view.state.legacy, choices);
  if (!current()) return;
  if (cid === manage) { openSettings("account"); return; }
  if (!cid) return;
  const done = await api(at("continue"), { connection_id: cid });
  if (current()) await openSession(done.id);
  await loadOverview();
});

const branch = guard(async (n) => {
  if (view.replaying || view.partialLog || view.loadingSession || !view.session) return;
  if (view.state && view.state.busy) { toast("this waits until the model is done"); return; }
  const done = await api(at("branch"), { n });
  await openSession(done.id);
  loadOverview();
  toast("branched into a new chat");
});

function pickRewind() {
  const mine = [...log.querySelectorAll(".you .back")];
  if (!mine.length) { toast("nothing to go back to yet"); return; }
  mine[mine.length - 1].click();
}

const KINDS = { user: ["You", "#3a78ff"], assistant: ["The model", "#7a4dff"], reasoning: ["Thinking", "#d43dd0"],
                call: ["Commands", "#ff4d8d"], result: ["Output", "#ff8a2a"], note: ["Notes", "#9aa0a8"] };

const showContext = guard(async () => {
  if (!view.session) { toast("no session yet"); return; }
  const load = sessionLoad;
  const request = ++drawerRequest;
  const data = await api(at("context"));
  if (load !== sessionLoad || request !== drawerRequest) return;
  const used = data.tokens || data.items.reduce((n, i) => n + i.tokens, 0);
  const lede = el("p", "lede", `${plural(data.items.length, "item")}, about ${tokens(used)} tokens`
    + (data.window ? ` of ${tokens(data.window)}. ` : ". ")
    + "This is the transcript the model reads on every step and edits itself: when something is no longer needed, "
    + "it cuts it out. Nothing here changes it.");
  const strip = el("div", "strip");
  const legend = el("div", "legend");
  const sums = {};
  for (const item of data.items) {
    sums[item.kind] = (sums[item.kind] || 0) + item.tokens;
    const last = strip.lastChild;
    if (last && last.dataset.kind === item.kind && data.items.length > 160) {   // too many to draw one by one
      last.style.flexGrow = String(Number(last.style.flexGrow) + item.tokens);
      continue;
    }
    const block = el("i");
    block.dataset.kind = item.kind;
    block.style.background = KINDS[item.kind][1];
    block.style.flexGrow = String(Math.max(item.tokens, 1));
    block.title = `${KINDS[item.kind][0]} · ${tokens(item.tokens)}`;
    strip.append(block);
  }
  for (const [kind, [label, colour]] of Object.entries(KINDS)) {
    if (!sums[kind]) continue;
    const entry = el("span");
    const dot = el("i");
    dot.style.background = colour;
    entry.append(dot, `${label} ${tokens(sums[kind])}`);
    legend.append(entry);
  }
  const table = el("table", "items");
  data.items.forEach((item) => {
    const row = el("tr");
    const kind = el("td", "kind", KINDS[item.kind][0]);
    kind.style.color = KINDS[item.kind][1];
    row.append(kind, el("td", "size", tokens(item.tokens)),
               el("td", "prev", item.preview + (item.images ? `  [${plural(item.images, "image")}]` : "")));
    table.append(row);
  });
  const path = el("button", "btn", "Copy the file's path");
  path.addEventListener("click", () => copy(data.path, "path copied"));
  openDrawer("context", "The model's context", [path], [lede, strip, legend, table]);
});

// ---- settings -----------------------------------------------------------------------------------------------------
const TABS = [["defaults", "General"], ["appearance", "Appearance"], ["shortcuts", "Shortcuts"],
              ["account", "Models"], ["cache", "Prompt Cache"], ["context", "Context"],
              ["subagents", "Subagents"], ["skills", "Skills"],
              ["usage", "Usage"], ["workspaces", "Workspaces"], ["trash", "Trash"], ["about", "About"]];
const SETTINGS_GROUPS = { subagents: "Tools", usage: "Data", about: "Freehand" };
// what each page is for, under its title: one line, in the person's terms
const SETTINGS_HEADS = {
  defaults: ["General", "How conversations behave, and when Freehand asks for your attention."],
  appearance: ["Appearance", "Theme, type and spacing. The theme follows you to every window."],
  shortcuts: ["Shortcuts", "Keys for what you do most. Choose one and press the new keys."],
  account: ["Models", "The model new conversations use, and how Freehand reaches it. Open conversations keep theirs."],
  cache: ["Prompt Cache", "Measure how long model routes keep a cached prompt and set per-route TTL overrides."],
  context: ["Context", "What happens when a long conversation outgrows the model's context window."],
  subagents: ["Subagents", "Routes the model can delegate to. Changes apply on the next turn you start."],
  skills: ["Skills", "Type / followed by a skill name to include its instructions in your message."],
  usage: ["Usage", "What your conversations cost, estimated from the tokens they used."],
  workspaces: ["Workspaces", "Folders Freehand made so a conversation could work apart from your checkout."],
  trash: ["Trash", "Deleted conversations, with their history, until you delete them for good."],
  about: ["About", ""],
};
// the pages the workbench draws (its panels), in the one settings window rather than in a second one of their own
const WORKBENCH_TABS = { context: "compaction", appearance: "appearance", shortcuts: "shortcuts",
  usage: "usage", workspaces: "workspaces", trash: "trash" };

// an option with a glyph shows only the glyph; its words stay in the button, for a screen reader and a tooltip
function seg(options, current, change) {
  const box = el("div", "seg");
  for (const [value, label, glyph] of options) {
    const button = el("button", value === current ? "on" : "", glyph ? "" : label);
    button.type = "button";
    if (glyph) {
      button.classList.add("glyph");
      button.title = label;
      button.append(icon(glyph), el("span", "vh", label));
    }
    button.addEventListener("click", () => change(value));
    box.append(button);
  }
  return box;
}

// a service's or a model's brand mark on a quiet tile, the first of *names* that has one, or its initial while
// none does (the marks come from the server, once asked for, as before a model's name)
function brandTile(names, initial) {
  const tile = el("span", "svc-mark");
  tile.setAttribute("aria-hidden", "true");
  const fill = () => {
    let logo = null;
    for (const n of names) if (n && (logo = modelLogo(n, fill))) break;
    tile.replaceChildren(logo || el("span", "initial", initial));
    tile.classList.toggle("has-logo", Boolean(logo));
  };
  fill();
  return tile;
}
const serviceBrand = (id) => ({ chatgpt: "openai", "kimi-coding": "moonshot" })[id] || String(id || "");
// a service's tile: its brand, with the service named on it for styles that want it
function serviceTile(id, initial) {
  const tile = brandTile([serviceBrand(id)], initial);
  tile.classList.add(`svc-${id}`);
  return tile;
}

function card(title, detail, ...controls) {
  const row = el("div", "card");
  const what = el("div", "what");
  what.append(el("b", "", title));
  if (detail) what.append(el("span", "", detail));
  row.append(what, ...controls);
  return row;
}

// an on/off choice, drawn as the system draws one
function toggle(on, change, label) {
  const button = el("button", "switch");
  button.type = "button";
  button.setAttribute("role", "switch");
  button.setAttribute("aria-checked", String(Boolean(on)));
  if (label) button.setAttribute("aria-label", label);
  button.addEventListener("click", () => {
    const next = button.getAttribute("aria-checked") !== "true";
    button.setAttribute("aria-checked", String(next));
    change(next);
  });
  return button;
}

function renderTitleSettings(pane, saved, setEnabled, save) {
  const { enabled, mode: savedMode, connection_id, model: savedModel, models_scope } = saved;
  const expected = { enabled, mode: savedMode };
  if (savedMode === "fixed") Object.assign(expected, { connection_id, model: savedModel, models_scope });
  const field = (label, detail, node, cls) => {
    const row = el("div", `wb-field ${cls}`);
    const caption = el("span", "", label);
    caption.append(el("small", "", detail));
    row.append(caption, node);
    pane.append(row);
    return caption;
  };
  const toggleLabel = "Automatic titles";
  const control = toggle(enabled, async (on) => {
    control.setAttribute("aria-checked", String(enabled));
    control.disabled = true;
    try { await setEnabled(on, expected); }
    finally { update(); }
  }, toggleLabel);
  field(toggleLabel, "For each title, the selected service receives your entire first message, including embedded "
    + "file text and local paths, and up to 1,000 characters of the first reply. Separate images are excluded. "
    + "This separate request may incur charges.", control, "title-setting");

  const form = el("form", "title-options");
  const label = field("Title model", "", form, "title-route");
  const description = label.querySelector("small");
  const profiles = saved.connections;
  const selected = profiles.find((p) => p.id === saved.connection_id);
  const active = el("small", "", "Saved title model");
  active.append(" · ", el("span", saved.mode === "fixed" ? "raw" : "", saved.mode === "fixed"
    ? [selected?.name || saved.connection_id, selected?.service, saved.model].filter(Boolean).join(" · ")
    : "Current"));
  label.append(active);
  if (!saved.available) {
    label.append(el("small", "raw", [saved.connection_id, saved.model].filter(Boolean).join(" · ")),
      el("small", "warn",
      "Title service unavailable. No title requests will be sent. Check Models or choose another service."));
  }
  const notice = el("small");
  notice.setAttribute("role", "status");
  label.append(notice);
  const option = (value, text, raw = false) => {
    const node = el("option", raw ? "raw" : "", text);
    node.value = value;
    return node;
  };
  const picker = (name, ...items) => {
    const select = el("select");
    select.setAttribute("aria-label", name);
    select.append(...items);
    form.append(select);
    return select;
  };
  const mode = picker("Title model", option("current", "Current"), option("fixed", "Fixed model"));
  mode.value = saved.mode;
  const connection = picker("Title connection", option("", "Choose a connection"),
    ...profiles.map((p) => option(p.id, `${p.name} · ${p.service}`, true)));
  connection.value = selected?.id || "";
  const models = picker("Available models");
  const custom = el("input");
  custom.type = "text";
  custom.spellcheck = false;
  custom.placeholder = "Model ID";
  custom.setAttribute("aria-label", "Model ID");
  const submit = el("button", "btn ink", "Save title model");
  form.append(custom, submit);

  const other = "\u0000other";
  const model = () => models.value === other ? custom.value.trim() : models.value;
  const profile = () => profiles.find((p) => p.id === connection.value);
  const update = () => {
    const fixed = mode.value === "fixed";
    const target = profile();
    description.classList.toggle("raw", fixed);
    description.textContent = fixed ? [target?.name, target?.service, model()].filter(Boolean).join(" · ")
      : "Each conversation uses its own model and service.";
    connection.hidden = !fixed;
    models.hidden = !fixed || !connection.value;
    custom.hidden = models.hidden || models.value !== other;
    submit.hidden = mode.value === saved.mode && (!fixed ||
      (connection.value === saved.connection_id && model() === saved.model));
    active.hidden = submit.hidden || !saved.available;
    submit.disabled = fixed && (!target || !model());
    // * Enabling titles must not send data to an old service while a new destination is still a draft.
    control.disabled = !enabled && (!saved.available || !submit.hidden);
    if (fixed && !profiles.length) notice.textContent = "Save a working connection in Models first.";
  };
  const list = (names, value) => {
    const choices = [...new Set([value, ...names].filter((id) => id && id !== other))];
    models.replaceChildren(option("", "Choose a model…"), ...choices.map((id) => option(id, id, true)),
      option(other, "Other model…"));
    models.value = value;
    update();
  };
  let loading = 0, listed = false;
  const loadModels = async () => {
    const target = profile();
    if (!target || listed) return;
    const request = ++loading;
    listed = true;
    notice.textContent = "Loading models…";
    try {
      const reply = await fetchConnectionModels(target.id, target.models_scope);
      if (request !== loading || !form.isConnected) return;
      list(reply.models, models.value);
      notice.textContent = "";
    } catch (err) {
      if (request !== loading || !form.isConnected) return;
      notice.textContent = err.httpStatus === 409 ? err.message : "Could not list models. Enter a model ID manually.";
    }
  };
  list([], selected ? saved.model : "");
  mode.addEventListener("change", () => {
    loading++;
    listed = false;
    notice.textContent = "";
    update();
  });
  connection.addEventListener("change", () => {
    loading++;
    listed = false;
    custom.value = notice.textContent = "";
    list([], "");
    void loadModels();
  });
  models.addEventListener("focus", loadModels);
  models.addEventListener("change", () => { update(); if (!custom.hidden) custom.focus(); });
  custom.addEventListener("input", update);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (submit.disabled || submit.hidden) return;
    loading++;
    const request = {mode: mode.value, expected};
    if (mode.value === "fixed") {
      Object.assign(request, {connection_id: connection.value, model: model(), models_scope: profile().models_scope});
    }
    control.disabled = true;
    for (const node of form.elements) node.disabled = true;
    try { await save(request); }
    catch (err) { notice.textContent = err.message; }
    finally {
      for (const node of form.elements) node.disabled = false;
      update();
    }
  });
}

function renderSubagentSettings(pane, config, options, save) {
  const panel = el("fieldset", "subagent-settings");
  pane.append(panel);
  const button = (label, action, cls = "btn") => {
    const control = el("button", cls, label);
    control.type = "button";
    control.addEventListener("click", action);
    return control;
  };
  const select = (items) => {
    const control = el("select");
    for (const [value, label, cls] of items) {
      const option = el("option", cls, label);
      option.value = value;
      control.append(option);
    }
    return control;
  };
  const field = (parent, label, control) => {
    const row = el("label", "wb-field");
    row.append(el("span", "", label), control);
    parent.append(row);
    return control;
  };
  const input = (parent, label, name, value, limits = {}) => {
    const control = el("input");
    control.type = limits.max ? "number" : "text";
    control.name = name;
    control.spellcheck = false;
    Object.assign(control, limits);
    control.value = value ?? "";
    return field(parent, label, control);
  };
  const advanced = (parent) => {
    const details = el("details", "more-settings");
    const summary = el("summary", "", "Advanced");
    summary.append(icon("chev"));
    details.append(summary);
    parent.append(details);
    return details;
  };
  const changes = (controls) => {
    const original = controls.map((control) => control.value);
    return () => Object.fromEntries(controls.flatMap((control, index) => {
      if (control.value === original[index]) return [];
      const value = control.type === "number" ? control.valueAsNumber : control.value;
      return [[control.name, control.value ? value : null]];
    }));
  };
  const actions = (form, label, cancel) => {
    const row = el("div", "settings-actions");
    if (cancel) row.append(button("Cancel", cancel));
    row.append(el("button", "btn ink", label));
    form.append(row);
  };
  const persist = async (operation) => {
    if (panel.disabled) return false;
    const focus = document.activeElement;
    panel.disabled = true;
    try {
      const next = await save(operation);
      config = next.subagent;
      if (panel.isConnected) drawRoutes();
      return true;
    } catch (err) {
      toast(err.message);
      return false;
    } finally {
      panel.disabled = false;
      if (panel.contains(focus)) focus.focus();
    }
  };

  const enabledLabel = "Enable subagent tool";
  const enabled = toggle(config.enabled, (value) => {
    enabled.setAttribute("aria-checked", String(config.enabled));
    void persist({ action: "update", values: { enabled: value } });
  }, enabledLabel);
  const autoLabel = "Move active subagents to the background";
  const auto = toggle(config.auto_background, (value) => {
    auto.setAttribute("aria-checked", String(config.auto_background));
    void persist({ action: "update", values: { auto_background: value } });
  }, autoLabel);
  auto.name = "auto_background";
  const defaultRoute = select([]);
  defaultRoute.setAttribute("aria-label", "Default route");
  defaultRoute.addEventListener("change", () => {
    const value = defaultRoute.value || null;
    defaultRoute.value = config.default_model ?? "";
    void persist({ action: "update", values: { default_model: value } });
  });
  const autoHelp = "At the configured timeout. Only explicit call limits cap background launches.";
  panel.append(card(enabledLabel, "", enabled), card("Default route", "", defaultRoute),
    card(autoLabel, autoHelp, auto));

  const settings = el("form");
  advanced(panel).append(settings);
  const length = { maxLength: 1024 }, required = { required: true, min: 1 };
  const audit = select([["auto", "Automatic"], ["git", "Git only"], ["off", "Off"]]);
  audit.name = "audit";
  audit.value = config.audit;
  const settingsFields = [
    input(settings, "AgentRelay script", "relay_script", config.relay_script, length),
    input(settings, "PowerShell executable", "shell", config.shell, length),
    input(settings, "Maximum depth", "max_depth", config.max_depth, { ...required, max: 32 }),
    input(settings, "Default timeout (seconds)", "default_timeout_s", config.default_timeout_s,
      { ...required, max: 86400 }),
    input(settings, "Workspace audit timeout (seconds)", "audit_timeout_s", config.audit_timeout_s,
      { ...required, max: 3600 }),
    input(settings, "Maximum output characters", "max_output_chars", config.max_output_chars,
      { ...required, max: 1000000 }),
    input(settings, "Maximum parallel subagents", "max_parallel", config.max_parallel, { ...required, max: 16 }),
    field(settings, "Workspace audit", audit),
  ];
  let settingsChanges = changes(settingsFields);
  actions(settings, "Save settings");
  settings.addEventListener("submit", async (event) => {
    event.preventDefault();
    const values = settingsChanges();
    if (Object.keys(values).length && await persist({ action: "update", values })) {
      settingsChanges = changes(settingsFields);
      toast("Subagent settings saved");
    }
  });

  const header = el("div", "section-head subagent-route-head");
  const list = el("div");
  const editor = el("div");
  let editing = null;
  const add = button("Add route", () => editRoute(null));
  header.append(el("h3", "", "Routes"), add);
  panel.append(header, list, editor);

  function closeEditor() {
    editing = null;
    editor.replaceChildren();
    add.focus();
  }

  function editRoute(previous) {
    if (editor.firstChild && editing === previous) {
      editor.querySelector("[name=alias]").focus();
      return;
    }
    editing = previous;
    const current = previous === null ? {} : config.models[previous];
    const form = el("form");
    editor.replaceChildren(el("h3", "", previous === null ? "Add route" : "Edit route"), form);
    const alias = input(form, "Alias (name visible to agent)", "alias", previous, { required: true, maxLength: 128 });
    const provider = field(form, "Provider / Harness", select(options.providers.map((name) => [name, name, "raw"])));
    provider.name = "provider";
    if (current.provider) provider.value = current.provider;
    const connection = input(form, "Connection (ID or unique name)", "connection", current.connection, length);
    connection.placeholder = current.provider_args?.includes("--connection") ? "Set in Advanced" : "Use default";
    const profiles = el("datalist");
    profiles.id = "subagent-connections";
    connection.setAttribute("list", profiles.id);
    form.append(profiles);
    const showConnection = () => {
      connection.parentElement.hidden = provider.value !== "Freehand";
    };
    provider.addEventListener("change", showConnection);
    showConnection();
    connection.addEventListener("focus", async () => {
      if (profiles.children.length) return;
      try {
        const saved = await api("/api/workbench/connections");
        profiles.replaceChildren(...saved.items.filter((item) => !item.warning).map((item) => {
          const option = el("option");
          option.value = item.id;
          option.label = item.name;
          return option;
        }));
      } catch (err) {
        if (form.isConnected) toast(err.message);
      }
    });
    const model = input(form, "Model", "model", current.model, { required: true, maxLength: 512 });
    const effort = input(form, "Reasoning / Effort", "reasoning", current.reasoning, { maxLength: 32 });
    const hints = el("datalist");
    hints.id = "subagent-efforts";
    hints.append(...options.efforts.map((value) => {
      const option = el("option");
      option.value = value;
      return option;
    }));
    effort.setAttribute("list", hints.id);
    effort.placeholder = "high";
    form.append(hints);
    const description = input(form, "Description (optional, shown to agent)", "description", current.description);
    const details = advanced(form);
    details.addEventListener("invalid", () => { details.open = true; }, true);
    const timeout = input(details, "Total timeout (seconds)", "timeout_s", current.timeout_s, { min: 1, max: 86400 });
    timeout.placeholder = String(config.default_timeout_s);
    const idle = input(details, "Idle timeout (seconds)", "idle_timeout_s", current.idle_timeout_s,
      { min: 1, max: 86400 });
    const textArea = (label, name, value, placeholder = "") => {
      const area = el("textarea", "subagent-argv");
      area.name = name;
      area.spellcheck = false;
      area.placeholder = placeholder;
      area.value = value ?? "";
      return field(details, label, area);
    };
    const roleFile = input(details, "Role file", "prompt_file", current.prompt_file);
    roleFile.placeholder = "skills/review/SKILL.md";
    const roleFiles = textArea("Additional role files (JSON array)", "prompt_files",
      current.prompt_files == null ? "" : JSON.stringify(current.prompt_files), '["skills/checks.md", "~/team.md"]');
    const inline = textArea("Inline role instructions", "system_prompt", current.system_prompt);
    details.append(el("p", "lede", "Relative paths start at FREEHAND_HOME. Files come first, then inline text."));
    const delegationLabel = "Allow further delegation";
    let allowDelegation = current.allow_delegation ?? false;
    const delegation = toggle(allowDelegation, (value) => { allowDelegation = value; }, delegationLabel);
    delegation.name = "allow_delegation";
    details.append(card(delegationLabel, "", delegation));
    const argsField = (label, name, value) =>
      textArea(label, name, value == null ? "" : JSON.stringify(value), '["--flag", "value"]');
    const args = argsField("Provider arguments", "provider_args", current.provider_args);
    const modes = options.modes.map((mode) => argsField(mode, mode, current.mode_args?.[mode]));
    details.append(el("p", "lede", "Enter arguments as a JSON array of strings. Leave blank to clear."));
    const routeChanges = changes([provider, connection, model, effort, description, timeout, idle, roleFile, inline]);
    const arrayChanges = changes([roleFiles, args, ...modes]);
    const invalid = (name, message) => {
      toast(message);
      details.open = true;
      form.elements.namedItem(name).focus();
    };
    const validPath = (value) => typeof value === "string" && value.trim()
      && !value.includes("\0") && [...value].length <= 1024;
    actions(form, "Save route", closeEditor);
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const route = routeChanges();
      if (provider.value !== "Freehand") {
        if (current.connection != null) route.connection = null;
        else delete route.connection;
      }
      if (route.prompt_file != null && !validPath(route.prompt_file)) {
        return invalid("prompt_file", "Enter a non-blank path of up to 1024 characters without NUL.");
      }
      if (route.system_prompt != null && (!route.system_prompt.trim() || route.system_prompt.includes("\0"))) {
        return invalid("system_prompt", "Enter non-blank instructions without NUL.");
      }
      if (allowDelegation !== (current.allow_delegation ?? false)) route.allow_delegation = allowDelegation;
      if (previous === null) Object.assign(route, { provider: provider.value, model: model.value });
      const modeArgs = { ...current.mode_args };
      for (const [name, text] of Object.entries(arrayChanges())) {
        let value = null;
        if (text?.trim()) {
          try { value = JSON.parse(text); } catch { value = null; }
          if (name === "prompt_files" && (!Array.isArray(value) || !value.every(validPath))) {
            return invalid(name, "Enter a JSON array of non-blank paths of up to 1024 characters each without NUL.");
          }
          if (!Array.isArray(value) || value.some((item) => typeof item !== "string")) {
            return invalid(name, "Enter arguments as a JSON array of strings.");
          }
        }
        if (name === "provider_args" || name === "prompt_files") route[name] = value;
        else {
          if (value === null) delete modeArgs[name];
          else modeArgs[name] = value;
          route.mode_args = modeArgs;
        }
      }
      const operation = { action: previous === null ? "add" : "edit", alias: alias.value,
        previous_alias: previous, route };
      if (await persist(operation)) closeEditor();
    });
    alias.focus();
  }

  function drawRoutes() {
    const entries = Object.entries(config.models);
    const choices = select([["", "None (require explicit model)"], ...entries.map(([alias]) => [alias, alias, "raw"])]);
    defaultRoute.replaceChildren(...choices.children);
    defaultRoute.value = config.default_model ?? "";
    enabled.setAttribute("aria-checked", String(config.enabled));
    auto.setAttribute("aria-checked", String(config.auto_background));
    list.replaceChildren();
    for (const [alias, route] of entries) {
      const controls = el("div", "subagent-route-actions");
      const edit = button("Edit", () => editRoute(alias));
      const remove = button("Delete", () => {
        const cancel = button("Cancel", () => { controls.replaceChildren(edit, remove); remove.focus(); });
        const confirm = button("Delete", async () => {
          if (await persist({ action: "delete", alias })) {
            if (editing === alias) closeEditor();
            else add.focus();
          }
        }, "btn danger");
        controls.replaceChildren(el("span", "ask", "Delete this route?"), cancel, confirm);
        cancel.focus();
      }, "btn danger");
      controls.append(edit, remove);
      const row = card(alias, [route.provider, route.connection, route.model].filter(Boolean).join(" · "), controls);
      row.querySelector(".what").classList.add("raw");
      list.append(row);
    }
    if (!entries.length) list.append(el("div", "card empty", "No subagent routes yet."));
  }
  drawRoutes();
}

function renderPromptCache(pane, alive) {
  const base = "/api/prompt-cache";
  const root = el("section", "prompt-cache");
  const profilesBox = el("div", "cache-profiles");
  const keepAliveBox = el("div", "cache-keepalive-settings");
  const routesBox = el("div", "cache-routes");
  const estimateBox = el("div", "cache-estimate");
  const jobBox = el("div", "cache-job");
  const errors = el("div", "cache-error");
  errors.setAttribute("role", "status");
  const settings = el("div", "cache-options");
  const actions = el("div", "settings-actions cache-actions");
  const picked = new Set(), drafts = new Map(), expanded = new Set();
  const fields = {};
  let groups = [], profiles = {}, job = null, pending = false, catalogRevision = 0;
  let estimateRevision = 0, statusRevision = 0, estimateTimer, pollTimer, estimated = false;
  const active = () => alive() && root.isConnected;
  const running = () => ["running", "cancelling"].includes(job?.status);
  const say = (message) => { if (active()) errors.textContent = message; };
  const button = (label, run, cls = "btn") => {
    const node = el("button", cls, label);
    node.type = "button";
    node.addEventListener("click", run);
    return node;
  };
  const table = (columns) => {
    const frame = el("div", "cache-table"), tableNode = el("table");
    const head = tableNode.createTHead().insertRow();
    for (const title of columns) {
      const cell = el("th", "", title);
      cell.scope = "col";
      head.append(cell);
    }
    const body = tableNode.createTBody();
    frame.append(tableNode);
    return { frame, body };
  };
  const row = (body, ...values) => {
    const line = body.insertRow();
    for (const value of values) {
      const cell = line.insertCell();
      if (value instanceof Node) cell.append(value);
      else cell.textContent = value ?? "—";
    }
  };
  const count = (n) => n == null ? "—" : new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 }).format(n);
  const usd = new Intl.NumberFormat(undefined, { style: "currency", currency: "USD", maximumFractionDigits: 6 });
  const money = (n) => n == null ? "Unknown" : usd.format(n);
  const display = (model) => model.display_name !== model.model && model.display_name
    ? model.display_name : modelLabel(model.model);
  const modelCell = (model) => {
    const name = el("div", "cache-model");
    name.append(el("strong", "raw", display(model) || model.model), el("small", "raw", model.label));
    name.title = model.model;
    return name;
  };
  const words = {
    queued: "Queued", running: "Running", cancelling: "Stopping", complete: "Complete", cancelled: "Cancelled",
    no_cache: "No cache hit in sanity check", attempt_limit: "Attempt limit reached", budget_stop: "Budget stop",
    error: "Probe failed", lower_bound: "Lower bound only", inconclusive: "Inconclusive", unsupported: "Unsupported",
    output_cap_unsupported: "This route does not accept an output token cap.",
    endpoint_unavailable: "Configure an endpoint for this connection.",
    custom_request_unsupported: "This route has custom request parameters the probe cannot safely send.",
    warm: "Warm-up", sanity: "Sanity check", output_cap: "One-token check", output_fallback: "16-token fallback",
    effort: "Effort check", search: "TTL search", rewarm: "Rewarm",
    sliding_warm: "Sliding warm-up", sliding_first: "Sliding first check", sliding_second: "Sliding second check",
    usage_unavailable: "Token usage unavailable", token_bound_exceeded: "Token bound exceeded",
    cost_bound_exceeded: "Provider cost exceeded the estimate",
    credentials_unavailable: "Credentials unavailable", transport: "Transport failed", refused: "Request refused",
    incomplete: "Incomplete response",
  };
  const word = (key) => words[key] || key;
  const start = button("Start Probe", () => change("start", payload()), "btn primary");
  const stop = button("Stop", () => change("cancel", { job_id: job?.id }));
  const apply = button("Apply results", () => change("apply", { job_id: job?.id }));
  actions.append(start, stop, apply);

  function controls() {
    start.disabled = pending || running() || !estimated;
    stop.disabled = pending || job?.status !== "running";
    apply.disabled = pending || running() || !Object.keys(job?.profiles || {}).length;
  }
  function drawKeepAliveSettings(options) {
    if (!options || keepAliveBox.firstChild) return;
    const form = el("form", "cache-keepalive-form");
    const autoLabel = "Auto keep-alive during long agent tool runs";
    const toggle = el("button", "switch");
    toggle.type = "button";
    toggle.setAttribute("role", "switch");
    toggle.setAttribute("aria-label", autoLabel);
    toggle.setAttribute("aria-checked", String(options.auto_tools));
    toggle.addEventListener("click", () => {
      toggle.setAttribute("aria-checked", String(toggle.getAttribute("aria-checked") !== "true"));
    });
    const auto = el("div", "cache-keepalive-auto");
    auto.append(el("span", "", autoLabel), toggle);
    const inputs = el("div", "cache-options");
    const settings = {};
    for (const [key, label, ratio, optional] of [
      ["min_context_tokens", "Min context tokens"], ["ping_interval_ratio", "Ping interval ratio", true],
      ["idle_cost_ratio", "Idle auto-stop limit (fraction of a cache miss)", true],
      ["idle_max_duration_s", "Idle max duration (s, optional)", false, true], ["idle_max_pings", "Idle max pings"],
    ]) {
      const field = el("input");
      field.type = "number";
      field.min = ratio ? "0.000001" : "1";
      field.max = ratio ? "0.8" : "2147483647";
      field.step = ratio ? "any" : "1";
      field.required = !optional;
      field.value = options[key] ?? "";
      const row = el("label");
      row.append(el("span", "", label), field);
      inputs.append(row);
      settings[key] = field;
    }
    const save = el("button", "btn", "Save Keep-Alive settings");
    save.type = "submit";
    const feedback = el("span", "cache-keepalive-feedback");
    feedback.setAttribute("role", "status");
    const actions = el("div", "settings-actions cache-actions");
    actions.append(save, feedback);
    form.append(auto, inputs, actions);
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      save.disabled = true;
      feedback.textContent = "";
      const data = Object.fromEntries(Object.entries(settings).map(([key, field]) =>
        [key, field.value === "" ? null : Number(field.value)]));
      data.auto_tools = toggle.getAttribute("aria-checked") === "true";
      try {
        await api(`${base}/keepalive`, data);
        if (active()) feedback.textContent = "Keep-Alive settings saved.";
      } catch (error) { if (active()) feedback.textContent = error.message; }
      finally { save.disabled = false; }
    });
    keepAliveBox.append(form);
  }
  function drawProfiles() {
    const { frame, body } = table(["Model route", "Effective TTL (s)", "Sliding", "Keep-Alive compatibility",
      "Measured at", "Manual TTL (s)"]);
    const entries = new Map();
    for (const group of groups) {
      for (const model of group.models) if (!entries.has(model.profile_key)) entries.set(model.profile_key, model);
    }
    for (const key of Object.keys(profiles)) {
      if (!entries.has(key)) {
        const stored = /^route:([a-f0-9]{64}):(.*)$/.exec(key);
        entries.set(key, { model: stored?.[2] ?? key, label: stored ? stored[1].slice(0, 12) : "" });
      }
    }
    for (const [key, model] of entries) {
      const fallback = profiles[model.model] || {};
      const exact = profiles[key];
      const profile = exact ? { manual_ttl_s: fallback.manual_ttl_s, ...exact } : fallback;
      const field = el("input");
      field.type = "number"; field.min = "1"; field.max = String(Number.MAX_SAFE_INTEGER); field.step = "1";
      field.value = drafts.get(key) ?? exact?.manual_ttl_s ?? "";
      field.setAttribute("aria-label", "Manual TTL (s)");
      const manual = el("form", "cache-manual");
      const save = el("button", "btn", "Save");
      save.type = "submit";
      manual.append(field, save);
      field.addEventListener("input", () => drafts.set(key, field.value));
      manual.addEventListener("submit", async (event) => {
        event.preventDefault();
        if (!field.reportValidity()) return;
        save.disabled = field.disabled = true;
        try {
          const selector = model.id ? { route_id: model.id } : { profile_key: key };
          await api(`${base}/manual`, { ...selector, manual_ttl_s: field.value ? +field.value : null });
          if (!active()) return;
          drafts.delete(key);
          // * Re-read the profiles after a write so independent rows can save concurrently.
          await catalog();
        } catch (error) { say(error.message); }
        finally { save.disabled = field.disabled = false; }
      });
      const ttl = profile.manual_ttl_s ?? profile.min_ttl_s ?? profile.measured_ttl_s;
      const sliding = profile.sliding == null ? null : el("span", "", profile.sliding ? "Yes" : "No");
      const cap = profile.keepalive_max_tokens;
      const compatibility = cap == null ? null
        : `${cap} ${cap === 1 ? "token" : "tokens"} · ${profile.keepalive_effort ?? "—"}`;
      const measuredAt = profile.measured_at ? new Date(profile.measured_at).toLocaleString() : null;
      row(body, modelCell(model), count(ttl), sliding, compatibility, measuredAt, manual);
    }
    profilesBox.replaceChildren(body.rows.length ? frame : el("p", "lede", "No model routes available."));
  }
  function drawRoutes() {
    routesBox.replaceChildren();
    for (const group of groups) {
      const section = el("details", "cache-route-group");
      const summary = el("summary", "raw", group.label);
      const list = el("div", "cache-route-list");
      section.open = expanded.has(group.id) || groups.length === 1;
      section.addEventListener("toggle", () => {
        if (section.open) expanded.add(group.id); else expanded.delete(group.id);
      });
      for (const model of group.models) {
        const label = el("label", "cache-choice");
        const selection = el("input");
        selection.type = "checkbox"; selection.checked = picked.has(model.id);
        selection.value = model.id;
        const name = el("span");
        name.append(el("span", "raw", display(model)), el("small", "raw", model.model));
        if (model.limitation) name.append(el("small", "", word(model.limitation)));
        selection.addEventListener("change", () => {
          if (selection.checked) picked.add(model.id); else picked.delete(model.id);
          scheduleEstimate();
        });
        label.append(selection, name);
        list.append(label);
      }
      section.append(summary, list);
      if (!group.saved) {
        const discover = button("Discover models", async () => {
          discover.disabled = true;
          try { await catalog(group.id); } finally { discover.disabled = false; }
        });
        section.append(discover);
      }
      routesBox.append(section);
    }
  }
  function payload() {
    const options = Object.fromEntries(Object.entries(fields).map(([key, field]) => [key, Number(field.value)]));
    options.budget_usd = fields.budget_usd.value ? options.budget_usd : null;
    return { route_ids: [...picked], options };
  }
  function scheduleEstimate() {
    clearTimeout(estimateTimer);
    const revision = ++estimateRevision;
    estimated = false;
    controls();
    estimateBox.replaceChildren();
    if (!picked.size || Object.values(fields).some((field) => !field.validity.valid)) return;
    estimateTimer = setTimeout(async () => {
      if (!active()) return;
      try {
        const selection = payload();
        const result = await api(`${base}/estimate`, selection);
        if (!active() || revision !== estimateRevision) return;
        const columns = ["Model route", "Max requests", "Input / output token bounds", "Worst case (USD)"];
        const { frame, body } = table(columns);
        for (const model of result.models) {
          const bounds = model.limitation ? null : `${model.input_tokens_bound} / ${model.max_output_tokens}`;
          row(body, modelCell(model), model.max_requests, bounds,
            model.limitation ? el("span", "", word(model.limitation)) : money(model.worst_case_usd));
        }
        const explanation = result.models.some((model) => model.source === "openrouter_endpoint_rates")
          ? "OpenRouter estimates include endpoint rates and request fees. Actual charges can vary."
          : "Uses available list rates and a conservative token count per request.";
        const note = el("p", "lede", explanation);
        estimateBox.replaceChildren(el("h3", "", "Worst-case cost"), frame, note);
        estimated = selection.options.budget_usd == null
          || result.models.every((model) => model.limitation || model.worst_case_usd != null);
        if (!estimated) say("A USD budget requires a known estimate for each supported route.");
        else say("");
        controls();
      } catch (error) { if (revision === estimateRevision) say(error.message); }
    }, 180);
  }
  async function catalog(discover) {
    const revision = ++catalogRevision;
    try {
      const query = discover ? `?discover=${encodeURIComponent(discover)}` : "";
      const data = await api(`${base}/routes${query}`);
      if (!active() || revision !== catalogRevision) return;
      groups = data.connections;
      profiles = data.profiles;
      drawKeepAliveSettings(data.keepalive);
      const offered = new Set(groups.flatMap((group) => group.models.map((model) => model.id)));
      for (const id of picked) if (!offered.has(id)) picked.delete(id);
      for (const [key, field] of Object.entries(fields)) {
        if (field.dataset.loading) {
          field.value = data.defaults[key] ?? "";
          delete field.dataset.loading;
          field.disabled = false;
        }
      }
      drawProfiles();
      drawRoutes();
      scheduleEstimate();
      return true;
    } catch (error) {
      if (revision === catalogRevision) say(error.message);
    }
  }

  function spendRow(cost) {
    const spend = el("div", "cache-spend");
    for (const [label, value] of [["Provider-reported", money(cost.reported_usd)],
      ["Estimated at list rates", money(cost.estimated_usd)], ["Requests with unknown cost", cost.unknown_requests]]) {
      const item = el("span");
      item.append(el("small", "", label), el("strong", "", String(value)));
      spend.append(item);
    }
    return spend;
  }
  function drawJob() {
    if (!job) { jobBox.replaceChildren(); return; }
    const open = new Set([...jobBox.querySelectorAll("details[open]")].map((node) => node.dataset.instance));
    const top = el("h3", "", "Probe status");
    const badge = el("span", "cache-job-state", word(job.status));
    top.append(badge);
    jobBox.replaceChildren(top, spendRow(job.spend));
    for (const model of job.models) {
      const group = el("section", "cache-job-model");
      group.append(modelCell(model));
      if (model.limitation) group.append(el("p", "lede", word(model.limitation)));
      if (job.models.length > 1) group.append(spendRow(model));
      for (const instance of model.instances) {
        const details = el("details", "cache-instance");
        details.dataset.instance = instance.id;
        details.open = open.has(instance.id);
        const summary = el("summary");
        summary.append(el("strong", "", `#${instance.number}`), el("span", "", word(instance.status)),
          el("span", "", word(instance.phase)), el("span", "mono", `[${count(instance.lo)}, ${count(instance.hi)}] s`),
          el("span", "mono", `${instance.attempts} / ${job.options.max_attempts}`));
        if (instance.wait_s != null) summary.append(el("span", "mono", `${count(Math.ceil(instance.wait_s))} s`));
        details.append(summary);
        if (instance.sliding != null) {
          details.append(el("p", "lede", instance.sliding ? "Sliding TTL" : "Fixed TTL"));
        }
        if (instance.logs.length) {
          const { frame, body } = table(["Check", "Gap (s)", "TTFT (s)", "Latency (s)", "Cached tokens", "Result"]);
          for (const log of instance.logs) {
            const result = log.http_status ? `HTTP ${log.http_status}`
              : word(log.error) || (log.cached_tokens ? "Hit" : "Miss");
            row(body, el("span", "", word(log.phase)), count(log.gap_s), count(log.ttft_s), count(log.latency_s),
              count(log.cached_tokens), el("span", "", result));
          }
          details.append(frame);
        }
        group.append(details);
      }
      jobBox.append(group);
    }
  }
  async function change(action, data) {
    pending = true;
    ++statusRevision;
    controls();
    say("");
    try {
      const result = await api(`${base}/${action}`, data);
      if (!active()) return;
      if (action === "apply") {
        if (await catalog()) say("Probe results applied.");
      } else {
        job = result.job;
        drawJob();
      }
    } catch (error) { say(error.message); }
    finally {
      pending = false;
      if (active()) { controls(); pollSoon(); }
    }
  }
  function pollSoon() {
    clearTimeout(pollTimer);
    pollTimer = setTimeout(poll, running() ? 850 : 2500);
  }
  async function poll() {
    if (!active() || pending) return;
    const revision = ++statusRevision;
    try {
      const result = await api(`${base}/status`);
      if (!active() || revision !== statusRevision) return;
      if (job?.id !== result.job?.id || job?.status !== result.job?.status || running()) {
        job = result.job;
        drawJob();
      }
      controls();
    } catch (error) { if (revision === statusRevision) say(error.message); }
    finally { if (active() && revision === statusRevision) pollSoon(); }
  }
  const definitions = [["instances", "Instances per model", 1, 12], ["start_s", "Start gap (s)", 1, 86400],
    ["precision_s", "Precision (s)", 15, 60], ["prefix_tokens", "Approximate prefix tokens", 1024, 32000],
    ["max_attempts", "Attempts per instance", 1, 100], ["budget_usd", "Optional budget (USD)", .000001, 100000]];
  for (const [key, label, min, max] of definitions) {
    const field = el(key === "precision_s" ? "select" : "input");
    if (key === "precision_s") {
      for (const n of [15, 30, 60]) {
        const option = el("option", "", `±${n}`);
        option.value = String(n);
        field.append(option);
      }
    } else {
      field.type = "number"; field.min = String(min); field.max = String(max);
      field.step = key === "budget_usd" ? "any" : "1";
      field.required = key !== "budget_usd";
    }
    field.disabled = true;
    field.dataset.loading = "1";
    field.addEventListener("input", scheduleEstimate);
    fields[key] = field;
    const control = el("label");
    control.append(el("span", "", label), field);
    settings.append(control);
  }
  root.append(el("h3", "", "Keep-Alive"), keepAliveBox, el("h3", "", "Cache profiles"), profilesBox,
    el("h3", "", "TTL Probe"), routesBox, settings, estimateBox, actions, errors, jobBox);
  pane.append(root);
  controls();
  void catalog();
  void poll();
}

// *adding*: open Models on adding a connection, to that service ("pick" for the list of them)
async function openSettings(tab = null, adding = null) {
  // the models page while there is none to talk to; the general one after
  // the old Advanced page is each connection's Advanced settings now; a page there is not, General
  if (tab === "connections") { tab = "account"; adding = "advanced"; }
  tab = { health: "about" }[tab] || tab || (view.overview && !view.overview.ready ? "account" : "defaults");
  if (!SETTINGS_HEADS[tab]) tab = "defaults";
  let data = null, loadError = null;
  const settingsUrl = withCwd("/api/settings"), settingsLocation = locationBody();
  let poll = 0;
  let notifyNote = "";
  const savingTools = new Set();
  window.freehandWorkbench?.resetModels(adding);
  const progressSession = view.session;
  const communicationScopes = {progress_updates: progressSession ? "current" : "defaults",
    next_question: progressSession ? "current" : "defaults"};
  await openDialog((box, done) => {
    const alive = () => dialog.open && dialogResolve === done;
    const close = el("button", "icon settings-close");
    close.type = "button";
    close.setAttribute("aria-label", "Close settings");
    close.title = "Close (Esc)";
    close.append(icon("close"));
    close.addEventListener("click", () => done(null));
    const shell = el("div", "tabs");
    const nav = el("nav");
    nav.setAttribute("aria-label", "Settings sections");
    nav.append(el("div", "settings-caption", "Settings"));
    const select = el("select", "settings-select");
    select.setAttribute("aria-label", "Settings section");
    const page = el("div", "settings-page");
    const head = el("header", "page-head");
    const pane = el("div", "pane");
    page.append(head, pane);
    const post = async (path, body) => {
      try {
        data = await api(path, { ...body, ...settingsLocation });
        if (data?.values) view.notify = data.values.notify;
        draw();
        loadOverview().then(() => {
          if (!view.session && !view.loadingSession && !view.replaying) log.replaceChildren(welcome(true));
        });
        return true;
      } catch (err) {
        toast(err.message);
        if (body.expected && err.httpStatus === 409 && alive()) {
          data = null;
          await load();
        }
        return false;
      }
    };
    const set = (key, value) => post("/api/settings", { key, value });
    let modelConnection = null, refreshGeneral = false;
    const panes = {
      cache() { renderPromptCache(pane, () => alive() && tab === "cache"); },
      subagents() {
        renderSubagentSettings(pane, data.subagent, data.subagent_options, async (operation) => {
          const saved = await api("/api/settings/subagent", operation);
          if (alive()) data.subagent = saved.subagent;
          return saved;
        });
      },
      account() {
        refreshGeneral = true;
        const modelSettings = el("div", "settings-more model-settings");
        pane.append(modelSettings);
        window.freehandWorkbench?.render("models", modelSettings, {connectionId: modelConnection,
          selected: (id) => { modelConnection = id; }, saved: async () => {
          if (!alive()) return;
          data = await api(settingsUrl);
          if (alive()) draw();
        }});
      },
      defaults() {
        // * The Models panel saves connection edits independently of this dialog's settings snapshot.
        if (refreshGeneral && data.title_model) {
          refreshGeneral = false;
          data = null;
          void load();
          return;
        }
        const v = data.values;
        pane.append(el("h3", "", "Conversation"));
        const communicationSetting = (key, words) => {
          const cls = key === "progress_updates" ? "progress" : "suggestion";
          const current = communicationScopes[key] === "current" && progressSession === view.session && view.state;
          const has = (obj) => Object.prototype.hasOwnProperty.call(obj, key);
          const supported = has(v) && (!current || has(view.state));
          const on = current ? (view.state.pending?.[key] ?? view.state[key]) === true
            : (v[key] ?? words.default) === true;
          const control = toggle(on, async (enabled) => {
            // Consent, where asked, precedes persistence: cancelling, Esc or a failed save leave the switch as it was.
            control.setAttribute("aria-checked", String(on));
            control.disabled = true;
            try {
              if (enabled && words.warning && !await confirmDialog(words.question, words.warning, words.enable)) return;
              if (!alive()) return;
              if (current) {
                if (view.session !== progressSession) return;
                const result = await api(`/api/sessions/${progressSession}/config`, {key, value: enabled});
                if (view.session === progressSession) setState(result.state);
                data.values[key] = enabled;
                toast(result.state.busy ? "Applies after the current turn" : words.saved);
                draw();
              } else {
                await post("/api/settings", {key, value: enabled});
              }
            } catch (err) { toast(err.message); }
            finally {
              control.disabled = false;
              if (alive()) pane.querySelector(`.${cls}-setting .switch`)?.focus();
            }
          }, words.title);
          let shown = control, detail = words.detail;
          if (!supported) {
            detail = words.restart;
            if (window.freehandDesktop?.restartService) {
              shown = el("button", "btn", "Restart service…");
              shown.type = "button";
              shown.addEventListener("click", async () => {
                if (!await confirmDialog("Restart local service?", "Running agent tasks block restart. Local terminals "
                  + "will be closed. Conversations and saved drafts are kept.", "Restart")) return;
                shown.disabled = true;
                try {
                  keepDraft(); saveDrafts(); await window.freehandStorage.flush();
                  await window.freehandDesktop.restartService();
                } catch (err) { toast(err.message); }
                finally { shown.disabled = false; }
              });
            } else {
              shown = el("span", "hand", "Restart required");
              detail += " Stop and restart freehand web, then reopen its address.";
            }
          }
          const row = card(words.title, detail, shown);
          row.classList.add(`${cls}-setting`);
          pane.append(row);
          if (supported && progressSession && progressSession === view.session) {
            const scope = el("select");
            for (const [value, label] of [["current", "This conversation and new ones"],
              ["defaults", "New conversations"]]) {
              const option = el("option", "", label);
              option.value = value;
              scope.append(option);
            }
            scope.value = communicationScopes[key];
            scope.setAttribute("aria-label", words.apply);
            scope.addEventListener("change", () => { communicationScopes[key] = scope.value; draw(); });
            const scopeCard = card(words.apply, "", scope);
            scopeCard.classList.add(`${cls}-scope`);
            pane.append(scopeCard);
            if (current && Object.prototype.hasOwnProperty.call(view.state.pending || {}, key)) {
              pane.append(el("p", "lede", "Applies after the current turn"));
            }
          }
        };
        communicationSetting("progress_updates", {
          title: "Progress updates", default: true,
          saved: "Progress updates saved", apply: "Apply progress updates to",
          detail: "Brief updates before tools, at key findings and when work goes quiet. On by default.",
          restart: "Restart the local service to use progress updates. Reloading the window only refreshes "
            + "the interface.",
        });
        communicationSetting("next_question", {
          title: "Next question", question: "Enable next-question suggestions?", enable: "Enable suggestions",
          saved: "Next-question suggestions saved", apply: "Apply next-question suggestions to",
          detail: "A suggested next message after a reply. Tab or → accepts; nothing is sent automatically. Off by default.",
          warning: "This may increase your costs. Each suggestion sends recent conversation text to this conversation's "
            + "model in a separate request, not included in its cost counter. Cancelling cannot undo tokens already "
            + "billed. Suggestions never send themselves.",
          restart: "Restart the local service to use next-question suggestions. Reloading the window only refreshes "
            + "the interface.",
        });
        if (data.title_model) {
          renderTitleSettings(pane, data.title_model,
            (on, expected) => post("/api/settings", { key: "session_titles", value: on ? "auto" : "off",
              expected: on ? expected : undefined }), async (request) => {
              let saved;
              try { saved = await api("/api/settings/title_model", request); }
              catch (err) {
                if (err.httpStatus !== 409 || !alive()) throw err;
                toast(err.message);
                data = null;
                await load();
                return;
              }
              if (!alive()) return;
              data.title_model = saved.title_model;
              if (tab === "defaults") draw();
              toast("Title model saved");
            });
        }
        const toolSetting = (key, label, detail) => {
          if (!data[key]) return;
          const cls = key.replace("_", "-") + "-setting";
          const control = toggle(data[key].enabled, async (enabled) => {
            control.setAttribute("aria-checked", String(data[key].enabled));
            savingTools.add(key);
            control.disabled = true;
            try {
              const saved = await api(`/api/settings/${key}`, { enabled });
              if (alive()) data[key] = saved[key];
            } catch (err) { toast(err.message); }
            finally {
              savingTools.delete(key);
              if (alive()) {
                const current = pane.querySelector(`.${cls} .switch`);
                if (current) {
                  current.setAttribute("aria-checked", String(data[key].enabled));
                  current.disabled = false;
                  if (current === control) current.focus();
                }
              }
            }
          }, label);
          control.disabled = savingTools.has(key);
          const row = card(label, detail, control);
          row.classList.add(cls);
          pane.append(row);
        };
        toolSetting("file_tools", "File tools", "Allow write_file and edit_file for UTF-8 text from the next turn.");
        toolSetting("todo_tool", "Task plan",
          "Let the model use todo to track this session’s tasks from the next turn.");
        const editors = el("select");
        for (const [value, name] of [["code", "VS Code"], ["cursor", "Cursor"], ["windsurf", "Windsurf"],
          ["zed", "Zed"]]) {
          const option = el("option", "", name);
          option.value = value;
          editors.append(option);
        }
        editors.value = recall("freehand.editor", "code");
        editors.setAttribute("aria-label", "Open files in");
        editors.addEventListener("change", () => keep("freehand.editor", editors.value));
        pane.append(card("Open files in", "The editor that Open in editor uses", editors));
        pane.append(el("h3", "", "Notifications"));
        const blocked = "Notifications are blocked for this page: allow them in the browser's settings for this "
          + "site, then turn this on again.";
        // the desktop app notifies through its own process, not the page's permission (which an unsigned build denies)
        const web = !(desktop && desktop.notify);
        if (web && v.notify === "system" && window.Notification && Notification.permission === "denied") {
          notifyNote = blocked;
        }
        pane.append(card("When a reply is ready", "A notification, while you are in another window or conversation",
          toggle(v.notify === "system", async (on) => {
            notifyNote = "";
            if (on && !web) set("notify", "system");
            else if (on) {
              if (!window.Notification) { notifyNote = "This browser cannot show notifications."; draw(); return; }
              const answer = Notification.permission === "default" ? await Notification.requestPermission()
                : Notification.permission;
              if (answer === "denied") { notifyNote = blocked; draw(); return; }
              set("notify", "system");
            } else if (v.notify === "system") set("notify", null);  // the terminal's own choice (a bell) is left
            else draw();
          }, "Notify when a reply is ready")));
        if (notifyNote) pane.append(el("p", "lede warn", notifyNote));
        const limits = el("div", "settings-more");
        pane.append(limits);
        window.freehandWorkbench?.render("limits", limits);
      },
      skills() {
        // * Older servers only distinguish workbench skills and project skills by path.
        const mine = `${data.home.replaceAll("\\", "/")}/skills/`;
        const source = (skill) => skill.source ||
          (skill.path.replaceAll("\\", "/").startsWith(mine) ? "freehand" : "project");
        const groups = [["shared", "Shared personal skills (read-only)"], ["project", "From this project"]];
        for (const [group, title] of groups) {
          const skills = data.skills.filter((skill) => source(skill) === group);
          if (!skills.length) continue;
          pane.append(el("h3", "", title));
          for (const skill of skills) pane.append(card(skill.name, skill.description || short(skill.path)));
        }
        pane.append(el("h3", "", "Instructions for every conversation"));
        const where = data.instructions || `${data.home}/AGENTS.md`;
        const copyPath = el("button", "btn", "Copy path");
        copyPath.type = "button";
        copyPath.addEventListener("click", () => copy(where, "path copied"));
        pane.append(card("AGENTS.md", data.instructions ? `${short(data.instructions)}, given to the model at the `
          + "start of every conversation" : `Not written yet. Write ${short(where)} and the model reads it at the `
          + "start of every conversation.", copyPath));
      },
      about() {
        const hero = el("div", "about-hero");
        const mark = el("img");
        mark.src = "favicon.svg";
        mark.alt = "";
        const words = el("div");
        words.append(el("b", "", `Freehand ${data.version}`),
                     el("span", "", "One loop, one bash tool, and a transcript the model edits itself."));
        hero.append(mark, words);
        pane.append(hero, el("h3", "", "Where things are"));
        for (const [label, path] of [["Settings", data.paths.config], ["Conversations", data.paths.sessions]]) {
          const button = el("button", "btn", "Copy path");
          button.type = "button";
          button.addEventListener("click", () => copy(path, "path copied"));
          const row = card(label, short(path), button);
          row.querySelector(".what span")?.classList.add("mono");
          pane.append(row);
        }
        pane.append(el("p", "lede", "In the project directory, run freehand -c -p TASK to continue the latest "
          + "session, or freehand --resume ID -p TASK to continue a specific session."));
      },
    };

    const draw = () => {
      if (dialogResolve !== done) return;
      pane.replaceChildren();
      pane.dataset.tab = tab;
      const [title, detail] = SETTINGS_HEADS[tab];
      head.replaceChildren(el("h2", "", title));
      if (detail) head.append(el("p", "", detail));
      select.value = tab;
      nav.querySelectorAll("button").forEach((b) => {
        b.classList.toggle("on", b.dataset.tab === tab);
        if (b.dataset.tab === tab) b.setAttribute("aria-current", "page");
        else b.removeAttribute("aria-current");
      });
      if (!data) {
        pane.append(el("p", "lede", loadError || "Loading…"));
        if (loadError) {
          const retry = el("button", "btn settings-retry", "Try again");
          retry.type = "button";
          retry.addEventListener("click", load);
          pane.append(retry);
        }
        return;
      }
      if (WORKBENCH_TABS[tab]) { window.freehandWorkbench?.render(WORKBENCH_TABS[tab], pane); return; }
      panes[tab]();
      // a page of the workbench's with this one's own part: the person's skills above the rest, the service's
      // health below what this is
      const extra = { skills: "skills", about: "health" }[tab];
      if (extra && window.freehandWorkbench) {
        const more = el("div", "settings-more");
        if (tab === "skills") pane.prepend(more); else pane.append(more);
        window.freehandWorkbench.render(extra, more);
      }
    };
    for (const [id, label] of TABS) {
      if (SETTINGS_GROUPS[id]) nav.append(el("h3", "settings-group", SETTINGS_GROUPS[id]));
      const button = el("button", "", label);
      button.type = "button";
      button.dataset.tab = id;
      button.addEventListener("click", () => { tab = id; page.scrollTop = 0; draw(); });
      nav.append(button);
      const option = el("option", "", label);
      option.value = id;
      select.append(option);
    }
    select.addEventListener("change", () => { tab = select.value; page.scrollTop = 0; draw(); });
    shell.append(nav, page);
    box.append(select, shell, close);
    draw();
    const load = async () => {
      loadError = null;
      draw();
      pane.setAttribute("aria-busy", "true");
      try {
        const next = await api(settingsUrl);
        if (!alive()) return;
        data = next;
        draw();
      } catch (error) {
        if (!alive()) return;
        loadError = error.message;
        draw();
      } finally { pane.removeAttribute("aria-busy"); }
    };
    void load();
  }, "wide settings");
  clearInterval(poll);
  if (data) view.notify = data.values.notify;
}

function connect(which) {
  openSettings("account", which === "more" || !which ? "pick" : which);
}

// ---- wiring -------------------------------------------------------------------------------------------------------
$("continue-session").addEventListener("click", continueSession);
$("menu").append(icon("menu"));
$("more").append(icon("moreVertical"));
$("attach").append(icon("plus"));
$("composer-toggle").append(icon("down"));
$("composer-toggle").addEventListener("click", () => {
  if (view.composerCollapsed) focusComposer();
  else setComposerCollapsed(true);
});
$("new").prepend(icon("plus"));
$("add-project").append(icon("plus"));
$("new-conversation").append(icon("plus"));
for (const id of SECTIONS) setupSection(id);
$("sessions").addEventListener("scroll", markStuck, { passive: true });
new ResizeObserver(markStuck).observe($("sessions"));
$("drawer-close").append(icon("close"));
$("hide-side").append(icon("side"));
$("settings").prepend(icon("gear"));
const NEW_KEY = desktop ? `${MOD}N` : `⇧${MOD}O`;
$("new").querySelector("kbd").textContent = NEW_KEY;
if (desktop) document.documentElement.classList.add("desktop", desktop.platform === "darwin" ? "mac" : "other");

// Safari/WebKit can emit keyCode 229 with isComposing === false when confirming an IME candidate.
const composing = (event) => Boolean(event.isComposing || event.keyCode === 229);

$("composer").addEventListener("submit", (event) => {
  event.preventDefault();
  if (view.loadingSession) return;
  send();
});
input.addEventListener("input", () => {
  if (view.settingInput) return;
  view.popupDismissed = null;
  window.freehandSuggestions?.editing();
  backlog.at = -1;
  grow();
  suggest();
});
for (const event of ["keyup", "click", "select", "selectionchange"]) input.addEventListener(event, syncSlashPopup);
input.addEventListener("keydown", (event) => {
  if (composing(event)) return;
  const menu = view.popupItems.length > 0;
  if (!menu && !fileSuggestPending && !event.shiftKey && !event.altKey && !event.metaKey && !event.ctrlKey
      && (event.key === "Tab" || event.key === "ArrowRight") && window.freehandSuggestions?.accept()) {
    event.preventDefault();
  } else if (!menu && !fileSuggestPending && event.key === "Escape" && !$("next-question").hidden) {
    event.preventDefault();
    event.stopPropagation();
    window.freehandSuggestions?.cancel();
  } else if (menu && (event.key === "ArrowDown" || event.key === "ArrowUp")) {
    event.preventDefault();
    const n = view.popupItems.length;
    view.popupAt = (view.popupAt + (event.key === "ArrowDown" ? 1 : n - 1)) % n;
    showPopup(view.popupItems, view.popupPick);
  } else if (menu && (event.key === "Tab" || (event.key === "Enter" && !event.shiftKey))) {
    event.preventDefault();
    view.popupPick(view.popupItems[view.popupAt]);
  } else if ((menu || fileSuggestPending) && event.key === "Escape") {
    event.stopPropagation();
    view.popupDismissed = input.value;
    hidePopup();
  } else if ((event.key === "ArrowUp" || event.key === "ArrowDown") && !event.shiftKey && !event.altKey
             && !event.metaKey && !event.ctrlKey && input.selectionStart === input.selectionEnd
             && backlogStep(event.key === "ArrowUp")) {
    event.preventDefault();
  } else if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    send(event.metaKey || event.ctrlKey ? "queue" : "steer");
  } else if (event.key === "Enter" && event.shiftKey && input.selectionStart === input.selectionEnd) {
    const next = continueList(input.value, input.selectionStart);
    if (!next) return;
    event.preventDefault();
    // Through the editing command, so Cmd+Z takes the marker back; setRangeText where that is not available.
    input.setSelectionRange(0, input.value.length);
    if (!document.execCommand("insertText", false, next.text)) input.setRangeText(next.text, 0, input.value.length);
    input.setSelectionRange(next.at, next.at);
    grow();
  }
});
input.addEventListener("paste", (event) => {
  const files = [...(event.clipboardData?.files || [])];
  if (files.length) { event.preventDefault(); attach(files); }
});
input.addEventListener("blur", () => setTimeout(hidePopup, 150));
$("attach").addEventListener("click", () => {
  if (view.composerCollapsed) focusComposer();
  $("file").click();
});
$("file").addEventListener("change", (event) => { attach([...event.target.files]); event.target.value = ""; });
// Files dropped anywhere on the window attach to the message (the input lights up while they are over it).
const carriesFiles = (event) => [...(event.dataTransfer?.types || [])].includes("Files");
let dragDepth = 0;
document.addEventListener("dragenter", (event) => {
  if (!carriesFiles(event)) return;
  event.preventDefault();
  dragDepth += 1;
  $("composer").classList.add("drop");
});
document.addEventListener("dragover", (event) => { if (carriesFiles(event)) event.preventDefault(); });
document.addEventListener("dragleave", (event) => {
  if (!carriesFiles(event)) return;
  dragDepth = Math.max(dragDepth - 1, 0);
  if (!dragDepth) $("composer").classList.remove("drop");
});
document.addEventListener("drop", (event) => {
  if (!carriesFiles(event)) return;
  event.preventDefault();                             // never let the window navigate to the file
  dragDepth = 0;
  $("composer").classList.remove("drop");
  focusComposer();
  attach([...event.dataTransfer.files], event.shiftKey);    // with Shift, in the desktop app: their paths
});
const stop = () => {
  if (!view.state || !view.state.busy || view.state.stopping) return;
  const load = sessionLoad;
  setStopping(true);
  api(at("interrupt"), { target: "turn" }).catch((err) => {
    if (load !== sessionLoad) return;
    setStopping(false);
    notice(err.message);
  });
};
$("send").addEventListener("click", (event) => {
  if (!$("send").classList.contains("stop")) { setTimeout(() => input.focus()); return; }   // the form sends
  event.preventDefault();
  // the second click of a double click, or one just after sending, would stop the turn it has just started
  if (event.detail > 1 || Date.now() - view.sentAt < 700) { input.focus(); return; }
  stop();
  input.focus();
});
$("new").addEventListener("click", () => {
  $("app").classList.remove("nav"); drawSideButtons(); clearSession();
});

// The sidebar: in its column on a wide window (⌘B or its button hides it, and the choice is kept), else over the
// page, opened from the header and closed by a tap beside it. On a window too narrow for three columns the drawer
// takes the sidebar's place while it is open.
const app = $("app");
// over the page: on a phone, and beside the drawer on a window too narrow for three columns
const sideOver = () => innerWidth <= 1000 || (app.classList.contains("drawer") && innerWidth <= 1320);
function toggleSide() {
  if (sideOver()) app.classList.toggle("nav");
  else {
    const hide = !app.classList.contains("noside");
    app.classList.toggle("noside", hide);
    keep("noside", hide);
    $("side").classList.toggle("entering", !hide);
    if (!hide) setTimeout(() => $("side").classList.remove("entering"), 320);
  }
  drawSideButtons();
  if (sideOver() && app.classList.contains("nav")) $("quick").focus();
}
function drawSideButtons() {
  const docked = !sideOver();
  const hidden = docked && app.classList.contains("noside");
  const overlay = !docked && app.classList.contains("nav");
  const sideHidden = docked ? hidden : !overlay;
  const focusWasInside = $("side").contains(document.activeElement);
  $("side").inert = sideHidden;
  $("side").setAttribute("aria-hidden", String(sideHidden));
  document.querySelector("main").inert = overlay;
  $("drawer").inert = overlay;
  if (sideHidden && focusWasInside && !dialog.open) $("menu").focus();
  $("hide-side").title = docked ? `Hide the sidebar (${MOD}B)` : "Close the sidebar";
  $("menu").title = hidden ? `Show the sidebar (${MOD}B)` : "Sessions";
  $("menu").setAttribute("aria-label", hidden ? "Show the sidebar" : "Sessions");
  $("menu").setAttribute("aria-expanded", String(docked ? !hidden : app.classList.contains("nav")));
}
if (recall("noside", false)) app.classList.add("noside");
drawSideButtons();
addEventListener("resize", drawSideButtons);
$("menu").addEventListener("click", toggleSide);
$("hide-side").addEventListener("click", () => {
  if (sideOver()) { app.classList.remove("nav"); drawSideButtons(); } else toggleSide();
});
$("scrim").addEventListener("click", () => {
  if (app.classList.contains("nav")) { app.classList.remove("nav"); drawSideButtons(); } else closeDrawer();
});
$("settings").addEventListener("click", () => openSettings());
$("service").addEventListener("click", () => openSettings("usage"));
for (const kind of ["mouseenter", "focus"]) {
  $("service").addEventListener(kind, () => drawService(serviceLimits.name || "", true));
}
$("model").addEventListener("click", () => pickModelAndEffort());
$("drawer-close").addEventListener("click", closeDrawer);
const find = $("find");
function search(on) {
  find.parentNode.hidden = !on;
  if (on) { $("app").classList.add("nav"); drawSideButtons(); find.focus(); find.select(); return; }
  find.value = view.filter = "";
  drawSessions();
}
const filterSessions = () => search(true);
$("quick").replaceChildren(icon("search"), el("span", "", "Search"), el("kbd", "", `${MOD}K`));
$("quick").title = `Sessions, projects and actions (${MOD}K)`;
$("quick").addEventListener("click", commandPalette);
let searchTimer = 0;
find.addEventListener("input", () => {
  view.filter = find.value;
  drawSessions();
  clearTimeout(searchTimer);
  const q = find.value.trim().toLowerCase();
  if (!q) return;
  searchTimer = setTimeout(async () => {
    try {
      const { hits, projects } = await api(withCwd(`/api/search?q=${encodeURIComponent(q)}`));
      if (view.filter.trim().toLowerCase() !== q) return;      // typed on meanwhile
      view.found = { q, hits, projects: projects || [] };
      drawSessions();
    } catch { /* the names already shown stay */ }
  }, 250);
});
find.addEventListener("keydown", (event) => {
  if (event.key === "Escape") { event.stopPropagation(); search(false); $("input").focus(); }
  if (event.key === "Enter") { event.preventDefault(); $("sessions").querySelector(".row")?.click(); }
  if (event.key === "ArrowDown") { event.preventDefault(); $("sessions").querySelector(".row")?.focus(); }
});
find.addEventListener("blur", () => { if (!find.value) search(false); });
for (const node of [log, $("drawer-body")]) {
  node.addEventListener("click", fileClick);
  node.addEventListener("contextmenu", fileClick);
}
log.addEventListener("scroll", followScroll);
initPanelResize();
conversationTimeline(log, () => { view.stuck = false; syncLatest(); });
for (const node of [log, $("drawer-body")]) node.addEventListener("click", (event) => {
  const button = event.target.closest("[data-copy], [data-wrap]");
  if (!button) return;
  const block = button.closest(".code");
  if (button.hasAttribute("data-copy")) copy(block.querySelector("code").textContent, "code copied", button);
  else {
    const reading = readingPosition();
    const wrapped = block.classList.toggle("wrap");
    button.setAttribute("aria-pressed", String(wrapped));
    button.title = wrapped ? "Unwrap lines" : "Wrap lines";
    button.setAttribute("aria-label", button.title);
    restoreReading(reading);
  }
});
$("more").addEventListener("click", () => {
  if (!view.session || !view.state) return;
  const st = view.state;
  const used = st.context_window ? `${tokens(st.context_tokens)} of ${tokens(st.context_window)} tokens in context`
    : "";
  popMenu($("more"), sessionMenu(view.session, st.title, st, $("more"), [
    ...(used || st.cost ? [[used, st.cost].filter(Boolean).join(" · ")] : []),
    ["Undo those changes", () => undo()],
    ["Go back to an earlier message", () => pickRewind()],
    ["Look inside the model's context", () => showContext()],
    ["Copy the last reply", () => copyLast()],
    "-",
    ["Copy working directory", () => copy(view.state.cwd, "working directory copied")],
    "-",
  ]));
});

// The title is renamed in place: a click, or Enter on it, or F2 anywhere.
$("title").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !$("title").isContentEditable && !composing(event)) {
    event.preventDefault();
    $("title").click();
  }
});
$("title").addEventListener("click", () => {
  const title = $("title");
  if (!view.session || title.isContentEditable) return;
  title.contentEditable = "true";
  title.focus();
  document.getSelection().selectAllChildren(title);
  const finish = guard(async (save) => {
    title.contentEditable = "false";
    title.removeEventListener("keydown", keys);
    const cur = view.state?.title || "";
    const name = title.textContent.trim();
    if (!save || !view.session || !name || name === cur) { title.textContent = cur || "New conversation"; return; }
    const { state } = await api(at("title"), { title: name });
    if (state.id === view.session) setState({ ...view.state, title: state.title });
    loadOverview();
  });
  const keys = (event) => {
    if (composing(event)) return;
    if (event.key === "Enter") { event.preventDefault(); title.blur(); }
    if (event.key === "Escape") {                     // the rename is cancelled; the model is not stopped
      event.preventDefault();
      event.stopPropagation();
      title.textContent = view.state?.title || "";
      title.blur();
      input.focus();
    }
  };
  title.addEventListener("keydown", keys);
  title.addEventListener("blur", () => finish(true), { once: true });
});

// * The welcome label can show the requested folder before the server confirms its draft key.
let folderLoad = 0;
const openFolder = guard(async (folder) => {
  const load = ++folderLoad;
  const previousKey = newDraftKey();
  // * Retrying a failed lookup keeps the provisional composer and its outstanding file reads.
  const retry = view.openingCwd === folder && view.opening === false;
  if (retry) notice("");
  else clearSession(false, folder);
  const nav = sessionLoad;
  const current = () => load === folderLoad && nav === sessionLoad;
  const shown = retry ? drafts[previousKey] || "" : input.value;
  sessionAbort = typeof AbortController === "function" ? new AbortController() : null;
  let applied = false;
  const raw = loadOverview(folder, current, sessionAbort?.signal, () => { applied = true; });
  const opening = view.opening = raw.then(() => applied, () => false);
  if (retry) log.replaceChildren(welcome());
  const confirmed = await opening;
  if (!current()) return;
  sessionAbort = null;
  view.opening = confirmed ? null : false;
  if (!confirmed) {
    log.replaceChildren(welcome());
    return raw;
  }
  view.openingCwd = undefined;
  // * Snapshot the destination before merging any edits that followed the pending submit.
  if (view.sendNav?.load === nav) {
    const key = draftKey();
    view.sendNav.previousText = drafts[key];
    view.sendNav.previousImages = draftImages[key]?.slice();
    view.sendNav.previousFiles = draftFiles[key]?.slice();
  }
  bringDraft(shown, previousKey);
  log.replaceChildren(welcome());
  toBottom();
  if (!document.querySelector(".pop")) $("input").focus();
  desktop?.rememberFolder?.(view.cwd);
});
const newConversation = () => {
  $("app").classList.remove("nav");
  drawSideButtons();
  return openFolder(null);
};
const addProject = guard(async (folder) => {
  const picked = folder || (desktop ? await desktop.pickFolder()
    : await askText("Add a project", "A folder on this machine to work in, as a path.", view.cwd || "",
                    { action: "Add" }));
  if (!picked) return;
  await openFolder((await api("/api/projects", { path: picked })).path);
});
const removeProject = guard(async (p) => {
  await api("/api/projects", { path: p.path, remove: true });
  const next = sessionGroups(view.overview).find((other) => other.path !== p.path && !other.missing);
  if (p.path !== view.cwd) await loadOverview();
  else if (next) await openFolder(next.path);
  else { toast("this is the folder Freehand was opened in: it stays"); return; }
  toast("removed from the sidebar; its sessions are kept");
});
$("add-project").addEventListener("click", () => addProject());
$("new-conversation").addEventListener("click", newConversation);

// Typing with nothing to type into (after clicking the conversation, say) writes in the message input, as chat apps
// do. Not over a control that takes keys of its own, nor in a dialog.
const takesKeys = (node) => node && (node.isContentEditable || ["INPUT", "TEXTAREA", "SELECT", "BUTTON", "A",
                                                                  "SUMMARY"].includes(node.tagName));
document.addEventListener("keydown", (event) => {
  if (event.defaultPrevented) return;
  const mod = event.metaKey || event.ctrlKey;
  const active = document.activeElement;
  // a button clicked a moment ago (send, copy) takes Space and Enter, not the letters of the next message
  const pressable = active && (["BUTTON", "A", "SUMMARY"].includes(active.tagName)
                               || active.getAttribute("role") === "button");
  const typing = pressable ? event.key !== " " : !takesKeys(active);
  if (!mod && !event.altKey && !dialog.open && !active?.closest(".pop") && typing
      && (event.key.length === 1 || event.keyCode === 229)) {
    focusComposer();                                  // the key itself then lands in the input
    return;
  }
  if (composing(event)) return;                       // Esc that ends a composition (pinyin, kana) stops nothing
  if (event.key === "Escape" && !dialog.open) {
    if (document.querySelector(".pop")) leaveMenu();
    else if (!$("findbar").hidden) closeFind();
    else if (app.classList.contains("nav") && sideOver()) { app.classList.remove("nav"); drawSideButtons(); }
    else if (view.drawer) closeDrawer();
    else if (view.shelling) api(at("interrupt"), { target: "shell" }).catch(() => {});
    else if (view.state && view.state.busy) stop();
  } else if (dialog.open) {
    // ⌘N or ⌘K behind Settings changed the page under it
  } else if (mod && ((event.key.toLowerCase() === "n" && !event.shiftKey)
                     || (event.key.toLowerCase() === "o" && event.shiftKey))) {   // ⇧⌘O, as ChatGPT: browsers keep ⌘N
    event.preventDefault();
    clearSession();
  } else if (mod && event.key.toLowerCase() === "k") {
    event.preventDefault();
    commandPalette();
  } else if (mod && event.key === ",") {
    event.preventDefault();
    openSettings();
  } else if (mod && event.key.toLowerCase() === "b" && !event.shiftKey && !event.altKey) {
    event.preventDefault();
    toggleSide();
  } else if (mod && (event.key === "/" || event.code === "Slash")) {
    event.preventDefault();
    help();
  } else if (event.key === "F2" && view.session && !$("title").isContentEditable) {
    event.preventDefault();
    $("title").click();
  }
});

// ---- find in the conversation -------------------------------------------------------------------------------------
// The desktop app has no find of its own; the browser's does not open folded work. Matches are marked with the CSS
// highlight API, so the page itself is not changed, and a match in folded work opens its fold.
const finder = { ranges: [], at: -1 };
function findMatches() {
  const q = $("findtext").value.toLowerCase();
  finder.ranges = [];
  if (q) {
    const walk = document.createTreeWalker(log, NodeFilter.SHOW_TEXT);
    for (let node = walk.nextNode(); node; node = walk.nextNode()) {
      const text = node.data.toLowerCase();
      for (let i = text.indexOf(q); i >= 0; i = text.indexOf(q, i + q.length)) {
        const range = new Range();
        range.setStart(node, i);
        range.setEnd(node, i + q.length);
        finder.ranges.push(range);
      }
    }
  }
  finder.at = finder.ranges.length ? Math.min(Math.max(finder.at, 0), finder.ranges.length - 1) : -1;
  showMatch();
}
function showMatch() {
  const marks = window.CSS && CSS.highlights;
  const here = finder.ranges[finder.at];
  if (marks) {
    marks.set("find", new Highlight(...finder.ranges));
    if (here) marks.set("find-here", new Highlight(here)); else marks.delete("find-here");
  }
  $("findcount").textContent = !$("findtext").value ? "" : here ? `${finder.at + 1} of ${finder.ranges.length}`
    : "none";
  if (!here) return;
  for (let n = here.startContainer.parentElement; n && n !== log; n = n.parentElement) {
    if (n.tagName === "DETAILS" && !n.open) n.open = true;
  }
  // A match can sit deep inside command output, itself inside the bounded work panel. Centre the text, not
  // its containing <pre>, from the innermost scrollport out so it is visible through every clipping edge.
  for (let n = here.startContainer.parentElement; n; n = n.parentElement) {
    const style = getComputedStyle(n);
    const rect = here.getClientRects()[0] || here.getBoundingClientRect();
    const box = n.getBoundingClientRect();
    if (/auto|scroll/.test(style.overflowY) && n.scrollHeight > n.clientHeight) {
      n.scrollTop += rect.top + rect.height / 2 - box.top - n.clientTop - n.clientHeight / 2;
    }
    if (/auto|scroll/.test(style.overflowX) && n.scrollWidth > n.clientWidth) {
      n.scrollLeft += rect.left + rect.width / 2 - box.left - n.clientLeft - n.clientWidth / 2;
    }
    if (n === log) break;
  }
  view.stuck = false;
  syncLatest();
}
function stepMatch(by) {
  if (!finder.ranges.length) return findMatches();
  finder.at = (finder.at + by + finder.ranges.length) % finder.ranges.length;
  showMatch();
}
function openFind() {
  $("findbar").hidden = false;
  $("findtext").focus();
  $("findtext").select();
  findMatches();
}
function closeFind() {
  $("findbar").hidden = true;
  finder.ranges = [];
  if (window.CSS && CSS.highlights) { CSS.highlights.delete("find"); CSS.highlights.delete("find-here"); }
  input.focus();
}
$("findtext").addEventListener("input", () => { finder.at = 0; findMatches(); });
$("findtext").addEventListener("keydown", (event) => {
  if (event.key === "Enter") { event.preventDefault(); stepMatch(event.shiftKey ? -1 : 1); }
  if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); closeFind(); }
});
$("findprev").addEventListener("click", () => stepMatch(-1));
$("findnext").addEventListener("click", () => stepMatch(1));
$("findclose").addEventListener("click", closeFind);
document.addEventListener("keydown", (event) => {
  if (event.defaultPrevented || dialog.open) return;
  const mod = event.metaKey || event.ctrlKey;
  if (!mod || event.altKey) return;
  const key = event.key.toLowerCase();
  if (key === "f" && !event.shiftKey && desktop) { event.preventDefault(); openFind(); }   // a browser has its own
  else if (key === "g" && !$("findbar").hidden) { event.preventDefault(); stepMatch(event.shiftKey ? -1 : 1); }
});

if (desktop && desktop.onCommand) {                   // the application menu's items
  desktop.onCommand((name, value) => {
    if (dialog.open) {
      if (name === "settings" && dialog.classList.contains("settings")
          && !document.querySelector("dialog.stacked[open]")) dialog.focus();
      return;
    }
    if (name === "new") clearSession();
    else if (name === "settings") openSettings();
    else if (name === "find") commandPalette();
    else if (name === "findtext") openFind();
    else if (name === "findnext" || name === "findprev") {
      if ($("findbar").hidden) openFind(); else stepMatch(name === "findnext" ? 1 : -1);
    }
    else if (name === "folder" && value) addProject(value);
    else if (name === "sidebar") toggleSide();
    else if (name === "workbench") window.freehandWorkbench?.open(value);
    else if (name === "session" && value && value !== view.session) guard(openSession)(value);   // its notification
  });
}

// Back to the page: the session open is seen now (the tab's mark goes), and what changed meanwhile is drawn.
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && view.overview) drawSessions();
});

// A session's address pasted into a tab that has the page open, or Back and Forward, change the hash: that session
// opens. (The page's own pushState fires no hashchange.)
const missing = (err) => {
  if (err?.httpStatus === 404) {
    clearSession();
    notice("That session is not here: deleted, or from another machine.");
    return;
  }
  notice(err?.message || "Could not open this conversation.");
};
window.addEventListener("hashchange", () => {
  const id = location.hash.slice(1);
  const target = view.loadingSession || view.session || view.failedSession;
  if (id && id !== target) openSession(id).catch(missing);
  else if (!id && target) clearSession();
});

(async function start() {
  const initialLoad = sessionLoad;
  const initialNav = loadOverview.navSeq || 0;
  const wanted = location.hash.slice(1) || recall("freehand.lastSession", "");             // read now: a first message sent meanwhile sets the hash too
  try {
    // the folder last looked at (a server kept in the background was started in some other one)
    const last = (() => { try { return localStorage.getItem("freehand.cwd"); } catch { return null; } })();
    const saved = desktop?.lastFolder ? await desktop.lastFolder() : desktop ? null : undefined;
    const folder = last === "null" ? null : last || saved;
    if ((loadOverview.navSeq || 0) === initialNav && !view.session && !view.loadingSession) {
      const initialReq = loadOverview(folder);
      const sentNav = loadOverview.navSeq || 0;
      await initialReq.catch(() => {
        if ((loadOverview.navSeq || 0) === sentNav && !view.session && !view.loadingSession) {
          return loadOverview(desktop ? null : undefined);
        }
        return null;
      });
    }
    if (sessionLoad !== initialLoad || view.session || view.loadingSession) {
      // Navigation may still be loading; startup must not cancel the person's selection.
      if (log.querySelector(".welcome") && !view.session && !view.loadingSession && !view.opening && view.overview) {
        log.replaceChildren(welcome(true));
      }
    } else if (wanted) await openSession(wanted).catch(missing); else clearSession(true);
    // The overview makes the controls usable; a slow settings response must not reset them afterwards.
    const initialNotify = (await api(withCwd("/api/settings")).catch(() => ({ values: {} }))).values.notify;
    if (view.notify === undefined) view.notify = initialNotify;
  } catch (err) {
    notice(err.message);
  }
  // the sidebar follows sessions working elsewhere: often while any works, rarely otherwise
  // (and, while one works, in a tab out of sight too: its end is what a notification says)
  let last = Date.now();
  setInterval(() => {
    if (!document.hidden && !warmingRequest) refreshWarming();
    if (view.opening || loadOverview.navPromise || loadOverview.refreshing) return;
    const working = activityRows().some(rowActive);
    if (document.hidden && !working) return;
    if (!document.hidden && ($("sessions").contains(document.activeElement) || document.querySelector(".pop"))) return;
    if (!working && Date.now() - last < 20000) return;
    last = Date.now();
    refreshOverview();
  }, 3000);
})();
