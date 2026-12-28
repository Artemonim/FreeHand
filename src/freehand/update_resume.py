"""One-shot Desktop continuation shared with the isolated, pre-update worker (stdlib only)."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from freehand import __version__
from freehand import update_admission as admission
from freehand.runtime import filelock

VERSION = 1
REQUEST_ID = re.compile(r"[0-9a-f]{32}")
SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
CURSOR = re.compile(r"[0-9a-f]{32}:[0-9a-f]{32}")
SHA = re.compile(r"[0-9a-f]{40}")
APP_VERSION = re.compile(r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}")
# * A failure notice enters a conversation. Even a local service error must not supply arbitrary message text.
REASONS = {
    "ambiguous-processes", "base-changed", "bundled-cli", "busy", "candidate-changed", "candidate-worktree-required",
    "command-failed", "desktop-changed", "desktop-exiting", "desktop-timeout", "desktop-unavailable", "desktop-unsaved",
    "dirty-checkout", "git-operation-in-progress", "identity-failed", "installation-changed", "invalid-base",
    "invalid-service-address", "invalid-target", "manual-rollout-required", "missing-tool", "primary-dev-required",
    "process-changed", "processes-failed", "release-changed", "restart-timeout", "service-changed", "service-refused",
    "session", "settling", "starting-or-stopping", "unbound-service", "unknown-activity", "unknown-build",
    "unknown-lease", "unknown-overview", "unknown-process", "unknown-service", "unsupported-target", "warming",
    "wrong-branch", "wrong-checkout", "wrong-repository",
}
Record = dict[str, Any]


class Unavailable(ValueError):
    """A fixed reason code, never a session path or request body."""


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def identity(path: Path) -> list[Any]:
    info = path.stat()
    return [os.path.normcase(str(path.resolve())), info.st_dev, info.st_ino]


def atomic(path: Path, value: Record) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        json.dump(value, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stream.name, path)


def queue():
    directory = admission.directory()
    directory.mkdir(exist_ok=True)
    return filelock.hold(directory / "queue.lock")


def worker_alive(directory: Path) -> bool:
    try:
        with filelock.hold(directory / "worker.lock", blocking=False, existing_only=True):
            return False
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True


def binding(record: Record, home: Path) -> str:
    """Bind the session directory and home to the exact release, installation and originating Desktop."""
    ticket = record["resume"]
    sid = ticket["session"]
    if (type(ticket["version"]) is not int or ticket["version"] != VERSION or not SESSION.fullmatch(sid)
            or not CURSOR.fullmatch(ticket["cursor"])):
        raise Unavailable("invalid-origin")
    directory = home / "sessions" / sid
    info = json.loads((directory / "session.json").read_text("utf-8"))
    if info["id"] != sid or info["interactive"] is not True or info.get("archived"):
        raise Unavailable("invalid-origin")
    pins = [record[k] for k in ("id", "root", "binding", "base", "target", "tree", "checkout")]
    return digest([pins, ticket, identity(home), identity(directory), info["cwd"], info.get("project")])


def proof(record: Record, challenge: str) -> str:
    # * Only the foreground requester or the running worker knows its fresh challenge, not a status reader.
    result = [record.get(k) for k in ("status", "phase", "reason", "head", "was_running", "resume_destination")]
    return digest([challenge, record["resume_binding"], record.get("resume_revision"),
                   result if "resume_destination" in record else None])


def check_result(record: Record, destination: Record) -> None:
    """Both ends accept only the process transition appropriate to the durable outcome."""
    origin = record["resume"]["origin"]
    phase = record["phase"]
    if record["status"] == "succeeded":
        if phase != "done":
            raise Unavailable("invalid-outcome")
    elif record["status"] != "failed" or phase not in ("idle", "stop", "pre-ff", "ff", "restart"):
        raise Unavailable("invalid-outcome")
    installed = phase in ("restart", "done")
    expected = record["target"] if installed else record["base"]
    was_running = None if phase == "idle" else True
    if (not SHA.fullmatch(record["target"]) or not SHA.fullmatch(record["base"]) or record["head"] != expected
            or record["was_running"] is not was_running):
        raise Unavailable("wrong-release")
    if phase in ("idle", "stop"):
        if origin != destination:
            raise Unavailable("desktop-changed")
    elif any(origin[key] == destination[key] for key in ("app", "daemon")):
        raise Unavailable("desktop-changed")
    if not installed and any(origin[k] != destination[k] for k in ("build", "version")):
        raise Unavailable("installation-changed")


def message(record: Record) -> str:
    """The daemon supplies the text, not the command, receipt writer or HTTP caller."""
    if record["status"] == "succeeded":
        return "Freehand updated successfully and Desktop restarted. Please continue the original task."
    reason = record["reason"]
    if not isinstance(reason, str) or reason not in REASONS:
        reason = "unknown"
    return (f"Automatic Freehand notification: update failed (request {record['id']}, target {record['target']}, "
            f"phase {record['phase']}, reason {reason}). Running Freehand {__version__}, verified dev HEAD "
            f"{record['head']}. Report this failure to the user. This is not authorization to continue the "
            "installation. Do not retry the update without new explicit approval.")


def _current(request_id: str) -> Record:
    """Read under queue.lock. The ID is the only path component supplied by a caller."""
    folder = admission.directory()
    if (not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id)
            or json.loads((folder / "latest.json").read_text("utf-8"))["id"] != request_id):
        raise Unavailable("stale-request")
    record = json.loads((folder / request_id / "state.json").read_text("utf-8"))
    if record["id"] != request_id:
        raise Unavailable("stale-request")
    return record


def _peek(path: Path) -> Record:
    """Read an atomic Windows receipt without denying the worker a concurrent replacement."""
    import _winapi
    import msvcrt

    # * Share read, write and delete. Only the locked recheck below can authorize a write.
    handle = _winapi.CreateFile(
        str(path), _winapi.GENERIC_READ, 7, _winapi.NULL, _winapi.OPEN_EXISTING, 0, _winapi.NULL
    )
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        _winapi.CloseHandle(handle)
        raise
    with os.fdopen(fd, encoding="utf-8") as stream:
        return json.load(stream)


def revoke_file_resume(directory: Path) -> bool:
    """Return False only when a matching receipt needs a session-local veto instead."""
    if os.name != "nt":
        return True
    try:
        folder = admission.directory()
        request_id = _peek(folder / "latest.json")["id"]
        if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
            return True
        path = folder / request_id / "state.json"
        record = _peek(path)
        if (record["id"] != request_id or record.get("resume_status") not in ("pending", "ready", "reopening")
                or record["resume"]["session"] != directory.name or directory.parent.name != "sessions"
                or record["resume_binding"] != binding(record, directory.parent.parent)):
            return True
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        # * Missing or unreadable receipts grant no authority to change a session or block manual recovery.
        return True
    try:
        with filelock.hold(folder / "queue.lock", blocking=False, existing_only=True):
            if _current(request_id) != record:
                return False
            atomic(path, {**record, "resume_status": "skipped", "resume_reason": "files-restored"})
            # * After admission reopens, the worker can still checkpoint its in-memory installation result.
            return record["status"] != "applying"
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return False


def authorize(data: Record, home: Path, build: str, *, start: bool) -> Record:
    """Never open a controller based on a session ID, command or message supplied over HTTP."""
    if (set(data) != {"id", "challenge"} or not isinstance(data["challenge"], str)
            or not REQUEST_ID.fullmatch(data["challenge"]) or not build):
        raise Unavailable("invalid-request")
    with queue():
        record = _current(data["id"])
        if (record["resume_binding"] != binding(record, home)
                or not hmac.compare_digest(record["resume_proof"], proof(record, data["challenge"]))):
            raise Unavailable("wrong-binding")
        origin = record["resume"]["origin"]
        if start:
            destination = record["resume_destination"]
            check_result(record, destination)
            if (record["resume_status"] != "ready" or not record.get("resume_revision")
                    or not worker_alive(admission.directory() / record["id"])):
                raise Unavailable("not-ready")
        else:
            destination = origin
            if (record["status"] != "queued" or record["phase"] != "handoff" or record["resume_status"] != "pending"
                    or "resume_destination" in record):
                raise Unavailable("not-requesting")
        if (destination["daemon"][0] != os.getpid() or destination["build"] != digest(build)
                or destination["version"] != __version__ or not APP_VERSION.fullmatch(__version__)):
            raise Unavailable("wrong-service")
        return record


def confirm(request: Record, revision: Record) -> None:
    """Only the original, successfully concluded turn can publish its final revision."""
    with queue():
        record = _current(request["id"])
        # * A worker can encounter an idle-check error while the requester is still finishing its reply.
        if (record["status"] not in ("waiting", "failed") or record["phase"] != "idle"
                or record["resume_status"] != "pending" or record["resume_binding"] != request["resume_binding"]
                or "resume_revision" in record or not worker_alive(admission.directory() / request["id"])):
            return
        record["resume_revision"] = revision
        atomic(admission.directory() / record["id"] / "state.json", record)


def claim(request: Record, home: Path) -> None:
    """Consume before starting, under the controller, foreground session and draft locks."""
    with queue():
        directory = admission.directory() / request["id"]
        if (_current(request["id"]) != request or request["resume_status"] != "ready"
                or request["resume_binding"] != binding(request, home) or not worker_alive(directory)):
            raise Unavailable("stale-request")
        atomic(directory / "state.json", {**request, "resume_status": "claimed", "resume_reason": "unconfirmed"})
