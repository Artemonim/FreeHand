"""HTTP transport boundary for `freehand web`: access checks, request/response helpers and route dispatch.

`freehand.server.Handler` subclasses `BaseHTTPRequestHandler`, owns the Hub and passes itself as the host here.
Beyond the request fields of `BaseHTTPRequestHandler`, the host exposes the server module's patchable helpers and
constants as call-time hooks. This module never imports `freehand.server`, `freehand.control` or
`freehand.workbench`, keeping dependencies one-way.
"""
from __future__ import annotations

import base64
import binascii
import hmac
import json
import os
import re
import socket
import time
import urllib.parse
from contextlib import nullcontext, suppress
from typing import Any

from freehand import __version__, connections, export, model_catalog, modelicons, session, titles, ui_state
from freehand.api import mux, schemas, sse
from freehand.api.events import ControlError, IMAGES_MAX
from freehand.html_preview import HTML_FILES
from freehand.runtime import attachments, bash_jobs
from freehand.runtime.agent import SessionBusy

BODY_MAX = 64_000_000          # a message may carry a few images
_REJECT_DRAIN_TIMEOUT_S = 0.5
IMAGE_MAX = 4_000_000
# what the page may change in config.json, and the values each takes (None: back to the default)
SETTINGS = {"show_thinking": (None, "titles", "full", "off"), "web_theme": (None, "system", "light", "dark"),
            "notify": (None, "bell", "system", "off"), "progress_updates": (None, False, True),
            "next_question": (None, False, True), "session_titles": (None, "auto", "off")}


class ApiError(Exception):
    def __init__(self, status: int, message: str, code: str = "error", **extra: Any) -> None:
        super().__init__(message)
        self.status, self.payload = status, {"error": message, "code": code, **extra}


def unexpected(exc: Exception) -> dict[str, Any]:
    """A failure nobody planned for, said as one: what to do first, and the technical detail kept apart for a bug
    report rather than shown as the message."""
    return {"error": "Something went wrong in Freehand's local service. Try again; if it happens again, Service "
                     "health in Settings has diagnostics to copy.",
            "detail": f"{exc.__class__.__name__}: {exc}"[:2000], "code": "error"}


def _api_parts(path: str) -> list[str]:
    """Route both UI state URLs through the same validation and revision handling."""
    parts = [p for p in path.split("/") if p]
    return ["api", "workbench", "state"] if parts == ["api", "ui-state"] else parts


# ---- who is asking and how to answer ----------------------------------------------------------------------------- #
def own_origin(host: Any) -> set[str]:
    port = host.server.server_address[1]
    return {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}


def own_host(host: Any) -> bool:
    """The Host header must be this server's own, before any static file is served too (DNS rebinding)."""
    return f"http://{host.headers.get('Host', '')}" in own_origin(host)


