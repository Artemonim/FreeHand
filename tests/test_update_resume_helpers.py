"""Shared isolated Hub, socket-synchronized turns and protocol receipts for update-resume tests."""
from __future__ import annotations

from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import shlex
import socket
import sys
import threading
import time
from typing import Any
import uuid

from fakes import SERVER_POLL_INTERVAL, FakeResponses, call, say
from freehand import __version__, server, session, update_admission, update_resume
from freehand.runtime import auth, filelock
from waiting import wait_until


CHILD_SCRIPT = r"""
import http.client
import json
import os
from pathlib import Path
import socket
import sys

job = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
if "write_file" in job:
    target, content = job["write_file"]
    Path(target).write_text(content, encoding="utf-8")

sock = socket.create_connection(("127.0.0.1", int(sys.argv[2])), timeout=20)
try:
    stream = sock.makefile("rwb")
    lines = os.environ.get("FREEHAND_UPDATE_TURN", "") + "\n" + os.environ.get("FREEHAND_SESSION", "") + "\n"
    stream.write(lines.encode("utf-8"))
    stream.flush()
    if job.get("self_bind"):
        if stream.readline() != b"go\n":
            raise SystemExit(3)
        body = json.dumps({"id": job["id"], "challenge": job["challenge"]}).encode("utf-8")
        conn = http.client.HTTPConnection("127.0.0.1", int(job["port"]), timeout=15)
        try:
            conn.request("POST", "/api/update-resume/bind", body=body, headers={
                "Authorization": "Bearer " + job["token"],
                "Content-Type": "application/json",
            })
            resp = conn.getresponse()
            reply = str(resp.status).encode("ascii") + b" " + resp.read() + b"\n"
        finally:
            conn.close()
        stream.write(reply)
        stream.flush()
    stream.readline()
finally:
    sock.close()
"""


def http_request(base: str, token: str, method: str, path: str, body: dict | None = None,
                 *, timeout: float = 15) -> tuple[int, dict]:
    host = base.removeprefix("http://")
    port = int(host.rsplit(":", 1)[1])
    headers = {"Authorization": f"Bearer {token}"}
    raw = None
    if body is not None:
        raw = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, path, body=raw, headers=headers)
        resp = conn.getresponse()
        payload = resp.read()
        try:
            data = json.loads(payload) if payload else {}
        except ValueError:
            data = {"_raw_length": len(payload)}
        return resp.status, data if isinstance(data, dict) else {"_items": data}
    finally:
        conn.close()


def patch_draft(base: str, token: str, sid: str, value: Any, *, client: str = "desktop-a", seq: int = 1,
                key: str = "freehand.drafts") -> tuple[int, dict]:
    return http_request(base, token, "POST", "/api/ui-state", {
        "changes": {key: {sid: value}}, "client": client, "seq": seq,
    })


