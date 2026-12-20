"""`freehand web`: the sessions of this machine in a browser window, and what the desktop app shows.

A small HTTP server on the loopback interface, standard library only. It serves the page in web/ and a JSON API over
the same sessions the terminal interface uses (control.py runs them), with one stream of events per session
(server-sent events).

Whoever can call this API can run commands as you, so three things keep it to the person who started it:
- it listens on 127.0.0.1 only;
- every request needs the token made at startup. The address `freehand web` opens carries it once; the page keeps
  it in this origin's storage and sends it with each request. URLs the browser loads itself (images, PDFs,
  EventSource, downloads and the UI bootstrap) use short-lived, path-scoped tickets instead of the token;
- the Host header must be this server's own, so a foreign name that was pointed at 127.0.0.1 (DNS rebinding) is
  refused, and a request that changes something must come from this server's own page (Origin).
"""
from __future__ import annotations

import base64
import binascii
import csv
import io
import hmac
import json
import os
import queue
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from freehand import __version__, connections, export, mcp, modelicons, session, ui, usercommands, workbench
from freehand import cache_service
from freehand.control import IMAGES_MAX, ControlError, Controller
from freehand.html_preview import HTML_FILES, HTMLPreviews
from freehand.runtime import auth, bash_jobs, providers, shellenv, subagent
from freehand.runtime.agent import COMMAND_TOOLS, SessionBusy, plan_signs

WEB = Path(__file__).resolve().parent / "web"
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".wav": "audio/wav"}
# every file of the page, by the address it is asked for at, read once: the page a server hands out is the one it
# was started with, so an update on disk does not pair a new page with the old API until the server restarts
STATIC = {"/" + ("" if p.name == "index.html" else p.name): (p.read_bytes(), TYPES[p.suffix])
          for p in sorted(WEB.iterdir()) if p.suffix in TYPES}
def themed(page: bytes) -> bytes:
    """The page with the chosen theme already on it: the opening animation and the first paint come before the
    script that asks for the settings, and would otherwise be in the system's colours."""
    try:
        theme = session.load_settings().get("web_theme") or "dark"
    except Exception:  # noqa: BLE001 - keep the default when settings cannot be read
        theme = "dark"
    if theme not in ("light", "dark"):
        return page
    return page.replace(b'<html lang="en">', b'<html lang="en" data-theme="' + theme.encode() + b'">', 1)


PING_S = 15.0                  # a comment line this often keeps an idle event stream open through proxies and sleeps
TICKET_TTL_S = 1800.0          # a short-lived, path-scoped ticket for URLs that cannot carry an Authorization header
TICKET_ROUTES = frozenset({"images", "queued-images", "file", "pdf", "events"})
BODY_MAX = 64_000_000          # a message may carry a few images
IMAGE_MAX = 4_000_000          # what the terminal interface accepts for one image
FILES_MAX = 20000              # files looked through for an @ mention
# what the page may change in config.json, and the values each takes (None: back to the default)
MAX_LISTED = 60                                   # projects in the sidebar, and sessions sent for each, at first
PICTURE = re.compile(r"\d{4}\.(png|jpg|gif|webp)")    # an image kept with a session (export.store_image)
# the page's own slash commands: a command file or skill of the same name does not take their place
PAGE_COMMANDS = ("new", "model", "effort", "diff", "undo", "rewind", "context", "rename", "export", "copy", "mcp",
                 "skills", "login", "settings", "help", "pin", "archive")
SETTINGS = {"show_thinking": (None, "titles", "full", "off"), "web_theme": (None, "system", "light", "dark"),
            "notify": (None, "bell", "system", "off"), "progress_updates": (None, False, True),
            "next_question": (None, False, True)}
KEYS = {name: (f"{spec['label']} API key", spec["provider"], spec["api_key_env"])
        for name, spec in session.SERVICES.items() if spec.get("api_key_env")}


class ApiError(Exception):
    def __init__(self, status: int, message: str, code: str = "error", **extra: Any) -> None:
        super().__init__(message)
        self.status, self.payload = status, {"error": message, "code": code, **extra}