def allowed(host: Any, changing: bool, query: dict[str, str] | None = None, path: str = "") -> bool:
    if not own_host(host):
        return False
    origin = host.headers.get("Origin")
    if origin is not None and origin not in own_origin(host):
        return False
    if changing and (host.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json":
        return False                              # a plain form posted from another page cannot be JSON
    if not changing and query:
        ticket = str(query.get("ticket") or "")
        if ticket and host.hub.ticket_allows(ticket, path):
            return True                           # EventSource, images, PDF frames and downloads cannot set headers
    given = ""
    bearer = host.headers.get("Authorization") or ""
    if bearer.startswith("Bearer "):
        given = bearer[7:]
    return hmac.compare_digest(given.encode(), host.hub.token.encode())


def reply(host: Any, status: int, body: bytes, content_type: str,
          headers: dict[str, str] | None = None) -> None:
    host.send_response(status)
    host.send_header("Content-Type", content_type)
    host.send_header("Content-Length", str(len(body)))
    host.send_header("Cache-Control", "no-store")
    host.send_header("X-Content-Type-Options", "nosniff")
    host.send_header("Referrer-Policy", "no-referrer")
    if host.close_connection:                     # so the browser opens another for what it sends next
        host.send_header("Connection", "close")
    for k, v in (headers or {}).items():
        host.send_header(k, v)
    host.end_headers()
    host.wfile.write(body)


def write_json(host: Any, payload: Any, status: int = 200) -> None:
    reply(host, status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")


def read_body(host: Any) -> dict[str, Any]:
    raw_len = (host.headers.get("Content-Length") or "0").strip()
    try:
        n = int(raw_len)
    except ValueError:
        raise ApiError(400, "Invalid Content-Length header.") from None
    if n < 0:
        raise ApiError(400, "Invalid Content-Length header.")
    if n > BODY_MAX:
        raise ApiError(413, "The request is too large.")
    try:
        data = json.loads(host.rfile.read(n) or b"{}")
    except ValueError:
        raise ApiError(400, "The request body is not JSON.") from None
    if not isinstance(data, dict):
        raise ApiError(400, "The request body must be a JSON object.")
    return data


# ---- GET dispatch ------------------------------------------------------------------------------------------------ #
def handle_get(host: Any) -> None:
    host.hub.active = time.time()
    url = urllib.parse.urlsplit(host.path)
    query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
    if not own_host(host):
        host.reply(403, b"Not this server's host.\n", "text/plain; charset=utf-8")
        return
    if url.path.startswith("/api/model-icons/") and url.path.endswith(".svg"):
        body = modelicons.svg(url.path[len("/api/model-icons/"):-4])
        if body is None:
            host.reply(404, b"No such icon.\n", "text/plain; charset=utf-8")
            return
        # Public brand assets; still behind Host so a rebound name cannot read them.
        host.reply(200, body, "image/svg+xml", {"Cache-Control": "max-age=604800",
                                                "Content-Security-Policy": "sandbox; default-src 'none'; "
                                                                           "style-src 'unsafe-inline'"})
        return
    static = host.static_files()
    if url.path in static:
        if url.path == "/" and "token" in query:
            ok = hmac.compare_digest(query["token"].encode(), host.hub.token.encode())
            if not ok:
                host.reply(403, b"This link is not valid for the running server.\n", "text/plain; charset=utf-8")
                return
        data, kind = static[url.path]
        try:
            with host.hub.admit() if url.path == "/" else nullcontext():
                if url.path == "/":
                    data = host.theme_page(data)
                host.reply(200, data, kind, {
                    "Content-Security-Policy": "default-src 'self'; img-src 'self' data: blob: "
                                               # * Web link icons in replies (md.js webIcon).
                                               "https://www.google.com https://*.gstatic.com; "
                                               "frame-src 'self' blob: http://localhost:* http://127.0.0.1:*; "
                                               "frame-ancestors 'none'"})
        except ApiError as exc:
            host.reply(exc.status, b"Freehand is updating. Reload later.\n", "text/plain; charset=utf-8")
        return
    if url.path == "/api/events":
        # * The multiplex stream takes only its dedicated single-use ticket: bearer or path tickets never pass.
        origin = host.headers.get("Origin")
        if origin is not None and origin not in host.own_origin():
            host.reply(403, b"Open Freehand with the address `freehand web` printed; this one carries no sign-in.\n",
                       "text/plain; charset=utf-8")
            return
        try:
            host.mux_events(str(query.get("ticket") or ""))
        except mux.StreamForbidden:
            host.reply(403, b"Open Freehand with the address `freehand web` printed; this one carries no sign-in.\n",
                       "text/plain; charset=utf-8")
        except mux.MuxError as exc:
            host.json({"error": exc.message, "code": "error"}, exc.status)
        except ApiError as exc:
            host.json(exc.payload, exc.status)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            host.json(unexpected(exc), 500)
        return
    if not allowed(host, changing=False, query=query, path=url.path):
        host.reply(403, b"Open Freehand with the address `freehand web` printed; this one carries no sign-in.\n",
                   "text/plain; charset=utf-8")
        return
    try:
        host.get(url.path, query)
    except host.workbench_error() as exc:
        host.json({"error": str(exc), "code": exc.code}, exc.status)
    except ApiError as exc:
        host.json(exc.payload, exc.status)
    except (ControlError, session.SettingsError) as exc:
        host.json({"error": str(exc), "code": "refused", "detail": getattr(exc, "detail", "")}, 409)
    except (BrokenPipeError, ConnectionResetError):
        pass
    except Exception as exc:
        host.json(unexpected(exc), 500)


def get(host: Any, path: str, query: dict[str, str]) -> None:
    hub = host.hub
    parts = _api_parts(path)
    if parts == ["api", "ticket"]:
        scope = str(query.get("scope") or "")
        if not (scope == "/api/workbench/bootstrap.js"
                or re.fullmatch(r"/api/sessions/[A-Za-z0-9_.-]+/", scope)):
            raise ApiError(400, "That scope cannot receive a ticket.")
        host.json({"ticket": hub.issue_ticket(scope, str(query.get("held") or "")),
                   "expires_in": host.ticket_ttl()})
    elif parts == ["api", "workbench", "bootstrap.js"]:
        values = json.dumps(ui_state.read(), ensure_ascii=True).replace("<", "\\u003c")
        host.reply(200, ("window.freehandSavedState=" + values + ";").encode(), "text/javascript; charset=utf-8")
    elif len(parts) == 3 and parts[:2] == ["api", "workbench"]:
        host.json(hub.workbench.get(parts[2], query))
    elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "pdf":
        file = host.linked_file(hub.controller(parts[2]), query.get("path", ""))
        info = host.file_preview(file)
        if info["kind"] != "pdf":
            raise ApiError(415, "Not a PDF.")
        with file.open("rb") as stream:
            body = stream.read(30_000_001)
        if len(body) > 30_000_000:
            raise ApiError(413, "PDF is too large.")
        host.reply(200, body, "application/pdf", {"Content-Disposition": "inline",
                    "Content-Security-Policy": "sandbox; frame-ancestors 'self'"})
    elif parts == ["api", "ping"]:              # desktop heartbeat and build replacement safety
        host.json({"build": hub.build, "version": __version__,
                   "busy": hub.busy() or hub.workbench.terminals_running(),
                   "warming": hub.warming(), "pid": os.getpid(),
                   **({"admission": 1, "settling": hub.update_busy()} if hub.update_service else {})})
    elif parts == ["api", "schemas"]:          # read-only JSON Schemas for the REST payloads and SSE envelope
        host.json({"schemas": schemas.SCHEMAS})
    elif len(parts) == 3 and parts[:2] == ["api", "schemas"]:
        schema = schemas.SCHEMAS.get(parts[2])
        if schema is None:
            raise ApiError(404, "Not found.")
        host.json(schema)
    elif parts == ["api", "warming"]:
        host.json(hub.warming_sessions())
    elif parts == ["api", "state"]:
        limit = int(query["projects"]) if str(query.get("projects") or "").isdigit() else host.max_listed()
        every = [p for p in str(query.get("all") or "").split("\n") if p]
        if query.get("all_no_project") == "1":
            every.append(None)
        host.json(hub.overview(hub.location(query), limit, every))
    elif parts == ["api", "models"]:              # before there is a session: what one started here could use
        cid = query.get("connection")
        if cid:                                   # another saved connection's models, grouped in the picker
            cfg = connections.picker_config(cid, hub.location(query) or hub.cwd)
            if "models_scope" in query and query["models_scope"] != model_catalog.models_scope(cfg):
                raise ApiError(409, "The connection changed. Reopen Settings to choose it again.")
        else:
            cfg = session.new_config(hub.location(query) or hub.cwd, interactive=True)
        try:
            host.json(model_catalog.models_reply(cfg))
        except Exception as exc:  # * No key, no network, or a service without a model list.
            code, message = connections.discovery_error(exc)
            raise ApiError(502, message, code="discovery_" + code) from None
    elif parts == ["api", "archived"]:            # a project's archived sessions, which the list leaves out
        project = None if query.get("no_project") == "1" else str(query.get("path") or "")
        host.json({"hits": [hub.row(s) for s in session.all_sessions()
                            if s.get("archived") and s.get("interactive") and session.project_path(s) == project]})
    elif parts == ["api", "commands"]:
        sid = str(query.get("session") or "")
        host.json({"commands": hub.commands(hub.location(query), hub.controller(sid) if sid else None)})
    elif parts == ["api", "settings"]:
        host.json(hub.settings(hub.location(query), signin_service=query.get("signin_service")))
    elif parts == ["api", "prompt-cache", "routes"]:
        host.json(host.cache_action(hub.cache_probe.catalog, query.get("discover")))
    elif parts == ["api", "prompt-cache", "status"]:
        host.json(hub.cache_probe.status())
    elif parts == ["api", "search"]:
        q = str(query.get("q") or "")[:200]
        host.json({"hits": hub.search(q), "projects": hub.found_projects(q, hub.location(query))})
    elif parts == ["api", "files"]:
        cwd = hub.location(query)
        host.json({"files": hub.files(cwd, query.get("q", "")) if cwd else []})
    elif len(parts) == 3 and parts[:2] == ["api", "sessions"]:
        c = hub.controller(parts[2])
        with c.lock:
            job_seq = c.seq
            event_cursor, jobs_cursor = c.channels.heads()
        host.json({**c.conversation(), "job_seq": job_seq, "event_cursor": event_cursor,
                   "jobs_cursor": jobs_cursor,
                   "asset_ticket": hub.issue_ticket(f"/api/sessions/{parts[2]}/"),
                   "asset_ticket_expires_in": host.ticket_ttl()})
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
        host.json(result)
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
        try:
            if preview is None:
                preview = attachments.stored_picture(folder, parts[4])
        except (OSError, ValueError):
            raise ApiError(404, "No such image.") from None
        kind = {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}
        host.reply(200, preview, kind[path.suffix[1:]],
                   {"Cache-Control": "private, max-age=86400"})
    elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "file":
        data, kind = hub.controller(parts[2]).image_file(query.get("path", ""))
        host.reply(200, data, kind, {"Cache-Control": "no-store"})
    elif (len(parts) == 4 and parts[:2] == ["api", "sessions"]
          and parts[3] in ("file-info", "file-preview", "download")):
        path = host.linked_file(hub.controller(parts[2]), query.get("path", ""))
        if parts[3] == "file-info":
            host.json(host.linked_file_info(path))
        elif parts[3] == "file-preview":
            info = host.file_preview(path)
            if info["kind"] == "html":
                info["preview_url"] = hub.html_previews.url(path)
            host.json(info)
        else:
            download_max = host.download_max()
            try:
                with path.open("rb") as f:
                    if path.stat().st_size > download_max:
                        raise ApiError(413, "This file is too large to download here. Use Show in folder instead.")
                    body = f.read(download_max + 1)
                if len(body) > download_max:
                    raise ApiError(413, "This file is too large to download here. Use Show in folder instead.")
            except OSError:
                raise ApiError(404, "This file could not be found or read.") from None
            # Never serve model-written HTML/SVG as our page's origin, even when opened outside the UI.
            host.reply(200, body, "application/octet-stream", {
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
        host.json(c.changes(query.get("commit"), query.get("to"), undo=query.get("undo") == "1"))
    elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "rewind-preview":
        c = hub.controller(parts[2])
        preview = c.rewind_preview(int(query.get("n", -1)))
        try:
            hub.workbench.idle_folder(host.path_of(c.agent.cfg.get("workdir") or c.cwd))
        except (ControlError, host.workbench_error()):
            preview = {"files": [], "off": "Another conversation is working in this folder. "
                       "Only the conversation will be undone."}
        host.json(preview)
    elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "context":
        host.json(hub.controller(parts[2]).context())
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
        host.reply(200, body.encode("utf-8"), "text/markdown; charset=utf-8" if md else "text/html; charset=utf-8",
                   {"Content-Disposition": f'attachment; filename="freehand-{plain}.{ext}"; '
                                           f"filename*=UTF-8''{wide}",
                    "Content-Security-Policy": "sandbox"})
    elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "connections":
        c = hub.controller(parts[2])
        host.json(connections.session_picker(c.cwd))
    elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "models":
        c = hub.controller(parts[2])
        try:
            cfg = c.picker_config()
            host.json(model_catalog.models_reply(cfg))
        except Exception as exc:  # * No key, no network, or a service without a model list.
            code, message = connections.discovery_error(exc)
            raise ApiError(502, message, code="discovery_" + code) from None
    elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "events":
        after, jobs_after = sse.event_cursors(host.headers, query)
        host.events(hub.controller(parts[2]), after=after, jobs_after=jobs_after)
    else:
        raise ApiError(404, "Not found.")


# ---- POST dispatch ----------------------------------------------------------------------------------------------- #
def _reject_post(host: Any, payload: dict[str, Any], status: int) -> None:
    """Send a final JSON response and discard late body bytes without parsing them.

    Args:
        host: HTTP request handler owning the connection.
        payload: JSON error fields.
        status: HTTP rejection status.
    """
    host.close_connection = True
    try:
        host.json(payload, status)
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
        return

    # * Send FIN before draining so the client can read EOF even if it stops uploading.
    conn = host.connection
    with suppress(OSError):
        host.wfile.flush()
    with suppress(OSError):
        conn.shutdown(socket.SHUT_WR)

    # * Late bytes in the kernel queue can reset the connection on Windows. Bytes prefetched by rfile are safe.
    deadline = time.monotonic() + _REJECT_DRAIN_TIMEOUT_S
    remaining = BODY_MAX
    with suppress(OSError):
        previous_timeout = conn.gettimeout()
        try:
            while remaining and (timeout := deadline - time.monotonic()) > 0:
                conn.settimeout(timeout)
                chunk = conn.recv(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
        finally:
            conn.settimeout(previous_timeout)


def handle_post(host: Any) -> None:
    host.hub.active = time.time()
    if not allowed(host, changing=True):
        _reject_post(host, {"error": "This request did not come from Freehand's own page.", "code": "forbidden"}, 403)
        return
    try:
        host.json(host.post(_api_parts(urllib.parse.urlsplit(host.path).path), host.body()))
    except ApiError as exc:
        if exc.status in (400, 413):
            _reject_post(host, exc.payload, exc.status)
        else:
            host.json(exc.payload, exc.status)
    except host.workbench_error() as exc:
        host.json({"error": str(exc), "code": exc.code}, exc.status)
    except (ControlError, session.SettingsError) as exc:
        host.json({"error": str(exc), "code": "refused", "detail": getattr(exc, "detail", "")}, 409)
    except Exception as exc:
        host.json(unexpected(exc), 500)


def post(host: Any, parts: list[str], data: dict[str, Any]) -> dict[str, Any]:
    hub = host.hub
    if parts == ["api", "events", "ticket"]:
        try:
            bindings = mux.parse_ticket_request(data)
        except mux.TicketRequestError as exc:
            raise ApiError(400, str(exc)) from None
        # * Every bound session must resolve before a ticket exists; one bad id rejects the whole request.
        for sid, _event_cursor, _jobs_cursor in bindings:
            c = hub.controller(sid)
            if c.closed:
                raise ApiError(404, "No such session.")
        return {"ticket": hub.issue_mux_ticket(bindings), "expires_in": mux.MUX_TICKET_TTL_S}
    if parts == ["api", "model-icons"]:          # the brand icons of model names, asked for in one batch
        asked = data.get("models") if isinstance(data.get("models"), list) else []
        names = [str(n)[:200] for n in asked[:1000] if n]
        return {"icons": modelicons.icons_for(names)}
    if len(parts) == 3 and parts[:2] == ["api", "workbench"]:
        try:
            return hub.workbench.post(parts[2], data)
        except ValueError as exc:
            error = host.workbench_error()
            if isinstance(exc, error):
                raise
            raise error(str(exc)) from None
    if parts in (["api", "update-resume", "bind"], ["api", "update-resume", "start"]):
        if not hub.update_service:
            raise ApiError(404, "Not found.")
        return {"result": hub.update_turn(data, start=parts[-1] == "start")}
    if parts == ["api", "shutdown"]:             # a background server being replaced by a newer build
        if hub.on_shutdown is None:
            raise ApiError(404, "Not found.")
        updating = "update_pid" in data
        if updating and (not hub.update_service or data != {"update_pid": os.getpid(), "build": hub.build}):
            raise ApiError(409, "The service cannot confirm update admission.")
        with hub.drain_for_update() if updating else nullcontext():
            if hub.busy() or hub.workbench.terminals_running() or hub.warming():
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
        if value is None or key == "session_titles":
            with session.edit_settings() as kept:
                if key == "session_titles" and value != "off":
                    titles.check_destination(kept, data.get("expected"), enabling=True)
                if value is None:
                    kept.pop(key, None)
                else:
                    kept[key] = value
        else:
            session.save_setting(key, value)
        return hub.settings(hub.location(data))
    if len(parts) == 3 and parts[:2] == ["api", "prompt-cache"]:
        service = hub.cache_probe
        operations = {"estimate": service.estimate, "start": service.start, "cancel": service.cancel,
                      "apply": service.apply, "manual": service.manual}
        action = operations.get(parts[2])
        if parts[2] == "keepalive":
            result = {"keepalive": host.cache_action(session.save_keepalive_options, data)}
        elif action:
            result = host.cache_action(action, data)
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
    if parts == ["api", "settings", "title_model"]:
        return {"title_model": titles.save_settings(data)}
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
        hub.save_key(str(data.get("service")), str(data.get("key") or ""),
                     make_default=bool(data.get("default")))
        return hub.settings(hub.location(data))
    if parts == ["api", "provider"]:
        hub.use_service(str(data.get("service") or ""))
        return hub.settings(hub.location(data))
    if parts == ["api", "logout"]:
        hub.sign_out(str(data.get("service")))
        return hub.settings(hub.location(data))
    if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "cancel-bash-job":
        job_id = data.get("job_id")
        if set(data) != {"job_id"} or not isinstance(job_id, str) or not bash_jobs.JOB_ID.fullmatch(job_id):
            raise ApiError(400, "Choose one background command job.")
        c = hub.command_session(parts[2])
        if c.agent.read_only:
            raise ApiError(409, session.legacy.CONTINUE)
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
        if action == "continue":
            if set(data) != {"connection_id"} or not isinstance(data["connection_id"], str):
                raise ApiError(400, "Choose a saved connection.")
            try:
                return {"id": session.continue_legacy(c.dir, data["connection_id"], web=True).name}
            except (OSError, RuntimeError, ValueError) as exc:
                raise ApiError(409, str(exc)) from None
        if c.agent.read_only and action not in ("file-action", "delete", "flag", "suggestion"):
            raise ApiError(409, session.legacy.CONTINUE)
        if action == "file-action":
            path = host.linked_file(c, data.get("path", ""))
            action = str(data.get("action", ""))
            url = hub.html_previews.url(path) if action == "browser" and path.suffix.lower() in HTML_FILES else ""
            host.linked_file_action(path, action, browser_url=url, editor=str(data.get("editor", "code")))
            return {"ok": True}
        if action == "message":
            images = []
            uploads = data.get("images") or []
            if not isinstance(uploads, list):
                raise ApiError(400, "Expected a list of images.")
            for img in uploads[:IMAGES_MAX]:
                try:
                    encoded = str(img.get("data") or "")
                    if len(encoded) > 4 * ((IMAGE_MAX + 2) // 3):
                        raise ApiError(413, "An image is larger than 4 MB.")
                    raw = base64.b64decode(encoded, validate=True)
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
            preamble = {}
            expanded = hub.expand(c, text, prompt, preamble=preamble)
            return {"result": c.send(expanded, images[:IMAGES_MAX], mode=mode, display=text, source=prompt,
                                     preamble=preamble)}
        if action == "shell":
            return c.shell(str(data.get("command") or ""), share=data.get("share") is not False)
        if action == "revert-files":
            paths = data.get("paths")
            if not (isinstance(paths, list) and paths and all(isinstance(p, str) for p in paths)):
                raise ApiError(400, "Choose the files to put back.")
            hub.workbench.idle_folder(host.path_of(c.agent.cfg.get("workdir") or c.cwd), jobs_only=True)
            return {**c.revert_files(paths), "state": c.state()}
        if action == "put-back":
            hub.workbench.idle_folder(host.path_of(c.agent.cfg.get("workdir") or c.cwd))
            return {**c.put_back(), "state": c.state()}
        if action == "undo":
            hub.workbench.idle_folder(host.path_of(c.agent.cfg.get("workdir") or c.cwd))
            return {**c.undo(), "state": c.state()}
        if action == "rewind":
            c.idle()
            if data.get("what") in ("code", "both"):
                try:
                    hub.workbench.idle_folder(host.path_of(c.agent.cfg.get("workdir") or c.cwd))
                except (ControlError, host.workbench_error()):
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
                raise ApiError(409, "Keep-Alive is unavailable for this turn.",
                               code=f"keepalive_{exc}") from None
        if action == "config":
            if data.keys() - {"key", "value", "models_scope"} or (
                    "models_scope" in data and not isinstance(data["models_scope"], str)):
                raise ApiError(400, "Invalid session setting.")
            with c.lock:
                c.configure(str(data.get("key")), data.get("value"), scope=data.get("models_scope"))
                return {"state": c.state(), "seq": c.seq}
        if action == "title":
            session.set_title(c.dir, " ".join(str(data.get("title") or "").split())[:200])
            with c.lock:
                state = c.state()
                c.emit({"type": "title", "title": state.get("title") or ""})
            return {"state": state}
    raise ApiError(404, "Not found.")