class HubRig:
    """One real loopback Hub with fake model API and isolated home/profile under tmp_path."""

    def __init__(self, tmp_path: Path, monkeypatch, script: list, *, name: str = "hub",
                 build: str = "synthetic-build-resume", initial_reply: list | None = None):
        self.root = tmp_path / name
        self.root.mkdir(parents=True, exist_ok=True)
        self.profile = self.root / "profile"
        self.local = self.root / "local"
        self.roaming = self.root / "roaming"
        self.home = self.root / "fh-home"
        self.temp_dir = self.root / "temp"
        for path in (self.profile, self.local, self.roaming, self.home, self.temp_dir):
            path.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("USERPROFILE", str(self.profile))
        monkeypatch.setenv("HOME", str(self.profile))
        monkeypatch.setenv("LOCALAPPDATA", str(self.local))
        monkeypatch.setenv("APPDATA", str(self.roaming))
        monkeypatch.setenv("TEMP", str(self.temp_dir))
        monkeypatch.setenv("TMP", str(self.temp_dir))
        monkeypatch.setenv("FREEHAND_HOME", str(self.home))
        monkeypatch.setattr(Path, "home", classmethod(lambda cls, _p=self.profile: _p))
        assert update_admission.directory().is_relative_to(self.root)

        self.workdir = self.root / "workspace"
        self.workdir.mkdir(exist_ok=True)
        session.set_trust(self.workdir, True)
        # * Keep title generation from consuming scripted model responses or holding update_busy().
        session.save_setting("session_titles", "off")
        session.save_setting("auth", "none")
        session.save_setting("model", "fake")
        session.save_setting("bash_jobs", {"enabled": False, "auto_background": False})
        self.model = FakeResponses([[say("placeholder tool step")], initial_reply or [say("initial step done")],
                                    *script])
        session.save_setting("api_base", self.model.url)

        self.child_script = self.root / "turn_child.py"
        self.child_script.write_text(CHILD_SCRIPT, encoding="utf-8")
        self.httpd, self.hub = server.make_server(self.workdir, 0)
        self.hub.update_service = True
        self.hub.build = build
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True,
        )
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.port = self.httpd.server_address[1]
        self.token = self.hub.token
        self._sockets: list[SocketTurn] = []
        self._closed = False

    @property
    def web_state(self) -> dict:
        return {
            "url": f"{self.base}/?token={self.token}", "token": self.token, "pid": os.getpid(),
            "build": self.hub.build, "version": __version__, "started": time.time(),
        }

    def post(self, path: str, body: dict | None = None) -> tuple[int, dict]:
        return http_request(self.base, self.token, "POST", path, body if body is not None else {})

    def get(self, path: str) -> tuple[int, dict]:
        return http_request(self.base, self.token, "GET", path)

    def resume_post(self, action: str, record_id: str, challenge: str) -> tuple[int, dict]:
        return self.post(f"/api/update-resume/{action}", {"id": record_id, "challenge": challenge})

    def make_session(self, cwd: Path | None = None) -> str:
        workdir = cwd or self.workdir
        workdir.mkdir(parents=True, exist_ok=True)
        session.set_trust(workdir, True)
        status, body = self.post("/api/sessions", {"cwd": str(workdir)})
        assert status == 200, body
        sid = body["id"]
        assert self.get(f"/api/sessions/{sid}")[0] == 200
        return sid

    def controller(self, sid: str):
        return self.hub.controllers.get(sid) or self.hub.command_session(sid)

    def start_socket_turn(self, sid: str, *, prompt: str = "initial task", write_file: tuple[Path, str] | None = None,
                          self_bind: dict | None = None, reply: list | None = None) -> "SocketTurn":
        """Run a real bash tool in sid that blocks on a socket until SocketTurn.release()."""
        job: dict[str, Any] = {}
        if write_file is not None:
            job["write_file"] = [str(write_file[0]), write_file[1]]
        if self_bind is not None:
            job.update(self_bind)
            job["self_bind"] = True
            job["port"] = self.port
            job["token"] = self.token

        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(20)
            port = listener.getsockname()[1]
            job_path = self.root / f"turn-job-{uuid.uuid4().hex}.json"
            job_path.write_text(json.dumps(job), encoding="utf-8")
            command = " ".join([
                shlex.quote(Path(sys.executable).as_posix()), "-I -X utf8",
                shlex.quote(self.child_script.as_posix()), shlex.quote(job_path.as_posix()), str(port),
            ])
            idx = len(self.model.requests)
            while len(self.model.script) < idx + 2:
                self.model.script.append([say("default tool reply")])
            self.model.script[idx] = [
                call("bash", 1, command=command, timeout_s=30, description="Run isolated turn helper"),
            ]
            self.model.script[idx + 1] = reply or [say("initial step done")]

            turn = SocketTurn(self, sid)
            self._sockets.append(turn)
            try:
                status, body = self.post(f"/api/sessions/{sid}/message", {"text": prompt})
                assert status == 200 and body.get("result") == "started", (status, body)
                conn, _ = listener.accept()
                turn.conn = conn
                conn.settimeout(20)
                turn.stream = conn.makefile("rb")
                turn.reported_cursor = turn.stream.readline().decode("utf-8").strip()
                turn.session_dir = turn.stream.readline().decode("utf-8").strip()
                # * The real active agent turn owns the cursor. On POSIX only the OS env boundary is absent.
                live_cursor = self.controller(sid).agent.update_cursor() or ""
                assert update_resume.CURSOR.fullmatch(live_cursor), live_cursor
                if sys.platform == "win32":
                    assert turn.reported_cursor == live_cursor, (turn.reported_cursor, live_cursor)
                turn.cursor = live_cursor
                assert Path(turn.session_dir).name == sid, turn.session_dir
            except BaseException:
                turn.release()
                raise
            return turn
        finally:
            listener.close()

    def reopen_hub(self, build: str | None = None) -> None:
        for turn in self._sockets:
            turn.release()
        kept_build = self.hub.build
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=10)
        self.httpd, self.hub = server.make_server(self.workdir, 0)
        self.hub.update_service = True
        self.hub.build = build or kept_build
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True,
        )
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.port = self.httpd.server_address[1]
        self.token = self.hub.token

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            for turn in self._sockets:
                turn.release()
            self.httpd.shutdown()
        finally:
            try:
                self.httpd.server_close()
            finally:
                self.thread.join(timeout=10)
                self.model.close()


class SocketTurn:
    def __init__(self, rig: HubRig, sid: str):
        self.rig, self.sid = rig, sid
        self.conn = None
        self.stream = None
        self.cursor = ""
        self.reported_cursor = ""
        self.session_dir = ""
        self._released = False

    def release(self) -> None:
        if self._released or self.conn is None:
            self._released = True
            return
        self._released = True
        try:
            self.conn.sendall(b"x")
        except OSError:
            pass
        try:
            self.conn.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        try:
            if self.stream is not None:
                self.stream.close()
        except OSError:
            pass
        try:
            self.conn.close()
        except OSError:
            pass

    def read_reply(self) -> tuple[int, dict]:
        line = self.stream.readline().decode("utf-8")
        status, raw = line.split(" ", 1)
        return int(status), json.loads(raw)