# A reply may point at a document, not launch a program. Unknown types can still be revealed or downloaded.
PREVIEW_FILES = {".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".tif", ".tiff", ".bmp", ".heic"}
OPEN_FILES = PREVIEW_FILES | {".txt", ".md", ".csv", ".tsv", ".json", ".log", ".rtf", ".docx", ".xlsx", ".pptx",
                              ".odt", ".ods", ".odp", ".svg"}
EDITOR_FILES = {".txt", ".md", ".markdown", ".json", ".jsonl", ".log", ".csv", ".tsv", ".yaml", ".yml", ".toml",
                ".ini", ".cfg", ".xml", ".svg", ".css", ".scss", ".less", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx",
                ".py", ".pyi", ".rb", ".go", ".rs", ".java", ".c", ".h", ".cpp", ".hpp", ".cs", ".swift", ".kt",
                ".sh", ".bash", ".zsh", ".sql", ".r", ".vue", ".svelte"} | HTML_FILES
DOWNLOAD_MAX = 100_000_000
TEXT_PREVIEW_MAX = 2_000_000


def linked_file(c: Controller, raw: str) -> Path:
    """Use the session's actual cwd (also for No project), never the server's launch directory.

    Resolve symlinks before checking the same roots and registered Git worktrees used for reply images.
    A link in a reply is not permission to read or open unrelated files elsewhere on the machine.
    """
    if not isinstance(raw, str) or not raw or any(ord(ch) < 32 for ch in raw):
        raise ApiError(400, "That is not a local file path.")
    if raw.lower().startswith("file:"):
        try:
            url = urllib.parse.urlsplit(raw)
        except ValueError:
            raise ApiError(400, "That is not a local file path.") from None
        if url.netloc not in ("", "localhost") or not url.path.startswith("/"):
            raise ApiError(400, "That is not a local file path.")
        raw = url.path
        if os.name == "nt" and re.match(r"^/[a-zA-Z]:/", raw):
            raw = raw[1:]
    elif (re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", raw)
          and not (os.name == "nt" and re.match(r"^[a-zA-Z]:[/\\]", raw))):
        raise ApiError(400, "That is not a local file path.")
    raw = urllib.parse.unquote(raw)
    if raw.startswith(("//", "\\")) or any(ord(ch) < 32 for ch in raw):
        raise ApiError(400, "That is not a local file path.")
    workdir = Path(c.agent.cfg.get("workdir") or c.cwd).expanduser().resolve()
    roots = {workdir, c.dir.resolve(), Path(tempfile.gettempdir()).resolve(), Path("/tmp").resolve()}
    try:
        path = Path(raw).expanduser()
        path = (path if path.is_absolute() else workdir / path).resolve()
        if (not any(path == r or r in path.parents for r in roots)
                and not workbench.in_related_worktree(workdir, path)):
            raise ApiError(404, "This file is outside the session's working directory, its Git worktrees, "
                           "and the session or temporary directories.")
        if not path.is_file():
            raise ApiError(404, "This file no longer exists, or is not a regular file.")
        return path
    except (OSError, ValueError, RuntimeError):
        raise ApiError(404, "This file could not be found or read.") from None


def linked_file_info(path: Path) -> dict[str, Any]:
    # The executable bit is not meaningful on Windows; the extension allowlist still applies there.
    can_open = path.suffix.lower() in OPEN_FILES and (os.name == "nt" or not os.access(path, os.X_OK))
    return {"path": str(path), "name": path.name, "can_open": can_open,
            "can_browse": path.suffix.lower() in HTML_FILES,
            "can_edit": path.suffix.lower() in EDITOR_FILES or path.name in ("Makefile", "Dockerfile"),
            "can_preview": can_open and sys.platform == "darwin" and path.suffix.lower() in PREVIEW_FILES,
            "reveal_label": "Show in Finder" if sys.platform == "darwin" else "Show in folder"}


def file_preview(path: Path) -> dict[str, Any]:
    """Only data; executable documents are served separately by HTMLPreviews."""
    info = linked_file_info(path)
    image = path.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp"}
    if path.suffix.lower() in {".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".zip"}:
        raise ApiError(415, "This document type has no inline preview. "
                       "Download it or open it with an app instead.", file=info)
    if path.suffix.lower() == ".pdf":
        if path.stat().st_size > 30_000_000:
            raise ApiError(413, "PDF preview is limited to 30 MB. Use Download or Open in app.", file=info)
        with path.open("rb") as stream:
            if not stream.read(5).startswith(b"%PDF-"):
                raise ApiError(415, "This file does not look like a PDF.", file=info)
        return {**info, "kind": "pdf", "size": path.stat().st_size}
    limit = IMAGE_MAX if image else TEXT_PREVIEW_MAX
    try:
        size = path.stat().st_size
        if size > limit:
            raise ApiError(413, f"This file is too large to preview (limit {limit // 1_000_000} MB). "
                           "Download it or open it with an app instead.", file=info)
        if image:
            return {**info, "kind": "image", "size": size}
        with path.open("rb") as f:
            data = f.read(limit + 1)
        if len(data) > limit:
            raise ApiError(413, "This file grew beyond the preview limit. Download it instead.", file=info)
        text = data.decode("utf-8-sig")
        if any(ord(c) < 32 and c not in "\n\r\t\f" for c in text):
            raise ValueError
    except (UnicodeError, ValueError):
        raise ApiError(415, "This is a binary file or not UTF-8 text. "
                       "Download it or open it with an app instead.", file=info) from None
    except OSError:
        raise ApiError(404, "This file could not be found or read.") from None
    if path.suffix.lower() in (".csv", ".tsv"):
        try:
            reader = csv.reader(io.StringIO(text), delimiter="\t" if path.suffix.lower() == ".tsv" else ",")
            rows = []
            for row in reader:
                rows.append(row[:100])
                if len(rows) > 1000:
                    break
        except csv.Error:
            raise ApiError(415, "The CSV could not be parsed.", file=info) from None
        return {**info, "kind": "csv", "size": len(data), "rows": rows[:1000], "cut": len(rows) > 1000}
    return {**info, "kind": "html" if info["can_browse"] else "text", "size": len(data), "text": text}


def linked_file_action(path: Path, action: str, *, browser_url: str = "", editor: str = "code") -> None:
    info = linked_file_info(path)
    if action not in ("open", "reveal", "preview", "browser", "editor"):
        raise ApiError(400, "Unknown file action.")
    if action == "open" and not info["can_open"]:
        raise ApiError(415, "This type of file is not opened automatically. Use Show in folder or Download instead.")
    if action == "preview" and not info["can_preview"]:
        raise ApiError(415, "Preview is available for PDFs and images on macOS.")
    if action == "browser" and (not info["can_browse"] or not browser_url):
        raise ApiError(415, "Open in browser is available for HTML pages.")
    if action == "editor" and (not info["can_edit"] or editor not in ("code", "cursor", "windsurf", "zed")):
        raise ApiError(415, "Choose a supported editor and a text or code file.")
    target = browser_url if action == "browser" else str(path)
    if action == "editor":
        apps = {"code": "Visual Studio Code", "cursor": "Cursor", "windsurf": "Windsurf", "zed": "Zed"}
        # GUI installations on macOS need not install the optional shell command.
        args = ["/usr/bin/open", "-a", apps[editor], str(path)] if sys.platform == "darwin" else [editor, str(path)]
    elif sys.platform == "darwin":
        args = ["/usr/bin/open", *({"reveal": ["-R"], "preview": ["-a", "Preview"]}.get(action, [])), target]
    elif sys.platform == "win32":
        args = ["explorer.exe", "/select,", str(path)]
    else:
        args = ["xdg-open", str(path.parent) if action == "reveal" else target]
    try:
        if sys.platform == "win32" and action in ("open", "browser"):
            os.startfile(target)
            return
        # Paths are absolute, separate argv entries: spaces, quotes and shell syntax are just filename characters.
        result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=10)
        if result.returncode:
            raise ApiError(409, "The system could not open this file. Check that a suitable application is installed.")
    except (OSError, subprocess.TimeoutExpired):
        raise ApiError(409, "The system could not open this file. Use Download or Copy path instead.") from None


class _Opening:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.error: BaseException | None = None


class Hub:
    """What one server process holds: the token, the folder it was started in, and the sessions it has open."""

    def __init__(self, cwd: Path) -> None:
        self.cwd = cwd.resolve()
        self.token = secrets.token_urlsafe(24)
        self.tickets: dict[str, tuple[str, float]] = {}
        self.controllers: dict[str, Controller] = {}
        self._opening: dict[str, _Opening] = {}
        self._closing: set[Controller] = set()
        self.closed = False
        self.lock = threading.Lock()
        self._signin_lock = threading.Lock()
        # * Settings shows the last selected service, but switching services must not orphan a pending sign-in.
        self.signin: dict[str, Any] = {}
        self._chatgpt_signin: tuple[dict[str, Any], threading.Event] | None = None
        self._copilot_signin: dict[str, Any] = {}
        self.build = ""                              # set by a background server (daemon.py), for its client
        self.active = time.time()                    # the last request: a background server ends once idle
        self.workbench = workbench.Workbench(self)
        self.cache_probe = cache_service.CacheService(self.cwd)
        self.html_previews = HTMLPreviews()
        self.on_shutdown: Any = None                 # a background server: how /api/shutdown stops it

    def issue_ticket(self, scope: str, held: str = "") -> str:
        """A value for one GET scope, so an image/PDF/EventSource URL does not have to carry the session token.

        *held* is the ticket the page already has for this scope. While it is still good it is given more time
        rather than replaced, so the URLs the page built with it (an image not loaded yet, the event stream when it
        reconnects) stay good for as long as the page is open, and run out once it stops asking."""
        with self.lock:
            now = time.time()
            self.tickets = {value: item for value, item in self.tickets.items() if item[1] > now}
            ticket = held if held and self.tickets.get(held, ("", 0.0))[0] == scope else secrets.token_urlsafe(24)
            self.tickets[ticket] = (scope, now + TICKET_TTL_S)
        return ticket

    def ticket_allows(self, ticket: str, path: str) -> bool:
        with self.lock:
            item = self.tickets.get(ticket)
            if not item or item[1] <= time.time():
                self.tickets.pop(ticket, None)
                return False
            scope = item[0]
        if scope == "/api/workbench/bootstrap.js":
            return path == scope
        if scope.startswith("/api/sessions/") and scope.endswith("/") and path.startswith(scope):
            # A ticket that ends up in a copied image URL must not read the whole session.
            return path[len(scope):].split("/", 1)[0] in TICKET_ROUTES
        return False

    def busy(self) -> bool:
        with self.lock:
            return self.cache_probe.busy() or any(c.busy or c.agent.has_background_jobs()
                                                  for c in self.controllers.values())

    def warming(self) -> bool:
        """True when a loaded session is sending keep-alive pings to a model."""
        with self.lock:
            controllers = list(self.controllers.values())
        return any(c.agent.keepalive.state().get("active") for c in controllers)

    def warming_sessions(self) -> dict[str, str]:
        with self.lock:
            controllers = list(self.controllers.items())
        return {sid: status for sid, c in controllers if (status := c.warming_status())}

    def idle_for(self) -> float:
        """How long nothing has run and no page has been open (0 while either)."""
        with self.lock:
            watched = any(c.listeners for c in self.controllers.values())
        if self.busy() or watched or self.warming() or self.workbench.terminals_running():
            self.active = time.time()
            return 0.0
        return time.time() - self.active

    def folder(self, raw: Any) -> Path:
        path = Path(str(raw)).expanduser() if raw else self.cwd
        if not path.exists():
            raise ApiError(400, f"{path} does not exist.")
        if not path.is_dir():
            raise ApiError(400, f"{path} is not a folder.")
        return path.resolve()

    def location(self, data: dict[str, Any]) -> Path | None:
        """An explicit No project selection is different from omitting cwd (the server's launch folder)."""
        if data.get("no_project") in (True, "1") or ("project" in data and data["project"] is None):
            return None
        return self.folder(data.get("cwd"))

    def controller(self, sid: str) -> Controller:
        while True:
            with self.lock:
                if self.closed:
                    raise ApiError(503, "The server is shutting down.")
                c = self.controllers.get(sid)
                if c is not None and not c.closed:
                    return c
                if not sid or any(char in sid for char in ("/", "\\", ":")) or sid in (".", ".."):
                    raise ApiError(404, "No such session.")
                slot = self._opening.get(sid)
                if slot is None:
                    d = session.sessions_dir() / sid
                    if not (d / "session.json").is_file():
                        raise ApiError(404, "No such session.")
                    slot = self._opening[sid] = _Opening()
                    break
            # * Removal can win the race after publication, so recheck the registry and disk on success.
            slot.event.wait()
            if slot.error is not None:
                raise slot.error

        controller = None
        try:
            controller = Controller(d, Path(session.info(d).get("cwd") or self.cwd))
            with self.lock:
                if self.closed:
                    raise ApiError(503, "The server is shutting down.")
                self.controllers[sid] = controller
                del self._opening[sid]
                slot.event.set()
                return controller
        except BaseException as exc:
            # * Shutdown waits on the slot until even an unpublished controller has finished closing.
            try:
                if controller is not None:
                    controller.begin_close()
                    controller.wait_closed()
            finally:
                with self.lock:
                    slot.error = exc
                    del self._opening[sid]
                    slot.event.set()
            raise

    def command_session(self, sid: str) -> Controller:
        """Check the directory before opening a controller, even when a copied session UUID matches."""
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", sid):
            raise ApiError(404, "No such session.")
        root = session.sessions_dir().resolve() / sid
        marker = root / "session.json"
        try:
            if marker.resolve(strict=True) != marker or not marker.is_file():
                raise ValueError
            info = json.loads(marker.read_text(encoding="utf-8"))
            if not isinstance(info, dict) or info.get("id") != sid:
                raise ValueError
            controller = self.controller(sid)
            if controller.dir.resolve(strict=True) != root or controller.agent.bash_jobs.root != root:
                raise ValueError
        except (OSError, ValueError, RuntimeError):
            raise ApiError(404, "No such session.") from None
        return controller

    def listed_sessions(self) -> list[dict[str, Any]]:
        found = session.all_sessions()
        known = {s["id"] for s in found}
        with self.lock:                     # a first message being set up (snapshot, files) is not on disk yet
            starting = [c for c in self.controllers.values() if c.busy and c.dir.name not in known]
        for c in starting:
            s = session.info(c.dir)
            if s:
                found.append({**s, "asked": c.asked_at or s["asked"]})
        found.sort(key=lambda s: s["asked"], reverse=True)
        return found

    def projects(self, cwd: Path | None, limit: int = MAX_LISTED, every: Any = (),
                 found: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        """The sidebar's projects, each a folder with its sessions: every folder an interactive session was started
        in and every folder added by hand, less the ones taken off the list. *cwd*, the folder being looked at, is
        always there. Folders with sessions come first, the one written to last at the top (a session that is working
        does not move it), then folders without a session yet. The first *limit* projects are listed, each with its
        first MAX_LISTED sessions, or all of them for a folder in *every* (the page asked for them); pinned sessions
        come first in their project, and archived ones are left out (search finds them)."""
        saved = session.load_settings().get("web_projects") or {}
        rows: dict[str, list[dict[str, Any]]] = {}
        found = self.listed_sessions() if found is None else found
        archived: dict[str, int] = {}
        for s in found:
            folder = session.project_path(s)
            if s.get("interactive") and folder:          # a worktree's conversations are listed under its project
                if s.get("archived"):
                    archived[folder] = archived.get(folder, 0) + 1
                    rows.setdefault(folder, [])
                    continue
                rows.setdefault(folder, []).append(self.row(s))
        for listed in rows.values():
            listed.sort(key=lambda r: not r["pinned"])         # stable: pinned first, each part newest first
        fresh = [p for p in dict.fromkeys(([str(cwd)] if cwd else []) + list(reversed(saved.get("added") or [])))
                 if p not in rows and Path(p).is_dir()]
        hidden = set(saved.get("hidden") or []) - {str(cwd)}
        every = set(every)
        shown = [p for p in list(rows) + fresh if p not in hidden]
        # two folders of one name (~/a/proj, ~/b/proj) read as two "proj": the one above tells them apart
        names = [Path(p).name or p for p in shown]
        twice = {n for n in names if names.count(n) > 1}
        return [{"path": p, "name": f"{Path(p).parent.name}/{n}" if n in twice and Path(p).parent.name else n,
                 "missing": not Path(p).is_dir(),
                 "sessions": rows.get(p, []) if p in every else rows.get(p, [])[:MAX_LISTED],
                 "count": len(rows.get(p, [])), "archived": archived.get(p, 0)}
                for p, n in list(zip(shown, names))[:max(limit, 1)]]

    def row(self, s: dict[str, Any]) -> dict[str, Any]:
        """A session as the sidebar lists it."""
        c = self.controllers.get(s["id"])
        folder = session.project_path(s)
        return {"id": s["id"], "title": s.get("title") or "", "updated": s["updated"], "asked": s["asked"],
                **session.copy_path_fields(s["path"]),
                "project": Path(folder).name if folder else "No project",
                "branch": (s.get("worktree") or {}).get("branch") or "",
                "calls": s.get("turns", 0), "busy": bool(c and (c.busy or c.elsewhere)),
                "background_active": bool(c and c.agent.has_background_jobs()),
                "warming": c.warming_status() if c else None,
                "pinned": bool(s.get("pinned")), "archived": bool(s.get("archived"))}

    def flag(self, sid: str, name: str, on: bool) -> None:
        """Pin a session to the top of its project, or archive it out of the list (search still finds it). Kept in
        its session.json, as its title is."""
        c = self.controller(sid)
        path = c.dir / "session.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        if on:
            data[name] = True
        else:
            data.pop(name, None)
        if name == "archived" and on:
            data.pop("pinned", None)                         # an archived session is out of the list, pins too
        session._atomic_write_json(path, data)
        c.emit({"type": "flags", "state": c.state()})       # the other tabs

    def search(self, q: str, limit: int = 40) -> list[dict[str, Any]]:
        """The sessions whose name, project or conversation (the person's messages and the replies) has *q* in it,
        newest first, with the line it is in: the sidebar's search, which otherwise only sees the names it lists.
        Archived sessions are found too, and say so."""
        needle = q.strip().lower()
        if not needle:
            return []
        hits: list[dict[str, Any]] = []
        for s in session.all_sessions():
            if not (s.get("interactive") and s.get("cwd")):
                continue
            title = s.get("title") or ""
            line = ""
            project = self.row(s)["project"]
            if needle not in title.lower() and needle not in project.lower():
                d = session.sessions_dir() / s["id"]
                try:
                    raw = (d / "log" / "journal.jsonl").read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if needle not in raw.lower():                   # most sessions are passed over without parsing
                    continue
                said = (e.get("text") or "" for e in export.timeline(d) if e["kind"] in ("user", "assistant"))
                line = next((ln.strip() for text in said for ln in text.splitlines() if needle in ln.lower()), "")
                if not line:
                    continue                                    # only in commands or their output
                at = line.lower().index(needle)
                line = ("…" if at > 40 else "") + line[max(0, at - 40):at + 80]
            hits.append({**self.row(s), "line": line})
            if len(hits) >= limit:
                break
        return hits

    def list_project(self, raw: Any, listed: bool) -> str:
        """Put a folder on the sidebar's list of projects, or take it off. Its sessions are not touched."""
        path = str(self.folder(raw)) if listed else str(raw or "")
        if not path:
            raise ApiError(400, "Which folder?")
        saved = session.load_settings().get("web_projects") or {}
        added = [p for p in saved.get("added") or [] if p != path]
        hidden = [p for p in saved.get("hidden") or [] if p != path]
        session.save_setting("web_projects", {"added": added + [path] if listed else added,
                                              "hidden": hidden if listed else hidden + [path]})
        return path

    def found_projects(self, q: str, cwd: Path | None) -> list[dict[str, Any]]:
        """The sidebar's projects whose folder name has *q* in it, for the search to offer them."""
        needle = q.strip().lower()
        if not needle:
            return []
        return [{"path": p["path"], "name": p["name"], "count": p["count"]}
                for p in self.projects(cwd, limit=10**6) if needle in p["name"].lower() and not p["missing"]][:10]

    def overview(self, cwd: Path | None, limit: int = MAX_LISTED, every: Any = ()) -> dict[str, Any]:
        found = self.listed_sessions()
        projects = self.projects(cwd, limit=10**6, every=every, found=found)
        listed = {p["path"] for p in projects}           # a project taken off the sidebar takes its pins with it
        loose = [s for s in found if s.get("interactive") and session.project_path(s) is None]
        archived = sum(bool(s.get("archived")) for s in loose)
        loose = sorted((self.row(s) for s in loose if not s.get("archived")), key=lambda r: not r["pinned"])
        no_project = {"path": None, "name": "No project", "missing": False,
                      "sessions": loose if None in every else loose[:MAX_LISTED],
                      "count": len(loose), "archived": archived}
        # every pinned conversation, from any project or none, also above both lists: newest first, as found is
        pinned = [self.row(s) for s in found if s.get("interactive") and s.get("pinned") and not s.get("archived")
                  and (session.project_path(s) is None or session.project_path(s) in listed)]
        total, projects = len(projects), projects[:max(limit, 1)]
        rows = next((p["sessions"] for p in projects if p["path"] == str(cwd)), []) if cwd else no_project["sessions"]
        settings = session.load_settings()
        fresh = session.new_config(cwd or self.cwd, interactive=True)
        return {"version": __version__, "message_modes": ["steer", "queue"],
                "cwd": str(cwd) if cwd else None, "no_project": no_project,
                "home": str(Path.home()), "sessions": rows,
                "model": fresh.get("model"), "reasoning_effort": fresh.get("reasoning_effort"),
                "models_scope": ui.models_scope(fresh), "service": ui.service_text(fresh),
                "connection": fresh.get("connection_id") or "current",
                "projects": projects, "projects_total": total, "pinned": pinned,
                "trust": session.trust(cwd) if cwd else None, "project": session.project_key(cwd) if cwd else None,
                "efforts": session.model_efforts(fresh), "default_efforts": list(ui.EFFORTS),
                "theme": settings.get("web_theme") or "dark",
                # not set, the page shows thoughts as text (the terminal, short of room, shows their titles); the
                # work of a turn is folded into one line either way
                "show_thinking": settings.get("show_thinking") or "full",
                "ready": self.ready(settings), "git": bool(cwd and session.git_root(cwd) is not None)}

    def ready(self, settings: dict[str, Any]) -> bool:
        """Whether a new session would have something to sign its requests with."""
        cfg = {k: settings.get(k) for k in ("provider", "api_base", "api_key_env", "auth")}
        if settings.get("gateway"):
            return True
        if settings.get("active_connection"):
            from freehand import connections
            return connections.credential(settings)["ready"]
        return session.credentials_problem({k: v for k, v in cfg.items() if v is not None}) is None

    def credentials(self) -> list[dict[str, Any]]:
        """Every credential Freehand could use; never the credentials themselves."""
        store = auth.Store()
        acct = store.active() or {}
        signed_in = bool(acct.get("refresh_token"))
        rows = [{"id": "chatgpt", "label": "ChatGPT", "present": signed_in, "source": "sign-in" if signed_in else "",
                 "detail": str(acct.get("email") or acct.get("plan") or "") if signed_in else "", "primary": True}]
        rows[0]["name"] = "ChatGPT"
        from freehand.runtime import copilot
        ready = copilot.ready()
        rows.append({"id": "copilot", "name": "GitHub Copilot", "label": "GitHub Copilot",
                     "present": ready, "source": "sign-in" if ready else "",
                     "detail": copilot.cached_status().get("login", ""), "provider": providers.COPILOT,
                     "primary": True})
        saved = store.api_keys()
        for name, (label, prov, env) in KEYS.items():
            source = "environment" if os.environ.get(env) else "saved" if saved.get(env) else ""
            rows.append({"id": name, "label": label, "name": session.SERVICES[name]["label"], "present": bool(source),
                         "source": source, "detail": env, "provider": prov,
                         "primary": name in ("openai", "anthropic")})
        google = auth.google_problem() is None                  # Vertex AI: the Google Cloud sign-in, no key
        for name, spec in session.SERVICES.items():
            if spec.get("auth") == "google":
                rows.append({"id": name, "label": spec["label"], "name": spec["label"], "present": google,
                             "source": "sign-in" if google else "", "detail": "Google Cloud sign-in",
                             "provider": spec["provider"], "primary": False})
        return rows

    @staticmethod
    def current_service(s: dict[str, Any]) -> str | None:
        """Which row of credentials() new sessions use: None for a gateway or an endpoint of the person's own."""
        if s.get("gateway"):
            return None
        name = str(s.get("provider") or providers.RESPONSES)
        try:
            own = providers.get(name).api_base.rstrip("/")
        except Exception:                       # a provider this version does not know: not one of the rows
            return None
        base = str(s.get("api_base") or own).rstrip("/")
        if name == providers.COPILOT:
            return "copilot"
        if name == providers.RESPONSES and base == own:
            return "chatgpt" if plan_signs(s) else "openai"
        return session.service_of(name, base)

    def settings(self, cwd: Path | None, *, signin_service: str | None = None) -> dict[str, Any]:
        """What the settings panel shows: credentials, the defaults of new sessions, MCP servers, skills."""
        from freehand import connections
        s = session.load_settings()
        user = session.user_file()
        skills = session.skills(cwd or auth.home(), project=cwd is not None and session.trust(cwd) is True)
        shared, managed = session.skill_dirs(cwd or auth.home(), project=False)
        sources = {shared: "shared", managed: "freehand"}
        for skill in skills:
            skill["source"] = sources.get(Path(skill["path"]).parent.parent, "project")
        with self._signin_lock:
            if signin_service is None:
                signin = self.signin.copy()
            elif signin_service == "chatgpt" and self._chatgpt_signin:
                signin = self._chatgpt_signin[0].copy()
            elif signin_service == "copilot":
                signin = self._copilot_signin.copy()
            else:
                signin = {}
        return {"credentials": self.credentials(),
                "signin": {k: signin.get(k) for k in ("url", "error", "done", "code", "service")},
                "provider": s.get("provider") or providers.RESPONSES,
                "model": session.new_config(cwd or self.cwd, interactive=True).get("model"),
                "current": self.current_service(s),
                "gateway": bool(s.get("gateway")), "api_base": s.get("api_base"),
                "connection_name": (s.get("connections", {}).get(s.get("active_connection")) or {}).get("name"),
                "connection_credential": connections.credential(s),
                "values": {k: s.get(k) for k in SETTINGS},
                "file_tools": session.filetools.settings(s.get("file_tools", {})),
                "todo_tool": session.todotool.settings(s.get("todo_tool", {})),
                "subagent": session.subagent_settings(s.get("subagent")),
                "subagent_options": {"providers": subagent.PROVIDERS, "efforts": ui.EFFORTS, "modes": subagent.MODES},
                "mcp": [{"name": n, "target": mcp.describe(spec), "kind": "url" if spec.get("url") else "command"}
                        for n, spec in mcp.servers(s).items()],
                "skills": skills,
                "instructions": str(user) if user else None, "home": str(auth.home()), "version": __version__,
                "paths": {"config": str(session.settings_path()), "sessions": str(session.sessions_dir())}}

    def save_key(self, service: str, key: str, make_default: bool = False) -> None:
        """An API key typed into the page: kept in auth.json like `freehand login <service>` keeps it. The only
        credential there is (or when *make_default* is set) becomes what new sessions use."""
        if service not in KEYS or not key.strip():
            raise ApiError(400, "No key was given.")
        _, provider, env = KEYS[service]
        store = auth.Store()
        from freehand.runtime import copilot
        others = store.has_login() or copilot.ready() or any(providers.api_key(v[2]) for v in KEYS.values())
        preset = self.preset(service) if make_default or not others else None
        store.set_api_key(env, key.strip())
        if preset is not None:
            session.set_default_provider(provider, preset)

    def use_service(self, service: str) -> None:
        """Make an already-configured built-in service (or chatgpt) the default for new sessions."""
        if service == "copilot":
            session.set_default_provider(providers.COPILOT)
            return
        if service == "chatgpt":
            session.set_default_provider(providers.RESPONSES, self.preset(service))
            return
        if service not in KEYS:
            raise ApiError(400, f"Unknown service {service!r}.")
        session.set_default_provider(KEYS[service][1], self.preset(service))

    @staticmethod
    def preset(service: str) -> dict[str, Any]:
        """The settings that pick *service* out of the others on its provider. The sign-in and an OpenAI key share
        one provider, and auth says which of the two signs (without it the sign-in always would)."""
        if service == "chatgpt":
            return {"auth": "auto"}
        if service == "openai":
            return {"auth": "api_key"}
        try:
            return session.service_settings(service)
        except ValueError as exc:            # an Azure resource's name: asked for where a connection is added
            raise ApiError(400, f"{exc} Add it in Settings → Models.") from None

    def sign_out(self, service: str) -> None:
        store = auth.Store()
        if service in KEYS:
            store.set_api_key(KEYS[service][2], None)
        elif service == "copilot":
            from freehand.runtime import copilot
            try:
                copilot.invoke("logout")
            except copilot.CopilotError as exc:
                raise ApiError(400, str(exc)) from None
        elif service == "chatgpt":
            auth.logout(store)
        else:
            raise ApiError(400, "There is no such credential.")

    def sign_in_copilot(self, allow_plaintext: bool = False) -> dict[str, Any]:
        from freehand.runtime import copilot
        if not copilot.available():
            raise ApiError(400, copilot.INSTALL)
        if not allow_plaintext:
            # Nothing is started: the page asks first, so that no device code is issued for a sign-in that the
            # runtime, its keychain turned off, could then only keep in a file the person never agreed to.
            return {"service": "copilot", "consent": str(copilot.storage()), "url": None, "code": None,
                    "error": None, "done": False}
        state: dict[str, Any] = {"url": None, "code": None, "error": None, "done": False, "service": "copilot"}
        ready = threading.Event()

        def notify(message: dict) -> None:
            if message.get("login"):
                state.update(message["login"])
                ready.set()

        def run() -> None:
            try:
                result = copilot.invoke("login", notify=notify, timeout=600, data={"allow_plaintext": True})
                if not result.get("authenticated"):
                    raise copilot.CopilotError("GitHub Copilot sign-in was not completed.")
                state["done"] = True
            except copilot.CopilotError as exc:
                state["error"] = str(exc)
            except Exception:
                state["error"] = "Could not sign in with GitHub Copilot. Check the SDK installation and network."
            finally:
                ready.set()
        with self._signin_lock:
            pending = self._copilot_signin
            if pending and not (pending["done"] or pending["error"]):
                self.signin = pending
                return dict(pending)
            threading.Thread(target=run, name="freehand-copilot-signin", daemon=True).start()
            self._copilot_signin = self.signin = state
        ready.wait(1)
        return dict(state)

    def sign_in(self) -> dict[str, Any]:
        """Start the ChatGPT sign-in: the browser part happens at the address returned, and settings() says when
        it is done."""
        def opened(url: str) -> None:
            state["url"] = url
            ready.set()

        def redirect_ended() -> None:
            # * The listener stops accepting redirects before the token exchange completes.
            state["url"] = None

        def run() -> None:
            try:
                auth.login(auth.Store(), open_browser=opened, notify=lambda text: None, on_redirect_end=redirect_ended)
                state["done"] = True
            except Exception as exc:  # noqa: BLE001  (AuthError, a port in use, no network: all are told to the person)
                state["error"] = str(exc) or exc.__class__.__name__
            finally:
                ready.set()

        with self._signin_lock:
            pending = self._chatgpt_signin
            if pending and not (pending[0]["done"] or pending[0]["error"]):
                state, ready = pending
            else:
                state = {"url": None, "error": None, "done": False, "code": None, "service": None}
                ready = threading.Event()
                threading.Thread(target=run, name="freehand-signin", daemon=True).start()
                self._chatgpt_signin = state, ready
            self.signin = state
        ready.wait(20)
        return dict(state)

    def remove(self, sid: str) -> None:
        """Take a session out of the list. Its directory is moved to trash/ under Freehand's home, not deleted."""
        c = self.controller(sid)
        with c.lock:
            c.idle()
            owned = [t for t in list(self.workbench.terminals.values()) if t.owner == sid]
            if any(t.process.poll() is None for t in owned):
                raise ApiError(409, "Close this conversation's integrated terminals before deleting it.")
            c.agent.keepalive.invalidate()
            try:
                session.trash(c.dir)
            except RuntimeError:
                raise ApiError(409, "This session is working in another process. Stop it before deleting it.") from None
            except FileNotFoundError:
                raise ApiError(404, "No such session.") from None
            for terminal in owned:
                self.workbench.terminals.pop(terminal.id, None)
            c.closed = True
        with self.lock:
            if self.controllers.get(sid) is c:
                self.controllers.pop(sid, None)
            self._closing.add(c)
        try:
            c.close()
            c.emit({"type": "deleted"})
        finally:
            with self.lock:
                self._closing.discard(c)

    def files(self, cwd: Path, q: str) -> list[str]:
        """Paths in *cwd* that match what was typed after an @, best first: git's own list where there is one."""
        try:
            # -z: without it Git quotes and escapes a name with non-ASCII bytes, a quote, a backslash or a tab
            command = shellenv.git_command(*session.GIT[1:], "ls-files", "-z", "--cached", "--others",
                                           "--exclude-standard")
            out = subprocess.run(command,
                                 cwd=cwd, capture_output=True, encoding="utf-8", errors="replace", timeout=10)
            names = [n for n in out.stdout.split("\0") if n] if out.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            names = None
        if names is None:
            names = []
            for root, dirs, found in os.walk(cwd):
                dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("node_modules", "__pycache__")]
                names += [os.path.relpath(os.path.join(root, f), cwd) for f in found]
                if len(names) > FILES_MAX:
                    break
        q = q.lower()
        hits = [n for n in names[:FILES_MAX] if q in n.lower()]
        hits.sort(key=lambda n: (q not in os.path.basename(n).lower(), not os.path.basename(n).lower().startswith(q),
                                 len(n)))
        return hits[:30]

    def commands(self, cwd: Path | None, c: Controller | None) -> list[dict[str, str]]:
        """The slash commands that are messages (usercommands.py), for the page's `/` menu: the project's own only
        where the session (or, before there is one, the folder) is trusted, as for its skills."""
        project = (c.agent.cfg.get("project_instructions", True) is not False if c
                   else cwd is not None and session.trust(cwd) is True)
        return [{k: cmd[k] for k in ("name", "description", "kind")}
                for cmd in usercommands.available(c.cwd if c else cwd or auth.home(), project, PAGE_COMMANDS)]

    def expand(self, c: Controller, text: str, prompt: str | None = None) -> str:
        """Expand leading message commands and skills anywhere in the session's request."""
        if "/" not in text:
            return text
        project = c.agent.cfg.get("project_instructions", True) is not False
        return usercommands.expand(c.cwd, text, project, PAGE_COMMANDS, mentions=prompt) or text

    def pictures(self, c: Controller, names: Any) -> list[tuple[str, bytes]]:
        """Images kept with the session, by name, to send again (a message tried again or edited)."""
        found = []
        for name in (names if isinstance(names, list) else [])[:IMAGES_MAX]:
            path = c.dir / "images" / str(name)
            if not PICTURE.fullmatch(str(name)) or not path.is_file():
                raise ApiError(404, "An image of that message is no longer there.")
            found.append((str(name), path.read_bytes()))
        return found

    def create(self, cwd: Path | None, worktree: Any = None) -> Controller:
        """A new session in *cwd*, started as the terminal interface starts one: whether the folder's AGENTS.md and
        skills are loaded follows whether it is trusted, and a folder nobody has decided about is asked about first
        (code "needs_trust")."""
        with self.lock:
            if self.closed:
                raise ApiError(503, "The server is shutting down.")
        if self.workbench.config_problem():
            raise ApiError(409, "Fix the invalid configuration in Service health before starting a conversation.")
        if cwd is not None and session.trust(cwd) is None:
            raise ApiError(409, "Do you trust the files in this folder?", "needs_trust",
                           project=session.project_key(cwd))
        if worktree and cwd is not None:              # a branch and folder of its own, then the session in it
            if not isinstance(worktree, dict):
                raise ApiError(400, "Invalid worktree.")
            from freehand import gitflow
            base = str(worktree.get("base") or "")
            target = gitflow.new_worktree(cwd, worktree.get("branch"), base)
            d = session.create(target, interactive=True, worktree={"project": cwd, "branch": worktree["branch"],
                                                                   "base": base}, web=True)
        else:
            d = session.create(cwd, interactive=True, web=True)
        if str(cwd) in ((session.load_settings().get("web_projects") or {}).get("hidden") or []):
            self.list_project(cwd, True)              # worked in again: it is a project of the sidebar again
        # * The sidebar can discover the new session as soon as session.json exists.
        return self.controller(d.name)


def unexpected(exc: Exception) -> dict[str, Any]:
    """A failure nobody planned for, said as one: what to do first, and the technical detail kept apart for a bug
    report rather than shown as the message."""
    return {"error": "Something went wrong in Freehand's local service. Try again; if it happens again, Service "
                     "health in Settings has diagnostics to copy.",
            "detail": f"{exc.__class__.__name__}: {exc}"[:2000], "code": "error"}


class Handler(BaseHTTPRequestHandler):
    server_version = "freehand"
    protocol_version = "HTTP/1.1"
    hub: Hub

    def log_message(self, *args: Any) -> None:     # the terminal that started the server stays quiet
        pass

    # ---- who is asking -------------------------------------------------------------------------------------------- #
    def own_origin(self) -> set[str]:
        port = self.server.server_address[1]
        return {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}

    def own_host(self) -> bool:
        """The Host header must be this server's own, before any static file is served too (DNS rebinding)."""
        return f"http://{self.headers.get('Host', '')}" in self.own_origin()

    def allowed(self, changing: bool, query: dict[str, str] | None = None, path: str = "") -> bool:
        if not self.own_host():
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin not in self.own_origin():
            return False
        if changing and (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json":
            return False                              # a plain form posted from another page cannot be JSON
        if not changing and query:
            ticket = str(query.get("ticket") or "")
            if ticket and self.hub.ticket_allows(ticket, path):
                return True                           # EventSource, images, PDF frames and downloads cannot set headers
        given = ""
        bearer = self.headers.get("Authorization") or ""
        if bearer.startswith("Bearer "):
            given = bearer[7:]
        return hmac.compare_digest(given.encode(), self.hub.token.encode())

    # ---- replies -------------------------------------------------------------------------------------------------- #
    def reply(self, status: int, body: bytes, content_type: str, headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if self.close_connection:                     # so the browser opens another for what it sends next
            self.send_header("Connection", "close")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def json(self, payload: Any, status: int = 200) -> None:
        self.reply(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def body(self) -> dict[str, Any]:
        raw_len = (self.headers.get("Content-Length") or "0").strip()
        try:
            n = int(raw_len)
        except ValueError:
            raise ApiError(400, "Invalid Content-Length header.") from None
        if n < 0:
            raise ApiError(400, "Invalid Content-Length header.")
        if n > BODY_MAX:
            raise ApiError(413, "The request is too large.")
        try:
            data = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            raise ApiError(400, "The request body is not JSON.") from None
        if not isinstance(data, dict):
            raise ApiError(400, "The request body must be a JSON object.")
        return data

    # ---- routes --------------------------------------------------------------------------------------------------- #
    def do_GET(self) -> None:
        self.hub.active = time.time()
        url = urllib.parse.urlsplit(self.path)
        query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        if not self.own_host():
            self.reply(403, b"Not this server's host.\n", "text/plain; charset=utf-8")
            return
        if url.path.startswith("/api/model-icons/") and url.path.endswith(".svg"):
            body = modelicons.svg(url.path[len("/api/model-icons/"):-4])
            if body is None:
                self.reply(404, b"No such icon.\n", "text/plain; charset=utf-8")
                return
            # Public brand assets; still behind Host so a rebound name cannot read them.
            self.reply(200, body, "image/svg+xml", {"Cache-Control": "max-age=604800",
                                                    "Content-Security-Policy": "sandbox; default-src 'none'; "
                                                                               "style-src 'unsafe-inline'"})
            return
        if url.path in STATIC:
            if url.path == "/" and "token" in query:
                ok = hmac.compare_digest(query["token"].encode(), self.hub.token.encode())
                if not ok:
                    self.reply(403, b"This link is not valid for the running server.\n", "text/plain; charset=utf-8")
                    return
            data, kind = STATIC[url.path]
            if url.path == "/":
                data = themed(data)
            self.reply(200, data, kind, {
                "Content-Security-Policy": "default-src 'self'; img-src 'self' data: blob: "
                                           # site icons of web links in replies (md.js `webIcon`)
                                           "https://www.google.com https://*.gstatic.com; "
                                           "frame-src 'self' blob: http://localhost:* http://127.0.0.1:*; "
                                           "frame-ancestors 'none'"})
            return
        if not self.allowed(changing=False, query=query, path=url.path):
            self.reply(403, b"Open Freehand with the address `freehand web` printed; this one carries no sign-in.\n",
                       "text/plain; charset=utf-8")
            return
        try:
            self.get(url.path, query)
        except workbench.WorkbenchError as exc:
            self.json({"error": str(exc), "code": exc.code}, exc.status)
        except ApiError as exc:
            self.json(exc.payload, exc.status)
        except (ControlError, session.SettingsError) as exc:
            self.json({"error": str(exc), "code": "refused", "detail": getattr(exc, "detail", "")}, 409)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001
            self.json(unexpected(exc), 500)

    def get(self, path: str, query: dict[str, str]) -> None:
        hub = self.hub
        parts = [p for p in path.split("/") if p]
        if parts == ["api", "ticket"]:
            scope = str(query.get("scope") or "")
            if not (scope == "/api/workbench/bootstrap.js"
                    or re.fullmatch(r"/api/sessions/[A-Za-z0-9_.-]+/", scope)):
                raise ApiError(400, "That scope cannot receive a ticket.")
            self.json({"ticket": hub.issue_ticket(scope, str(query.get("held") or "")), "expires_in": TICKET_TTL_S})
        elif parts == ["api", "workbench", "bootstrap.js"]:
            values = json.dumps(workbench.workbench_state.read(), ensure_ascii=True).replace("<", "\\u003c")
            self.reply(200, ("window.freehandSavedState=" + values + ";").encode(), "text/javascript; charset=utf-8")
        elif len(parts) == 3 and parts[:2] == ["api", "workbench"]:
            self.json(hub.workbench.get(parts[2], query))
        elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "pdf":
            file = linked_file(hub.controller(parts[2]), query.get("path", ""))
            info = file_preview(file)
            if info["kind"] != "pdf":
                raise ApiError(415, "Not a PDF.")
            with file.open("rb") as stream:
                body = stream.read(30_000_001)
            if len(body) > 30_000_000:
                raise ApiError(413, "PDF is too large.")
            self.reply(200, body, "application/pdf", {"Content-Disposition": "inline",
                       "Content-Security-Policy": "sandbox; frame-ancestors 'self'"})
        elif parts == ["api", "ping"]:              # desktop heartbeat and build replacement safety
            self.json({"build": hub.build, "version": __version__,
                       "busy": hub.busy() or hub.workbench.terminals_running(),
                       "warming": hub.warming(), "pid": os.getpid()})
        elif parts == ["api", "warming"]:
            self.json(hub.warming_sessions())
        elif parts == ["api", "state"]:
            limit = int(query["projects"]) if str(query.get("projects") or "").isdigit() else MAX_LISTED
            every = [p for p in str(query.get("all") or "").split("\n") if p]
            if query.get("all_no_project") == "1":
                every.append(None)
            self.json(hub.overview(hub.location(query), limit, every))
        elif parts == ["api", "models"]:              # before there is a session: what one started here could use
            cid = query.get("connection")
            if cid:                                   # another saved connection's models, grouped in the picker
                cfg = connections.picker_config(cid, hub.location(query) or hub.cwd)
            else:
                cfg = session.new_config(hub.location(query) or hub.cwd, interactive=True)
            try:
                self.json(ui.models_reply(cfg))
            except Exception as exc:  # noqa: BLE001  (no key, no network, a service without a model list)
                code, message = connections.discovery_error(exc)
                raise ApiError(502, message, code="discovery_" + code) from None
        elif parts == ["api", "archived"]:            # a project's archived sessions, which the list leaves out
            project = None if query.get("no_project") == "1" else str(query.get("path") or "")
            self.json({"hits": [hub.row(s) for s in session.all_sessions()
                                if s.get("archived") and s.get("interactive") and session.project_path(s) == project]})
        elif parts == ["api", "commands"]:
            sid = str(query.get("session") or "")
            self.json({"commands": hub.commands(hub.location(query), hub.controller(sid) if sid else None)})
        elif parts == ["api", "settings"]:
            self.json(hub.settings(hub.location(query), signin_service=query.get("signin_service")))
        elif parts == ["api", "prompt-cache", "routes"]:
            self.json(cache_action(hub.cache_probe.catalog, query.get("discover")))
        elif parts == ["api", "prompt-cache", "status"]:
            self.json(hub.cache_probe.status())
        elif parts == ["api", "search"]:
            q = str(query.get("q") or "")[:200]
            self.json({"hits": hub.search(q), "projects": hub.found_projects(q, hub.location(query))})
        elif parts == ["api", "files"]:
            cwd = hub.location(query)
            self.json({"files": hub.files(cwd, query.get("q", "")) if cwd else []})
        elif len(parts) == 4 and parts[:2] == ["api", "mcp"] and parts[3] == "tools":
            spec = mcp.servers(session.load_settings()).get(parts[2])
            if spec is None:
                raise ApiError(404, "No such MCP server.")
            try:
                with mcp.open_client(parts[2], spec, timeout=30) as client:
                    tools = client.tools()
            except mcp.McpError as exc:
                raise ApiError(502, f"{parts[2]}: {exc}") from None
            self.json({"tools": [{"name": t["name"], "description": str(t.get("description") or "").strip()[:400]}
                                 for t in tools]})
        elif len(parts) == 3 and parts[:2] == ["api", "sessions"]:
            c = hub.controller(parts[2])
            with c.lock:
                job_seq = c.seq
            self.json({**c.conversation(), "job_seq": job_seq,
                       "asset_ticket": hub.issue_ticket(f"/api/sessions/{parts[2]}/"),
                       "asset_ticket_expires_in": TICKET_TTL_S})
        elif (len(parts) == 6 and parts[:2] == ["api", "sessions"] and parts[3] == "bash-jobs"
              and parts[5] == "tail"):
            if not bash_jobs.JOB_ID.fullmatch(parts[4]) or query.keys() - {"tail_lines", "max_bytes"}:
                raise ApiError(400, "Choose one command job and optional tail limits.")
            lines = query.get("tail_lines", str(bash_jobs.TAIL_LINES))
            limit = query.get("max_bytes", str(bash_jobs.TAIL_BYTES))
            if (not re.fullmatch(r"[0-9]{1,3}", lines) or not 1 <= int(lines) <= 500
                    or not re.fullmatch(r"[0-9]{1,5}", limit) or not 1 <= int(limit) <= 65536):
                raise ApiError(400, "Choose 1–500 tail lines and 1–65536 bytes.")
            c = hub.command_session(parts[2])
            try:
                result = c.agent.bash_jobs.tail(parts[4], int(lines), int(limit))
            except (OSError, ValueError, RuntimeError):
                raise ApiError(404, "No such command job in this session.") from None
            self.json(result)
        elif len(parts) == 5 and parts[:2] == ["api", "sessions"] and parts[3] in ("images", "queued-images"):
            if not export.PICTURE.fullmatch(parts[4]):
                raise ApiError(404, "No such image.")
            c = hub.controller(parts[2])
            folder = c.dir
            preview = None
            if parts[3] == "queued-images":
                with c.lock:
                    preview = next((data for entry in c.waiting
                                    if (data := entry.get("_previews", {}).get(parts[4]))), None)
                folder = folder / ".state" / "queue"
            path = folder / "images" / parts[4]
            if preview is None and not path.is_file():
                raise ApiError(404, "No such image.")
            kind = {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}
            self.reply(200, preview or path.read_bytes(), kind[path.suffix[1:]],
                       {"Cache-Control": "private, max-age=86400"})
        elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "file":
            data, kind = hub.controller(parts[2]).image_file(query.get("path", ""))
            self.reply(200, data, kind, {"Cache-Control": "no-store"})
        elif (len(parts) == 4 and parts[:2] == ["api", "sessions"]
              and parts[3] in ("file-info", "file-preview", "download")):
            path = linked_file(hub.controller(parts[2]), query.get("path", ""))
            if parts[3] == "file-info":
                self.json(linked_file_info(path))
            elif parts[3] == "file-preview":
                info = file_preview(path)
                if info["kind"] == "html":
                    info["preview_url"] = hub.html_previews.url(path)
                self.json(info)
            else:
                try:
                    with path.open("rb") as f:
                        if path.stat().st_size > DOWNLOAD_MAX:
                            raise ApiError(413, "This file is too large to download here. Use Show in folder instead.")
                        body = f.read(DOWNLOAD_MAX + 1)
                    if len(body) > DOWNLOAD_MAX:
                        raise ApiError(413, "This file is too large to download here. Use Show in folder instead.")
                except OSError:
                    raise ApiError(404, "This file could not be found or read.") from None
                # Never serve model-written HTML/SVG as our page's origin, even when opened outside the UI.
                self.reply(200, body, "application/octet-stream", {
                    "Content-Disposition": "attachment; filename=download; filename*=UTF-8''"
                                           + urllib.parse.quote(path.name, safe=""),
                    "Content-Security-Policy": "sandbox; default-src 'none'; frame-ancestors 'none'",
                })
        elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "changes":
            c = hub.controller(parts[2])
            sha = re.compile(r"[0-9a-f]{7,64}")
            for name in ("commit", "to"):
                if query.get(name) and not sha.fullmatch(query[name]):
                    raise ApiError(400, "That is not a checkpoint.")
            self.json(c.changes(query.get("commit"), query.get("to")))
        elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "rewind-preview":
            c = hub.controller(parts[2])
            preview = c.rewind_preview(int(query.get("n", -1)))
            try:
                hub.workbench.idle_folder(Path(c.agent.cfg.get("workdir") or c.cwd))
            except (ControlError, workbench.WorkbenchError):
                preview = {"files": [], "off": "Another conversation is working in this folder. "
                           "Only the conversation will be undone."}
            self.json(preview)
        elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "context":
            self.json(hub.controller(parts[2]).context())
        elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "export":
            c = hub.controller(parts[2])
            md = query.get("format") == "md"
            body = session.export_markdown(c.dir) if md else export.export_html(c.dir)
            ext = "md" if md else "html"
            # named after the session's title, cleaned of what a file name cannot hold; an ASCII name for old browsers
            title = re.sub(r"[\s.]+", "-", re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "", session.info(c.dir).get("title")
                                                  or "")).strip("-_")[:80]
            plain = re.sub(r"[^A-Za-z0-9_-]+", "", title).strip("-_") or c.dir.name
            wide = urllib.parse.quote(f"freehand-{title or c.dir.name}.{ext}", safe="")
            self.reply(200, body.encode("utf-8"), "text/markdown; charset=utf-8" if md else "text/html; charset=utf-8",
                       {"Content-Disposition": f'attachment; filename="freehand-{plain}.{ext}"; '
                                               f"filename*=UTF-8''{wide}",
                        "Content-Security-Policy": "sandbox"})
        elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "models":
            c = hub.controller(parts[2])
            try:
                cfg = c.agent.cfg.copy()
                self.json(ui.models_reply(cfg))
            except Exception as exc:  # noqa: BLE001  (no key, no network, a service without a model list)
                code, message = connections.discovery_error(exc)
                raise ApiError(502, message, code="discovery_" + code) from None
        elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "events":
            def cursor(raw: str | None) -> int | None:
                # * An invalid cursor represents a gap. Force a snapshot instead of silently skipping events.
                if raw is None:
                    return None
                return int(raw) if re.fullmatch(r"[0-9]{1,16}", raw) else -1

            after = cursor(self.headers.get("Last-Event-ID") or query.get("after"))
            jobs_after = cursor(query.get("jobs_after"))
            self.events(hub.controller(parts[2]), after=after, jobs_after=jobs_after)
        else:
            raise ApiError(404, "Not found.")

    def events(self, c: Controller, after: int | None = None, jobs_after: int | None = None) -> None:
        """Server-sent events: the session's state first, then any missed buffered events (Last-Event-ID), then live."""
        inbox: queue.Queue[dict[str, Any]] = queue.Queue()
        jobs = {}
        commands = {}
        returned = []
        with c.lock:
            # * A rewind must not pair pre-rewind revisions with a post-rewind snapshot.
            state = c.state()
            cursor = after if after is not None else jobs_after
            gap = c.replay_after(cursor) if cursor is not None else None
            missed = gap if after is not None else None
            jobs_resync = cursor is not None and gap is None
            if after is None and jobs_after is not None:
                # * Drafts and their images have no journal entry, even in a second history snapshot.
                draft_events = gap or ()
                if gap is None and 0 <= jobs_after < c.seq:
                    # * A missing prefix requires resync, but rewind clears the buffer and only newer drafts survive.
                    draft_events = (event for event in c.buffer if event["seq"] > jobs_after)
                for ev in draft_events:
                    if ev["type"] == "returned":
                        returned.append(ev)
                    elif ev["type"] == "turn_end" and (ev.get("give_back") or ev.get("returned_images")):
                        returned.append({"type": "returned", "seq": ev["seq"], "texts": ev.get("give_back", []),
                                         "images": ev.get("returned_images", []), "not_sent": ev.get("not_sent", [])})
                # * A completed turn can include a reply missing from the snapshot, even without a tool or retry ID.
                jobs_resync = jobs_resync or any(
                    ev["type"] in ("external", "retry_started", "turn_end") or (
                        ev["type"] in ("tool_start", "tool_end")
                        and ev.get("name") in (*COMMAND_TOOLS, "bash_jobs", "subagent", "subagent_jobs"))
                    for ev in gap or ())
                if not jobs_resync:
                    jobs = {ev["job_id"]: ev for ev in gap if ev["type"] == "subagent_job"}
                    commands = {ev["job_id"]: ev for ev in gap if ev["type"] == "bash_job"}
            c.listeners.append(inbox.put)
            hello_seq = after if missed else c.seq
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            pending: list[dict[str, Any]] = [
                {"type": "hello", "state": state, "resumed": after is not None and missed is not None,
                 "seq": hello_seq, "jobs_resync": jobs_resync, "jobs": list(jobs.values()),
                 "bash_jobs": list(commands.values()), **({"returned": returned} if returned else {})},
            ]
            # * Replayed conversation events must keep the current plan, usage and warming state advertised by hello.
            keys = ("context_tokens", "context_window", "context_share", "cost", "run_cost", "compacted_tokens",
                    "keepalive", "background_jobs", "bash_jobs", "todos", "todos_error", "todos_preserved")
            usage = {key: state[key] for key in keys}
            usage.update((key, value) for key, value in state.items()
                         if key.startswith(("subagents_", "root_cost_", "team_")))
            for event in missed or ():
                if event.get("type") in ("usage", "keepalive", "todos"):
                    continue
                if isinstance(event.get("state"), dict):
                    event = {**event, "state": {**event["state"], **usage}}
                pending.append(event)
            while True:
                if pending:
                    event: dict[str, Any] | None = pending.pop(0)
                else:
                    try:
                        event = inbox.get(timeout=PING_S)
                    except queue.Empty:
                        event = None
                if event:
                    eid = f"id: {event['seq']}\n" if "seq" in event else ""
                    data = f"{eid}data: {json.dumps(event, ensure_ascii=False)}\n\n"
                else:
                    data = ": ping\n\n"
                self.wfile.write(data.encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with c.lock:
                if inbox.put in c.listeners:
                    c.listeners.remove(inbox.put)

    def do_POST(self) -> None:
        self.hub.active = time.time()
        if not self.allowed(changing=True):
            # the body is not read: the connection cannot carry another request, which would start inside it
            self.close_connection = True
            self.json({"error": "This request did not come from Freehand's own page.", "code": "forbidden"}, 403)
            return
        try:
            self.json(self.post([p for p in urllib.parse.urlsplit(self.path).path.split("/") if p], self.body()))
        except ApiError as exc:
            if exc.status in (400, 413):              # perhaps refused before the body was read: as above
                self.close_connection = True
            self.json(exc.payload, exc.status)
        except workbench.WorkbenchError as exc:
            self.json({"error": str(exc), "code": exc.code}, exc.status)
        except (ControlError, session.SettingsError) as exc:
            self.json({"error": str(exc), "code": "refused", "detail": getattr(exc, "detail", "")}, 409)
        except Exception as exc:  # noqa: BLE001
            self.json(unexpected(exc), 500)

    def post(self, parts: list[str], data: dict[str, Any]) -> dict[str, Any]:
        hub = self.hub
        if parts == ["api", "model-icons"]:          # the brand icons of model names, asked for in one batch
            asked = data.get("models") if isinstance(data.get("models"), list) else []
            names = [str(n)[:200] for n in asked[:1000] if n]
            return {"icons": modelicons.icons_for(names)}
        if len(parts) == 3 and parts[:2] == ["api", "workbench"]:
            try:
                return hub.workbench.post(parts[2], data)
            except ValueError as exc:
                if isinstance(exc, workbench.WorkbenchError):
                    raise
                raise workbench.WorkbenchError(str(exc)) from None
        if parts == ["api", "shutdown"]:             # a background server being replaced by a newer build
            if hub.on_shutdown is None:
                raise ApiError(404, "Not found.")
            if hub.busy():
                raise ApiError(409, "Something is running here.")
            hub.on_shutdown()
            return {"ok": True}
        if parts == ["api", "trust"]:
            session.set_trust(hub.folder(data.get("cwd")), bool(data.get("trusted")))
            return {"ok": True}
        if parts == ["api", "sessions"]:
            return {"id": hub.create(hub.location(data), data.get("worktree")).dir.name}
        if parts == ["api", "projects"]:
            return {"path": hub.list_project(data.get("path"), not data.get("remove"))}
        if parts == ["api", "settings"]:
            key, value = str(data.get("key")), data.get("value")
            if (key not in SETTINGS or value not in SETTINGS[key]
                    or (key in ("progress_updates", "next_question")
                        and value is not None and type(value) is not bool)):
                raise ApiError(400, f"{key} cannot be set to that here.")
            if value is None:
                with session._settings_lock():
                    kept = session.read_settings()
                    kept.pop(key, None)
                    session.write_settings(kept)
            else:
                session.save_setting(key, value)
            return hub.settings(hub.location(data))
        if len(parts) == 3 and parts[:2] == ["api", "prompt-cache"]:
            service = hub.cache_probe
            operations = {"estimate": service.estimate, "start": service.start, "cancel": service.cancel,
                          "apply": service.apply, "manual": service.manual}
            action = operations.get(parts[2])
            if parts[2] == "keepalive":
                result = {"keepalive": cache_action(session.save_keepalive_options, data)}
            elif action:
                result = cache_action(action, data)
            else:
                raise ApiError(404, "Not found.")
            if parts[2] in ("keepalive", "apply", "manual"):
                with hub.lock:
                    controllers = list(hub.controllers.values())
                for controller in controllers:
                    controller.agent.keepalive.invalidate()
                    # * Profile notices also change when there is no retained prefix to invalidate.
                    controller.publish_keepalive()
            return result
        if parts in (["api", "settings", "file_tools"], ["api", "settings", "todo_tool"]):
            try:
                if parts[2] == "todo_tool":
                    return {"todo_tool": session.save_todo_tool_settings(data)}
                return {"file_tools": session.save_file_tools_settings(data)}
            except session.SettingsError as exc:
                raise ApiError(400, str(exc)) from None
        if parts == ["api", "settings", "subagent"]:
            try:
                return {"subagent": session.save_subagent_settings(data)}
            except UnicodeError:
                raise ApiError(400, "Subagent settings must contain valid Unicode text.") from None
            except ValueError as exc:
                message = str(exc).encode("utf-8", errors="backslashreplace").decode("utf-8")
                raise ApiError(400, message) from None
        if parts == ["api", "login"]:
            if data.get("service") == "chatgpt":
                return {"signin": hub.sign_in()}
            if data.get("service") == "copilot":
                return {"signin": hub.sign_in_copilot(data.get("allow_plaintext") is True)}
            hub.save_key(str(data.get("service")), str(data.get("key") or ""),
                         make_default=bool(data.get("default")))
            return hub.settings(hub.location(data))
        if parts == ["api", "provider"]:
            hub.use_service(str(data.get("service") or ""))
            return hub.settings(hub.location(data))
        if parts == ["api", "logout"]:
            hub.sign_out(str(data.get("service")))
            return hub.settings(hub.location(data))
        if parts == ["api", "mcp"]:
            name, raw = str(data.get("name") or ""), session.read_settings().get("mcp_servers")
            raw = raw if isinstance(raw, dict) else {}
            if data.get("remove"):
                session.save_setting("mcp_servers", {k: v for k, v in raw.items() if k != name})
                return hub.settings(hub.location(data))
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name):
                raise ApiError(400, "A server's name is letters, digits, `_`, `.` and `-`.")
            if "command_line" in data or "pairs_line" in data:
                argv, pairs = workbench.parse_mcp(str(data.get("command_line") or ""),
                                                   str(data.get("pairs_line") or ""))
                data = {**data, "argv": argv, "pairs": pairs}
            pairs = {k: v for k, v in (data.get("pairs") or {}).items() if isinstance(k, str) and isinstance(v, str)}
            if str(data.get("url") or "").startswith(("http://", "https://")):
                spec: dict[str, Any] = {"url": str(data["url"]), **({"headers": pairs} if pairs else {})}
            elif isinstance(data.get("argv"), list) and data["argv"] and all(isinstance(a, str) for a in data["argv"]):
                spec = {"command": data["argv"][0], "args": data["argv"][1:], **({"env": pairs} if pairs else {})}
            else:
                raise ApiError(400, "Give the command that starts the server, or its http(s) address.")
            session.save_setting("mcp_servers", {**raw, name: spec})
            return hub.settings(hub.location(data))
        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "cancel-bash-job":
            job_id = data.get("job_id")
            if set(data) != {"job_id"} or not isinstance(job_id, str) or not bash_jobs.JOB_ID.fullmatch(job_id):
                raise ApiError(400, "Choose one background command job.")
            c = hub.command_session(parts[2])
            try:
                if not any(job["job_id"] == job_id for job in c.agent.bash_jobs.snapshot(include_external=True)):
                    raise ApiError(404, "No such command job in this session.")
                c.agent.bash_jobs.cancel([job_id], check_binding=True, defer=True)
            except SessionBusy:
                raise ApiError(409, "This session is working in another process.") from None
            except (OSError, ValueError, RuntimeError):
                raise ApiError(404, "No such command job in this session.") from None
            return {"ok": True, "job_id": job_id}
        if len(parts) == 4 and parts[:2] == ["api", "sessions"]:
            if parts[3] == "interrupt" and "target" in data and data["target"] not in ("shell", "turn"):
                raise ApiError(400, "Choose the command or the turn to stop.")
            if parts[3] == "retry":
                retry_id = data.get("retry_id")
                if set(data) != {"retry_id"} or not isinstance(retry_id, str) or not retry_id:
                    raise ApiError(400, "Choose a failed model request.")
                # * Opening a controller runs session hooks. A stale click must never open another session.
                with hub.lock:
                    c = hub.controllers.get(parts[2])
                if c is None:
                    raise ApiError(409, "Reopen the conversation before retrying.")
                return {"result": c.retry_model(retry_id)}
            c, action = hub.controller(parts[2]), parts[3]
            if action == "file-action":
                path = linked_file(c, data.get("path", ""))
                action = str(data.get("action", ""))
                url = hub.html_previews.url(path) if action == "browser" and path.suffix.lower() in HTML_FILES else ""
                linked_file_action(path, action, browser_url=url, editor=str(data.get("editor", "code")))
                return {"ok": True}
            if action == "message":
                images = []
                for img in (data.get("images") or [])[:IMAGES_MAX]:
                    try:
                        raw = base64.b64decode(str(img.get("data") or ""), validate=True)
                    except (binascii.Error, ValueError, AttributeError):
                        raise ApiError(400, "An image could not be read.") from None
                    if len(raw) > IMAGE_MAX:
                        raise ApiError(413, f"{img.get('name') or 'An image'} is larger than 4 MB.")
                    images.append((str(img.get("name") or "image"), raw))
                images += hub.pictures(c, data.get("pictures"))       # kept with the session: sent once more
                mode = data.get("mode", "steer")
                if mode not in ("steer", "queue"):
                    raise ApiError(400, "Message mode must be steer or queue.")
                text = str(data.get("text") or "")
                prompt = data.get("prompt") if isinstance(data.get("prompt"), str) else None
                expanded = hub.expand(c, text, prompt)
                return {"result": c.send(expanded, images[:IMAGES_MAX], mode=mode, display=text, source=prompt)}
            if action == "shell":
                return c.shell(str(data.get("command") or ""), share=data.get("share") is not False)
            if action == "revert-files":
                paths = data.get("paths")
                if not (isinstance(paths, list) and paths and all(isinstance(p, str) for p in paths)):
                    raise ApiError(400, "Choose the files to put back.")
                hub.workbench.idle_folder(Path(c.agent.cfg.get("workdir") or c.cwd), jobs_only=True)
                return c.revert_files(paths)
            if action == "put-back":
                hub.workbench.idle_folder(Path(c.agent.cfg.get("workdir") or c.cwd))
                return {**c.put_back(), "state": c.state()}
            if action == "undo":
                hub.workbench.idle_folder(Path(c.agent.cfg.get("workdir") or c.cwd))
                return {**c.undo(), "state": c.state()}
            if action == "rewind":
                c.idle()
                if data.get("what") in ("code", "both"):
                    try:
                        hub.workbench.idle_folder(Path(c.agent.cfg.get("workdir") or c.cwd))
                    except (ControlError, workbench.WorkbenchError):
                        raise ApiError(409, "Another conversation is working in this folder. "
                                       "Uncheck ‘Revert file changes’ to undo the conversation only, "
                                       "or stop that conversation first.", code="folder_busy") from None
                n = int(data.get("n", -1))
                asked = [e for e in c.conversation()["history"] if e["type"] == "user" and e.get("n") == n]
                done = c.rewind(n, str(data.get("what")), force=data.get("force") is True)
                # the message's images, for the input (or to send again): they stay in the session's folder
                pictures = asked[0].get("pictures", []) if asked and done["conversation"] else []
                return {**done, "pictures": pictures, **c.conversation()}
            if action == "flag":
                name = str(data.get("name"))
                if name not in ("pinned", "archived"):
                    raise ApiError(400, "A session is pinned or archived.")
                hub.flag(parts[2], name, bool(data.get("on")))
                return {"state": c.state()}
            if action == "branch":
                return {"id": c.branch(int(data.get("n", -1))).name}
            if action == "delete":
                hub.remove(parts[2])
                return {"ok": True}
            if action == "interrupt":
                c.interrupt(target=data.get("target"))
                return {"ok": True}
            if action == "cancel-subagent":
                job_id = data.get("job_id")
                if (set(data) != {"job_id"} or not isinstance(job_id, str)
                        or not re.fullmatch(r"job_[0-9a-f]{32}", job_id)):
                    raise ApiError(400, "Choose one background subagent job.")
                try:
                    c.agent.subagent_jobs.cancel([job_id])
                except ValueError:
                    raise ApiError(404, "No such background job in this session.") from None
                return {"ok": True, "job_id": job_id}
            if action == "unqueue":
                c.unqueue(str(data.get("text") or ""), queue_id=str(data.get("queue_id") or ""))
                return {"state": c.state()}
            if action == "suggestion":
                return c.suggest(str(data.get("turn") or ""), cancel=data.get("cancel") is True)
            if action == "keepalive":
                turn, operation = data.get("turn"), data.get("action")
                if not isinstance(turn, str) or not re.fullmatch(r"[a-f0-9]{32}", turn) or operation not in (
                        "start", "stop", "repeat", "once") or data.keys() - {"turn", "action"}:
                    raise ApiError(400, "Choose a turn and a Keep-Alive action.")
                try:
                    return c.keep_warm(turn, action=operation)
                except ValueError as exc:
                    raise ApiError(409, "Keep-Alive is unavailable for this turn.", code=f"keepalive_{exc}") from None
            if action == "config":
                c.configure(str(data.get("key")), data.get("value"))
                return {"state": c.state()}
            if action == "title":
                session.set_title(c.dir, " ".join(str(data.get("title") or "").split())[:200])
                c.emit({"type": "title", "title": c.state().get("title") or ""})   # the other tabs
                return {"state": c.state()}
        raise ApiError(404, "Not found.")


def cache_action(action: Any, data: Any) -> dict:
    try:
        return action(data)
    except (session.SettingsError, workbench.WorkbenchError):
        raise
    except cache_service.Conflict as exc:
        raise ApiError(409, str(exc), code="cache_conflict") from None
    except ValueError as exc:
        message = str(exc).encode("utf-8", errors="backslashreplace").decode("utf-8")
        raise ApiError(400, message, code="cache_input") from None


def make_server(cwd: Path, port: int = 0) -> tuple[ThreadingHTTPServer, Hub]:
    hub = Hub(cwd)
    handler = type("FreehandHandler", (Handler,), {"hub": hub})
    httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
    httpd.daemon_threads = True
    close = httpd.server_close

    def close_workbench() -> None:
        with hub.lock:
            hub.closed = True
            controllers = list(dict.fromkeys([*hub.controllers.values(), *hub._closing]))
            opening = list(hub._opening.values())
        # * Publication and this snapshot share the lock. Later completions close themselves before signalling.
        for slot in opening:
            slot.event.wait()
        with hub.lock:
            controllers = list(dict.fromkeys([*controllers, *hub.controllers.values(), *hub._closing]))
        for controller in controllers:
            controller.begin_close()
        hub.cache_probe.close()
        for controller in controllers:
            controller.wait_closed()
        hub.workbench.close()
        hub.html_previews.close()
        close()

    httpd.server_close = close_workbench
    return httpd, hub


def address(httpd: ThreadingHTTPServer, hub: Hub) -> str:
    return f"http://127.0.0.1:{httpd.server_address[1]}/?token={hub.token}"
