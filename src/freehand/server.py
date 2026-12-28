"""`freehand web`: the sessions of this machine in a browser window, and what the desktop app shows.

A small HTTP server on the loopback interface, standard library only. It serves the page in web/ and a JSON API over
the same sessions the CLI uses (control.py runs them), with one stream of events per session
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

import csv
from contextlib import contextmanager
import io
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator

from freehand import (__version__, cache_service, connections, export, model_catalog, session, titles, update_admission,
                      update_resume, usercommands, workbench)
from freehand.api import http, mux, sse
from freehand.api.http import BODY_MAX, IMAGE_MAX, SETTINGS, ApiError, _api_parts, unexpected
from freehand.api.sse import PING_S
from freehand.control import IMAGES_MAX, ControlError, Controller
from freehand.html_preview import HTML_FILES, HTMLPreviews
from freehand.runtime import attachments, auth, providers, shellenv, subagent
from freehand.runtime.agent import SessionBusy, plan_signs

# Compatibility re-exports: callers keep importing these names from `freehand.server`.
BODY_MAX = BODY_MAX
ControlError = ControlError
_api_parts = _api_parts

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


TICKET_TTL_S = 1800.0          # a short-lived, path-scoped ticket for URLs that cannot carry an Authorization header
TICKET_ROUTES = frozenset({"images", "queued-images", "file", "pdf", "events"})
FILES_MAX = 20000              # files looked through for an @ mention
MAX_LISTED = 60                                   # projects in the sidebar, and sessions sent for each, at first
# the page's own slash commands: a command file or skill of the same name does not take their place
PAGE_COMMANDS = ("new", "model", "effort", "diff", "undo", "rewind", "context", "rename", "export", "copy",
                 "skills", "login", "settings", "help", "pin", "archive")
KEYS = {name: (f"{spec['label']} API key", spec["provider"], spec["api_key_env"])
        for name, spec in session.SERVICES.items() if spec.get("api_key_env")}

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
        self.mux_tickets: dict[str, tuple[tuple[mux.SessionBinding, ...], float]] = {}
        self.controllers: dict[str, Controller] = {}
        self._opening: dict[str, _Opening] = {}
        self._closing: set[Controller] = set()
        self.closed = False
        self.lock = threading.Lock()
        self._signin_lock = threading.Lock()
        # * Settings shows the last selected service, but switching services must not orphan a pending sign-in.
        self.signin: dict[str, Any] = {}
        self._chatgpt_signin: tuple[dict[str, Any], threading.Event] | None = None
        self.build = ""                              # set by a background server (daemon.py), for its client
        self.active = time.time()                    # the last request: a background server ends once idle
        self.workbench = workbench.Workbench(self)
        self.cache_probe = cache_service.CacheService(self.cwd)
        self.html_previews = HTMLPreviews()
        self.on_shutdown: Any = None                 # a background server: how /api/shutdown stops it
        self.update_service = False
        self._admission_lock = threading.Lock()
        self._admitted = 0
        self.draining = False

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

    def issue_mux_ticket(self, bindings: tuple[mux.SessionBinding, ...]) -> str:
        """Issue a single-use ticket bound to one ordered list of sessions and reconnect cursors."""
        ticket = secrets.token_urlsafe(32)
        now = time.time()
        with self.lock:
            self.mux_tickets = {value: item for value, item in self.mux_tickets.items() if item[1] > now}
            self.mux_tickets[ticket] = (tuple(bindings), now + mux.MUX_TICKET_TTL_S)
        return ticket

    def consume_mux_ticket(self, ticket: str) -> tuple[mux.SessionBinding, ...] | None:
        """Pop a live multiplex ticket once; a missing, expired or reused ticket returns None."""
        now = time.time()
        with self.lock:
            self.mux_tickets = {value: item for value, item in self.mux_tickets.items() if item[1] > now}
            item = self.mux_tickets.pop(ticket, None) if ticket else None
        if item is None or item[1] <= now:
            return None
        return item[0]

    def busy(self) -> bool:
        with self.lock:
            return self.cache_probe.busy() or any(c.busy or c.shell_proc is not None or c.agent.has_background_jobs()
                                                  for c in self.controllers.values())

    def update_busy(self) -> bool:
        with self._admission_lock:
            if self.draining or self._admitted:
                return True
        return self._settling()

    def _settling(self) -> bool:
        """A session can still be publishing its last writes after releasing the agent lease."""
        with self.lock:
            if self.closed or self._opening or self._closing:
                return True
            controllers = list(self.controllers.values())
        with self._signin_lock:
            pending = self._chatgpt_signin
            if pending and not (pending[0]["done"] or pending[0]["error"]):
                return True
        # * A stopped Keep-Alive can still be publishing the final billed ping after clearing its active flag.
        if any(t.name == "freehand-keepalive" for t in threading.enumerate()):
            return True
        return bool(model_catalog._models_warming) or any(c.update_busy() for c in controllers)

    @contextmanager
    def admit(self) -> Iterator[None]:
        try:
            lease = update_admission.reader()
        except update_admission.Updating as exc:
            raise ApiError(409, str(exc), code="updating") from None
        with lease:
            with self._admission_lock:
                if self.draining:
                    raise ApiError(409, "Freehand is shutting down.", code="updating")
                self._admitted += 1
            try:
                yield
            finally:
                with self._admission_lock:
                    self._admitted -= 1

    @contextmanager
    def drain_for_update(self) -> Iterator[None]:
        """Reserve shutdown before probing the worker's lease, which can disappear at any moment."""
        with self._admission_lock:
            if self.draining or self._admitted:
                raise ApiError(409, "The service cannot confirm update admission.")
            self.draining = True
        try:
            if not update_admission.closed() or self._settling():
                raise ApiError(409, "The service cannot confirm update admission.")
            yield
        except BaseException:
            # * A successful callback starts asynchronous shutdown. Only a refusal can reopen this server.
            with self._admission_lock:
                self.draining = False
            raise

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
            watched = any(c.listeners or c.channels.has_subscribers() for c in self.controllers.values())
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
        # * SSE streams may stay open indefinitely. Only opening their controllers can run session hooks.
        with self.admit():
            return self._controller(sid)

    def _controller(self, sid: str) -> Controller:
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
            controller = Controller(d, Path(session.header(d).get("cwd") or self.cwd))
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

    def update_turn(self, data: dict[str, Any], *, start: bool) -> str:
        """Verify the worker exchange before opening a controller (opening can run session hooks)."""
        try:
            request = update_resume.authorize(data, auth.home_path(), self.build, start=start)
        except (OSError, ValueError, KeyError, TypeError, IndexError, RecursionError):
            raise ApiError(409, "The service cannot confirm this update request.") from None
        sid = request["resume"]["session"]
        try:
            if start and request["phase"] not in ("idle", "stop"):
                return self.command_session(sid).resume_update(request)
            with self.lock:
                controller = self.controllers.get(sid)
            if not controller:
                return "unavailable"
            return controller.resume_update(request) if start else controller.bind_update(request)
        except SessionBusy:
            return "busy"
        except update_resume.Unavailable as exc:
            return str(exc) if str(exc) in ("draft", "busy", "stale") else "unavailable"
        except (ApiError, ControlError, OSError, ValueError, sqlite3.Error, KeyError, TypeError, RecursionError):
            return "unavailable"

    def listed_sessions(self, *, interactive_only: bool = False) -> list[dict[str, Any]]:
        found = session.all_sessions(interactive_only=interactive_only)
        known = {s["id"] for s in found}
        with self.lock:                     # a first message being set up (snapshot, files) is not on disk yet
            starting = [c for c in self.controllers.values() if c.busy and c.dir.name not in known]
        for c in starting:
            s = session.info(c.dir, interactive_only=interactive_only)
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
        found = self.listed_sessions(interactive_only=True) if found is None else found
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
        with session.header_lock(c.dir):
            data = json.loads(path.read_text(encoding="utf-8"))
            if on:
                data[name] = True
            else:
                data.pop(name, None)
            if name == "archived" and on:
                data.pop("pinned", None)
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
        with session.edit_settings() as settings:
            saved = settings.setdefault("web_projects", {})
            added = [p for p in saved.get("added") or [] if p != path]
            hidden = [p for p in saved.get("hidden") or [] if p != path]
            saved.update(added=added + [path] if listed else added, hidden=hidden if listed else hidden + [path])
        return path

    def found_projects(self, q: str, cwd: Path | None) -> list[dict[str, Any]]:
        """The sidebar's projects whose folder name has *q* in it, for the search to offer them."""
        needle = q.strip().lower()
        if not needle:
            return []
        return [{"path": p["path"], "name": p["name"], "count": p["count"]}
                for p in self.projects(cwd, limit=10**6) if needle in p["name"].lower() and not p["missing"]][:10]

    def overview(self, cwd: Path | None, limit: int = MAX_LISTED, every: Any = ()) -> dict[str, Any]:
        found = self.listed_sessions(interactive_only=True)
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
        fresh = session.new_config(cwd or self.cwd, interactive=True, settings=settings or connections.materialize({}))
        return {"version": __version__, "message_modes": ["steer", "queue"],
                "cwd": str(cwd) if cwd else None, "no_project": no_project,
                "home": str(Path.home()), "sessions": rows,
                "model": fresh.get("model"), "reasoning_effort": fresh.get("reasoning_effort"),
                "models_scope": model_catalog.models_scope(fresh), "service": model_catalog.service_text(fresh),
                "connection": fresh.get("connection_id") or "current",
                "projects": projects, "projects_total": total, "pinned": pinned,
                "trust": session.trust(cwd) if cwd else None, "project": session.project_key(cwd) if cwd else None,
                "efforts": session.model_efforts(fresh), "default_efforts": list(model_catalog.EFFORTS),
                "theme": settings.get("web_theme") or "dark",
                # not set, the page shows thoughts as text (the terminal, short of room, shows their titles); the
                # work of a turn is folded into one line either way
                "show_thinking": settings.get("show_thinking") or "full",
                "ready": self.ready(settings), "git": bool(cwd and session.git_root(cwd) is not None)}

    def ready(self, settings: dict[str, Any]) -> bool:
        """A compatible server can accept unsigned requests when no credential was selected."""
        if not settings:
            return False
        profile = session.active_profile(settings)
        if profile.get("api_base") and not profile.get("api_key_env") and profile.get("auth") in (None, "auto"):
            return session.credentials_problem(profile) is None
        return connections.credential(profile)["ready"]

    def credentials(self) -> list[dict[str, Any]]:
        """Every credential Freehand could use; never the credentials themselves."""
        store = auth.Store()
        acct = store.active() or {}
        signed_in = bool(acct.get("refresh_token"))
        rows = [{"id": "chatgpt", "label": "ChatGPT", "present": signed_in, "source": "sign-in" if signed_in else "",
                 "detail": str(acct.get("email") or acct.get("plan") or "") if signed_in else "", "primary": True}]
        rows[0]["name"] = "ChatGPT"
        saved = store.api_keys()
        for name, (label, prov, env) in KEYS.items():
            source = "environment" if os.environ.get(env) else "saved" if saved.get(env) else ""
            rows.append({"id": name, "label": label, "name": session.SERVICES[name]["label"], "present": bool(source),
                         "source": source, "detail": env, "provider": prov,
                         "primary": True})
        return rows

    @staticmethod
    def current_service(s: dict[str, Any]) -> str | None:
        """Return the selected built-in service, if any."""
        if session.legacy.unsupported(s):
            return None
        name = str(s.get("provider") or providers.RESPONSES)
        try:
            own = providers.get(name).api_base.rstrip("/")
        except Exception:                       # a provider this version does not know: not one of the rows
            return None
        base = str(s.get("api_base") or own).rstrip("/")
        if name == providers.RESPONSES and base == own:
            return "chatgpt" if plan_signs(s) else "openai"
        return session.service_of(name, base)

    def settings(self, cwd: Path | None, *, signin_service: str | None = None) -> dict[str, Any]:
        """What the settings panel shows: credentials, the defaults of new sessions, and skills."""
        s = session.load_settings() or connections.materialize({})
        profile = session.active_profile(s)
        active = s["connections"][s["active_connection"]]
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
            else:
                signin = {}
        return {"credentials": self.credentials(),
                "signin": {k: signin.get(k) for k in ("url", "error", "done", "code", "service")},
                "provider": profile.get("provider") or providers.RESPONSES,
                "model": session.new_config(cwd or self.cwd, interactive=True, settings=s).get("model"),
                "current": self.current_service(profile),
                "warning": session.legacy.WARNING if session.legacy.unsupported(profile) else None,
                "api_base": profile.get("api_base"),
                "connection_name": active["name"],
                "connection_credential": connections.credential(profile),
                "values": {k: s.get(k) for k in SETTINGS},
                "title_model": titles.settings_view(s),
                "file_tools": session.filetools.settings(s.get("file_tools", {})),
                "todo_tool": session.todotool.settings(s.get("todo_tool", {})),
                "subagent": session.subagent_settings(s.get("subagent")),
                "subagent_options": {"providers": subagent.PROVIDERS, "efforts": model_catalog.EFFORTS,
                                      "modes": subagent.MODES},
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
        others = store.has_login() or any(providers.api_key(v[2]) for v in KEYS.values())
        preset = self.preset(service) if make_default or not others else None
        if preset is not None:
            session.set_default_provider(provider, preset, credential=(env, key.strip()))
        else:
            store.set_api_key(env, key.strip())

    def use_service(self, service: str) -> None:
        """Make an already-configured built-in service (or chatgpt) the default for new sessions."""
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
        return session.service_settings(service)

    def sign_out(self, service: str) -> None:
        store = auth.Store()
        if service in KEYS:
            store.set_api_key(KEYS[service][2], None)
        elif service == "chatgpt":
            auth.logout(store)
        else:
            raise ApiError(400, "There is no such credential.")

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
                relative = Path(root).relative_to(cwd)
                names.extend((relative / f).as_posix() for f in found)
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

    def expand(self, c: Controller, text: str, prompt: str | None = None, *,
               preamble: dict[str, Any] | None = None) -> str:
        """Expand leading message commands and skills anywhere in the session's request."""
        if "/" not in text:
            return text
        project = c.agent.cfg.get("project_instructions", True) is not False
        return usercommands.expand(c.cwd, text, project, PAGE_COMMANDS, mentions=prompt, preamble=preamble) or text

    def pictures(self, c: Controller, names: Any) -> list[tuple[str, bytes]]:
        """Images kept with the session, by name, to send again (a message tried again or edited)."""
        found = []
        for name in (names if isinstance(names, list) else [])[:IMAGES_MAX]:
            try:
                found.append((str(name), attachments.stored_picture(c.dir, str(name))))
            except (OSError, ValueError):
                raise ApiError(404, "An image of that message is no longer there.") from None
        return found

    def create(self, cwd: Path | None, worktree: Any = None) -> Controller:
        """Start a session in *cwd*. Loading project instructions and skills requires a trust decision.
        An undecided folder returns "needs_trust" first."""
        with self.lock:
            if self.closed:
                raise ApiError(503, "The server is shutting down.")
        if self.workbench.migration_error and self.workbench.config_status()[0]:
            raise ApiError(409, "Fix the invalid configuration in Service health before starting a conversation.")
        settings = session.read_settings()
        if session.legacy.unsupported(session.active_profile(settings)):
            raise ApiError(409, session.legacy.WARNING)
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
                                                                   "base": base}, web=True, settings=settings)
        else:
            d = session.create(cwd, interactive=True, web=True, settings=settings)
        if str(cwd) in ((session.load_settings().get("web_projects") or {}).get("hidden") or []):
            self.list_project(cwd, True)              # worked in again: it is a project of the sidebar again
        # * The sidebar can discover the new session as soon as session.json exists.
        return self.controller(d.name)