def wait_idle(rig: HubRig, sid: str) -> None:
    controller = rig.hub.controllers[sid]
    worker = controller.worker
    if worker and worker is not threading.current_thread():
        worker.join(timeout=20)
    assert worker is None or not worker.is_alive(), f"turn worker for {sid} still alive"
    wait_until(lambda: not controller.update_busy(), timeout=20, what="controller idle")


def event_counts(controller, since_seq: int = 0) -> tuple[int, int]:
    events = controller.replay_after(since_seq) or []
    users = sum(1 for e in events if e.get("type") == "user")
    ends = sum(1 for e in events if e.get("type") == "turn_end")
    return users, ends


def history_users(hub: HubRig, sid: str) -> list[dict]:
    status, body = hub.get(f"/api/sessions/{sid}")
    assert status == 200, (status, body)
    return [e for e in body["history"] if e.get("type") == "user"]


def origin_identity(*, app_pid: int = 610001, app_started: int = 1001, daemon_pid: int | None = None,
                    daemon_started: int = 2001, build: str) -> dict:
    return {
        "app": [app_pid, app_started],
        "daemon": [daemon_pid or os.getpid(), daemon_started],
        "build": update_resume.digest(build),
        "version": __version__,
    }


@contextmanager
def worker_lock(request_id: str, *, held: bool = True):
    """Hold worker.lock with non-blocking acquisition so a double hold fails instead of deadlocking."""
    folder = update_admission.directory() / request_id
    folder.mkdir(parents=True, exist_ok=True)
    if not held:
        yield
        return
    with filelock.hold(folder / "worker.lock", blocking=False):
        yield


def stage_record(record: dict, challenge: str, *, write_latest: bool = True) -> dict:
    record["resume_binding"] = update_resume.binding(record, auth.home_path())
    record["resume_proof"] = update_resume.proof(record, challenge)
    folder = update_admission.directory() / record["id"]
    folder.mkdir(parents=True, exist_ok=True)
    with update_resume.queue():
        update_resume.atomic(folder / "state.json", record)
        if write_latest:
            update_resume.atomic(update_admission.directory() / "latest.json", {"id": record["id"]})
    return record


def accept_handshake(record: dict, challenge: str, *, now: float | None = None) -> dict:
    current = json.loads(json.dumps(record))
    current.update(status="waiting", phase="idle", expires=(now if now is not None else time.time()) + 1800)
    return stage_record(current, challenge)


def write_raw_record(record: dict) -> dict:
    folder = update_admission.directory() / record["id"]
    folder.mkdir(parents=True, exist_ok=True)
    with update_resume.queue():
        update_resume.atomic(folder / "state.json", record)
        update_resume.atomic(update_admission.directory() / "latest.json", {"id": record["id"]})
    return record


def read_record(record_id: str) -> dict:
    return json.loads((update_admission.directory() / record_id / "state.json").read_text("utf-8"))


def promote_ready(record: dict, *, destination: dict, status: str = "succeeded", phase: str = "done",
                  head: str | None = None, reason: str = "", was_running: bool | None = None) -> tuple[dict, str]:
    rid = record["id"]
    current = read_record(rid)
    current.update(
        status=status, phase=phase, resume_status="ready", resume_destination=destination, resume_reason="",
    )
    if reason or "reason" not in current:
        current["reason"] = reason
    installed = phase in ("restart", "done")
    if head is not None:
        current["head"] = head
    else:
        current["head"] = current["target"] if installed else current["base"]
    current["was_running"] = (None if phase == "idle" else True) if was_running is None else was_running
    challenge = uuid.uuid4().hex
    current["resume_proof"] = update_resume.proof(current, challenge)
    with update_resume.queue():
        update_resume.atomic(update_admission.directory() / rid / "state.json", current)
    return current, challenge


def base_record(rig: HubRig, sid: str, cursor: str, *, origin: dict | None = None, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    return {
        "id": uuid.uuid4().hex,
        "root": update_resume.digest("root-" + sid),
        "binding": update_resume.digest("binding-" + sid),
        "base": "1" * 40, "target": "2" * 40, "tree": "3" * 40,
        "checkout": update_resume.digest("checkout-" + sid),
        "status": "queued", "phase": "handoff", "reason": "", "head": "1" * 40, "was_running": None,
        "created": now, "expires": now + 1800,
        "resume": {
            "version": 1, "session": sid, "cursor": cursor,
            "origin": origin or origin_identity(build=rig.hub.build),
        },
        "resume_status": "pending", "resume_reason": "",
    }