class Handler(BaseHTTPRequestHandler):
    server_version = "freehand"
    protocol_version = "HTTP/1.1"
    hub: Hub

    def log_message(self, *args: Any) -> None:     # the terminal that started the server stays quiet
        pass

    # ---- server module globals resolved per call (tests patch these on this module) ------------------------------- #
    def max_listed(self) -> int:
        return MAX_LISTED

    def ticket_ttl(self) -> float:
        return TICKET_TTL_S

    def download_max(self) -> int:
        return DOWNLOAD_MAX

    def ping_interval(self) -> float:
        return PING_S

    def static_files(self) -> dict[str, tuple[bytes, str]]:
        return STATIC

    def theme_page(self, page: bytes) -> bytes:
        return themed(page)

    def path_of(self, raw: Any) -> Path:
        return Path(raw)

    def workbench_error(self) -> type[Exception]:
        return workbench.WorkbenchError

    def linked_file(self, c: Controller, raw: str) -> Path:
        return linked_file(c, raw)

    def linked_file_info(self, path: Path) -> dict[str, Any]:
        return linked_file_info(path)

    def file_preview(self, path: Path) -> dict[str, Any]:
        return file_preview(path)

    def linked_file_action(self, path: Path, action: str, *, browser_url: str = "", editor: str = "code") -> None:
        linked_file_action(path, action, browser_url=browser_url, editor=editor)

    def cache_action(self, action: Any, data: Any) -> dict:
        return cache_action(action, data)

    def unexpected(self, exc: Exception) -> dict[str, Any]:
        return unexpected(exc)

    # ---- HTTP boundary delegated to api.http and api.sse ----------------------------------------------------------- #
    def own_origin(self) -> set[str]:
        return http.own_origin(self)

    def own_host(self) -> bool:
        return http.own_host(self)

    def allowed(self, changing: bool, query: dict[str, str] | None = None, path: str = "") -> bool:
        return http.allowed(self, changing, query, path)

    def reply(self, status: int, body: bytes, content_type: str, headers: dict[str, str] | None = None) -> None:
        http.reply(self, status, body, content_type, headers)

    def json(self, payload: Any, status: int = 200) -> None:
        http.write_json(self, payload, status)

    def body(self) -> dict[str, Any]:
        return http.read_body(self)

    def do_GET(self) -> None:
        http.handle_get(self)

    def get(self, path: str, query: dict[str, str]) -> None:
        parts = _api_parts(path)
        # * A page already delivered before admission closed needs its saved drafts before state.js runs.
        bootstrap = path == "/api/workbench/bootstrap.js" or (
            path == "/api/ticket" and query.get("scope") == "/api/workbench/bootstrap.js")
        if bootstrap or parts in (["api", "ping"], ["api", "state"]) or (
                len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "events"):
            return http.get(self, path, query)
        with self.hub.admit():
            http.get(self, path, query)

    def do_POST(self) -> None:
        http.handle_post(self)

    def post(self, parts: list[str], data: dict[str, Any]) -> dict[str, Any]:
        if parts == ["api", "shutdown"] and "update_pid" in data:
            return http.post(self, parts, data)
        # * Keep the lease through !command result sharing, and until asynchronous work is visible to ping.
        with self.hub.admit():
            return http.post(self, parts, data)

    def events(self, c: Controller, after: int | None = None, jobs_after: int | None = None) -> None:
        sse.stream(self, c, after=after, jobs_after=jobs_after, ping_s=self.ping_interval())

    def mux_events(self, ticket: str) -> None:
        mux.stream(self, ticket, self.ping_interval())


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
