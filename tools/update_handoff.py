"""An explicitly approved, one-shot Windows update. Operator entry point: run.ps1."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any, BinaryIO, Iterator
import uuid

SOURCE = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    # * Isolated Python has no site packages or script directory. Worker imports are from the request snapshot.
    sys.path.insert(0, str(SOURCE / "src"))

from freehand import update_admission as admission
from freehand import update_resume
from freehand.runtime import filelock
from freehand.update_resume import REQUEST_ID, SHA, atomic, digest, identity, queue

CANDIDATE = "refs/heads/integration/next"
HANDSHAKE_SECONDS = 60
POLL_SECONDS = 3
DESKTOP_PREPARE_SECONDS = 20
DESKTOP_CONFIRM_SECONDS = 5
DESKTOP_HOLD_SECONDS = 90
STOP_SECONDS = 30
START_SECONDS = 45
CONFIRM_TURN_SECONDS = 10
SNAPSHOT = ("tools/update_handoff.py", "tools/update_handoff.ps1", "build.ps1", "src/freehand/__init__.py",
            "src/freehand/update_admission.py", "src/freehand/update_resume.py", "src/freehand/runtime/__init__.py",
            "src/freehand/runtime/filelock.py", "src/freehand/runtime/winprocess.py")
CANCELLABLE = {"queued", "ready", "waiting"}
LIVE = CANCELLABLE | {"applying"}
PUBLIC = ("id", "status", "phase", "reason", "base", "target", "tree", "head", "was_running", "expires")
Record = dict[str, Any]


class Refused(Exception):
    """Only fixed reason codes from this module may cross the receipt boundary."""


class Busy(Exception):
    """A known, non-destructive reason to keep waiting."""


def require(condition: Any, reason: str) -> None:
    if not condition:
        raise Refused(reason)


def file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def execute(argv: list[str], root: Path, *, gate: BinaryIO | None = None) -> str:
    """Keep process output private. Give mutators the gate itself as their empty stdin."""
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_MERGE_AUTOEDIT="no", GCM_INTERACTIVE="never")
    if gate is not None and os.name == "nt":
        from freehand.runtime import winprocess
        # * The child inherits the no-share file object and joins a kill-on-close job at creation, before it runs.
        with open(os.devnull, "wb") as sink:
            proc = winprocess.start_stdio(argv, cwd=str(root), env=env, stdin=gate, stdout=sink, stderr=sink)
            try:
                require(proc.wait() == 0, "command-failed")
            finally:
                proc.close()
        return ""
    result = subprocess.run(argv, cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    require(result.returncode == 0, "command-failed")
    return result.stdout.decode("utf-8").rstrip("\r\n")


def executable(name: str) -> str:
    # * Ignore the working directory when resolving tools in a user-selected repository.
    search = os.pathsep.join(p for p in os.get_exec_path() if Path(p).is_absolute())
    path = shutil.which(name, path=search)
    require(path and Path(path).is_absolute(), "missing-tool")
    return str(Path(path).resolve(strict=True))


def git(root: Path, *args: str, gate: BinaryIO | None = None) -> str:
    return execute([executable("git"), "--no-optional-locks", "--no-replace-objects", *args], root, gate=gate)


def check_checkout(root: Path, branch: str, common: Path) -> str:
    require(Path(git(root, "rev-parse", "--show-toplevel")).resolve() == root, "wrong-checkout")
    require(Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve() == common,
            "wrong-repository")
    require(git(root, "symbolic-ref", "HEAD") == branch, "wrong-branch")
    gitdir = Path(git(root, "rev-parse", "--absolute-git-dir"))
    for marker in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer",
                   "BISECT_START", "index.lock"):
        require(not (gitdir / marker).exists(), "git-operation-in-progress")
    require(not git(root, "status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none"),
            "dirty-checkout")
    return git(root, "rev-parse", "--verify", "HEAD")


def release(root: Path, target: str) -> Record:
    """Pin both worktrees. A moving branch is only a veto, never the operand of merge."""
    require(SHA.fullmatch(target), "full-sha-required")
    common = root / ".git"
    require(common.is_dir(), "primary-dev-required")
    base = check_checkout(root, "refs/heads/dev", common)
    require(SHA.fullmatch(base) and base != target, "invalid-base")
    require(git(root, "rev-parse", "--verify", target + "^{commit}") == target, "invalid-target")
    git(root, "merge-base", "--is-ancestor", base, target)
    tree = git(root, "rev-parse", "--verify", target + "^{tree}")
    worktrees = git(root, "worktree", "list", "--porcelain", "-z").split("\0\0")
    candidates = [Path(fields[0][9:]).resolve(strict=True) for worktree in worktrees
                  if (fields := worktree.split("\0")) and "branch " + CANDIDATE in fields]
    require(len(candidates) == 1, "candidate-worktree-required")
    candidate, = candidates
    require(check_checkout(candidate, CANDIDATE, common) == target, "candidate-changed")
    require(all((candidate / name).is_file() for name in SNAPSHOT), "unsupported-target")
    require(git(root, "rev-parse", "--verify", CANDIDATE) == target, "candidate-changed")
    require(git(root, "rev-parse", "--verify", "HEAD") == base, "base-changed")
    return {"base": base, "target": target, "tree": tree,
            "checkout": digest([identity(root), identity(common), identity(candidate)])}


def verify_head(root: Path, record: Record) -> None:
    require(check_checkout(root, "refs/heads/dev", root / ".git") == record["target"], "unexpected-head")
    require(git(root, "rev-parse", "--verify", "HEAD^{tree}") == record["tree"], "unexpected-tree")


def actual_head(root: Path) -> str:
    try:
        head = git(root, "rev-parse", "--verify", "HEAD")
        return head if SHA.fullmatch(head) else "unknown"
    except (OSError, ValueError, Refused):
        return "unknown"


def bundle(directory: Path) -> str:
    """A marker from a full local build is valid only for those exact installed binaries and shell."""
    try:
        marker = json.loads((directory / "update-admission.json").read_text("utf-8"))
        require(isinstance(marker, dict) and marker.get("protocol") == 1, "manual-rollout-required")
        files = {key.replace("\\", "/"): value.lower() for key, value in marker.items() if key != "protocol"}
        require(files.keys() == {"Freehand.exe", "resources/freehand/freehand.exe", "resources/app.asar"},
                "manual-rollout-required")
        for relative, expected in files.items():
            require(file_hash(directory / relative) == expected, "installation-changed")
        return digest(files)
    except (OSError, ValueError, AttributeError) as exc:
        raise Refused("manual-rollout-required") from exc


@dataclass(frozen=True)
class Process:
    role: str
    pid: int
    started: int


@dataclass
class Desktop:
    """The worker and one Desktop take turns appending to a delete-on-close pulse."""

    stream: BinaryIO
    expected: bytes
    deadline: float
    ready: bool = False

    def read(self) -> bytes:
        require(time.monotonic() < self.deadline, "desktop-timeout")
        self.stream.seek(0)
        return self.stream.read(128)

    def check(self) -> None:
        ready, self.ready = self.ready, False
        require(self.read() == self.expected, "desktop-changed")
        self.ready = ready

    def send(self, command: bytes) -> None:
        self.ready = False
        self.check()
        require(self.stream.write(command) == len(command), "desktop-unavailable")
        self.expected += command

    def wait_ready(self, host: Windows, request_id: str, seconds: int) -> None:
        deadline = time.monotonic() + seconds
        while True:
            with queue():
                if read(host.root, request_id, owner=True)["status"] != "waiting":
                    raise Busy("withdrawn")
            require(time.monotonic() < deadline, "desktop-timeout")
            message = self.read()
            if message == self.expected + b" ready":
                self.expected = message
                self.ready = True
                return
            if message == self.expected + b" busy":
                raise Busy("desktop-busy")
            require(message != self.expected + b" unsaved", "desktop-unsaved")
            require(message == self.expected, "desktop-unavailable")
            time.sleep(0.1)


class Windows:
    """Task Scheduler, per-user install and process boundaries. Never deserialize a command from a receipt."""

    def __init__(self, root: Path):
        self.root = root
        self.pythonw = Path(sys.executable).resolve().with_name("pythonw.exe")
        self.bridge = SOURCE / "tools/update_handoff.ps1"

    def shell(self, operation: str, *args: str, gate: BinaryIO | None = None) -> str:
        argv = [executable("pwsh"), "-NoProfile", "-NonInteractive", "-File", str(self.bridge),
                "-Operation", operation, *args]
        try:
            return execute(argv, self.root, gate=gate)
        except Refused as exc:
            raise Refused(f"{operation}-failed") from exc

    def binding(self) -> str:
        info = json.loads(self.shell("identity"))
        home = home_path()
        require(home.is_absolute() and home.resolve() == Path(info["home"]).resolve(), "wrong-home")
        prefix, install = Path(info["prefix"]).resolve(), Path(info["install"]).resolve()
        require(self.pythonw.is_file() and sys.version_info >= (3, 12), "standalone-python-required")
        for path in (self.pythonw, Path(sys.base_prefix), admission.directory(), home, Path(info["uv"]),
                     Path(executable("pwsh")), Path(executable("git"))):
            require(not any(path.resolve().is_relative_to(d) for d in (self.root, prefix, install)),
                    "unstable-worker")
        require(not any(self.root.is_relative_to(d) for d in (prefix, install)), "wrong-checkout")
        info.update(home=os.path.normcase(str(home.resolve())), python=identity(self.pythonw),
                    profile=identity(Path.home()), desktop=identity(install),
                    tool=identity(prefix), receipt=file_hash(prefix / "uv-receipt.toml"),
                    launcher=file_hash(Path(info["bin"]) / "freehand.exe"), bundle=bundle(install))
        return digest(info)

    def task(self, operation: str, request_id: str) -> None:
        self.shell(operation, "-RequestId", request_id, "-Interpreter", str(self.pythonw))

    def processes(self) -> list[Process]:
        rows = json.loads(self.shell("processes"))
        require(isinstance(rows, list), "unknown-process")
        result = []
        for row in rows:
            proc = Process(**row)
            require(proc.role in {"app", "child", "daemon", "other"} and type(proc.pid) is int and proc.pid > 0
                    and type(proc.started) is int and proc.started > 0, "unknown-process")
            result.append(proc)
        return result

    @contextmanager
    def prepare_app(self, pid: int, daemon_pid: int) -> Iterator[Desktop]:
        # * Each attempt has a new challenge, even when retrying the same request against the same process.
        path = admission.directory() / f"prepare-{pid}"
        flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_TEMPORARY | os.O_BINARY
        with os.fdopen(os.open(path, flags), "r+b", buffering=0) as stream:
            desktop = Desktop(stream, b"", time.monotonic() + DESKTOP_HOLD_SECONDS)
            desktop.send(f"{uuid.uuid4().hex} {daemon_pid}".encode("ascii"))
            yield desktop

    def install(self, operation: str, gate: BinaryIO) -> None:
        self.shell(operation, gate=gate)
        if operation == "install":
            expected = bundle(self.root / "desktop/dist/win-unpacked")
            actual = bundle(Path(os.environ["LOCALAPPDATA"]) / "Programs/freehand-desktop")
            require(expected == actual, "copy-verification-failed")

    def restart(self) -> tuple[int, int | None]:
        output = self.shell("restart")
        pid, = re.findall(r"^APP_PID=(\d+)\r?$", output, re.MULTILINE)
        # * Missing launch evidence vetoes only the optional turn, not the installation.
        ticks = re.findall(r"^APP_LAUNCH_STARTED=([1-9][0-9]{0,18})\r?$", output, re.MULTILINE)
        return int(pid), int(ticks[0]) if len(ticks) == 1 else None


def home_path() -> Path:
    return Path(os.environ.get("FREEHAND_HOME") or Path.home() / ".freehand")


def check_leases() -> None:
    sessions = home_path() / "sessions"
    try:
        entries = list(sessions.iterdir())
    except FileNotFoundError:
        return
    for path in entries:
        if os.name == "nt":
            if not (path.name.startswith(".") and path.name.endswith(".lock")):
                continue
            name = path.name[1:-5]
            require(name not in {"", ".", ".."}, "unknown-lease")
            path = sessions / name
        elif not path.is_dir():
            continue
        if filelock.session_in_use(path):
            raise Busy("session")


def service_call(state: Record, path: str, body: Record | None = None) -> Record:
    # * Do not let a stale address send the bearer to a proxy, redirect or another host.
    token = state["token"]
    url = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})/\?token=([A-Za-z0-9_-]+)", state["url"])
    require(url and url[2] == token and 0 < int(url[1]) <= 65535, "invalid-service-address")
    client = http.client.HTTPConnection("127.0.0.1", int(url[1]), timeout=15)
    try:
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
        client.request("GET" if body is None else "POST", path, None if body is None else json.dumps(body), headers)
        response = client.getresponse()
        if response.status == 409:
            raise Busy("service-refused")
        require(response.status == 200, "unknown-service")
        payload = json.loads(response.read())
        require(isinstance(payload, dict), "unknown-service")
        return payload
    finally:
        client.close()


@dataclass(frozen=True)
class Service:
    app: Process | None
    daemon: Process | None
    state: Record | None = field(repr=False)


@dataclass
class Attempt:
    """Only the live worker knows which external operations it actually attempted."""

    prepared: Service | None = None
    previous: Service | None = None
    shutdown_sent: bool = False
    stopped: bool = False
    advanced: bool = False
    installed: str | None = None
    restart_pid: int | None = None
    restart_started: int | None = None
    restarted: Service | None = None

    def capture_preparation(self, desktop: Desktop, service: Service) -> None:
        # * A pin check can fail after save but before confirmation. Reject a revoked or expired pause on unwind.
        if self.shutdown_sent or not desktop.ready:
            return
        try:
            desktop.check()
        except (Refused, OSError, ValueError):
            # * Preserve the original update failure; only its notification loses authorization.
            return
        self.prepared = service


def probe(host: Windows, *, restarting: bool = False) -> Service:
    processes = host.processes()
    apps = [p for p in processes if p.role == "app"]
    daemons = [p for p in processes if p.role == "daemon"]
    require(len(apps) <= 1 and len(daemons) <= 1, "ambiguous-processes")
    if any(p.role == "other" for p in processes):
        raise Busy("bundled-cli")
    app = apps[0] if apps else None
    daemon = daemons[0] if daemons else None
    if not app and any(p.role == "child" for p in processes):
        raise Busy("desktop-exiting")
    try:
        state = json.loads((home_path() / "web.json").read_text("utf-8"))
    except FileNotFoundError:
        if processes:
            raise Busy("starting-or-stopping")
        return Service(None, None, None)
    require(daemon and isinstance(state, dict) and type(state.get("pid")) is int and state["pid"] == daemon.pid,
            "unbound-service")
    require(isinstance(state.get("build"), str) and state["build"], "unknown-build")

    def ping() -> None:
        answer = service_call(state, "/api/ping")
        require(type(answer.get("pid")) is int and answer["pid"] == daemon.pid
                and answer.get("build") == state["build"] and type(answer.get("admission")) is int
                and answer["admission"] == 1, "unbound-service")
        for key in ("busy", "warming", "settling"):
            require(type(answer.get(key)) is bool, "unknown-activity")
            if answer[key] and not restarting:
                raise Busy(key)

    ping()
    overview = service_call(state, "/api/state")
    groups = [overview["sessions"], overview["pinned"], overview["no_project"]["sessions"]]
    require(isinstance(overview["projects"], list), "unknown-overview")
    groups.extend(project["sessions"] for project in overview["projects"])
    for rows in groups:
        require(isinstance(rows, list), "unknown-overview")
        for row in rows:
            require(type(row.get("busy")) is bool, "unknown-activity")
            if row["busy"] and not restarting:
                raise Busy("session")
    ping()
    return Service(app, daemon, state)


def wait_for_exit(host: Windows, service: Service, *, closing_app: bool = False) -> None:
    deadline = time.monotonic() + STOP_SECONDS
    while True:
        processes = host.processes()
        require(all(p in (service.app, service.daemon) or p.role == "child" for p in processes), "process-changed")
        if not processes:
            return
        if not closing_app and service.app in processes and service.daemon not in processes:
            return
        require(time.monotonic() < deadline, "stop-timeout")
        time.sleep(0.5)


def stop(host: Windows, service: Service, desktop: Desktop | None, attempt: Attempt) -> None:
    if service.daemon:
        state = service.state
        # * Exclusive admission covers the full activity and session checks immediately before applying.
        # * Recheck PID, build and admission=1 here; /api/shutdown is the sole atomic activity gate after applying.
        require(state and service == probe(host, restarting=True), "service-changed")
        check_leases()
        if service.app:
            require(desktop, "desktop-unavailable")
            desktop.check()
        attempt.shutdown_sent = True
        try:
            body = {"update_pid": service.daemon.pid, "build": state["build"]}
            reply = service_call(state, "/api/shutdown", body)
        except Busy:
            # * Only an explicit HTTP 409 rules out an accepted shutdown with a lost reply.
            attempt.shutdown_sent = False
            raise
        require(reply.get("ok") is True, "shutdown-not-confirmed")
        wait_for_exit(host, service)
    remaining = host.processes()
    require(all(p in (service.app, service.daemon) or p.role == "child" for p in remaining), "process-changed")
    if service.app and service.app in remaining:
        require(desktop, "desktop-unavailable")
        desktop.send(b" quit")
    # * Electron children can outlive the app even when it exits before the quit request.
    if remaining:
        wait_for_exit(host, service, closing_app=True)
    require(not host.processes() and not (home_path() / "web.json").exists(), "shutdown-incomplete")


def restart(host: Windows, attempt: Attempt) -> Service:
    attempt.restart_pid, attempt.restart_started = host.restart()
    deadline = time.monotonic() + START_SECONDS
    while True:
        try:
            service = probe(host, restarting=True)
            require(service.app and service.app.pid == attempt.restart_pid, "restart-pid-changed")
            if service.daemon:
                return service
        except Busy:
            pass
        require(time.monotonic() < deadline, "restart-timeout")
        time.sleep(0.5)


def folder(request_id: str) -> Path:
    require(isinstance(request_id, str) and REQUEST_ID.fullmatch(request_id), "invalid-id")
    return admission.directory() / request_id


def save(record: Record, **changes: Any) -> Record:
    record.update(changes)
    if "resume" in record and (record["status"] in {"cancelled", "expired", "interrupted"}
                               or record["status"] == "failed" and record["phase"] == "handoff"):
        record.update(resume_status="skipped", resume_reason="update-" + record["status"])
    atomic(folder(record["id"]) / "state.json", record)
    return record


def latest() -> str | None:
    try:
        return json.loads((admission.directory() / "latest.json").read_text("utf-8"))["id"]
    except FileNotFoundError:
        return None


def read(root: Path, request_id: str, *, owner: bool = False, previous: bool = False) -> Record:
    """Read under queue.lock. The OS lifetime lock distinguishes a dead worker from a long build."""
    directory = folder(request_id)
    record = json.loads((directory / "state.json").read_text("utf-8"))
    bound = record["root"] == digest(identity(root))
    require(record["id"] == request_id and (bound or previous), "wrong-request")
    status = record["status"]
    if status not in LIVE:
        if (not owner and record.get("resume_status") in ("pending", "reopening", "ready")
                and not update_resume.worker_alive(directory)):
            return save(record, resume_status="skipped", resume_reason="worker-exited")
        return record
    require(request_id == latest(), "superseded")
    if status in CANCELLABLE:
        # * Only an explicit null after acknowledgement removes the deadline. Older workers store a timestamp.
        expires = record.get("expires")
        if expires is None:
            expired = status != "waiting" or "expires" not in record
        else:
            expired = not record["created"] <= time.time() < expires
        if expired:
            return save(record, status="expired", reason="deadline")
    if not owner and status != "queued":
        try:
            with filelock.hold(directory / "worker.lock", blocking=False):
                return save(record, status="interrupted", reason="worker-exited",
                            head=actual_head(root) if bound else "unknown")
        except BlockingIOError:
            pass
    return record


def inspect_request(host: Windows, request_id: str | None = None, *, cancel: bool = False) -> Record:
    with queue():
        if request_id is None:
            require(not cancel, "id-required")
            request_id = latest()
        require(request_id, "no-request")
        record = read(host.root, request_id)
        if cancel:
            require(record["status"] in CANCELLABLE | {"cancelled"}, "too-late")
            save(record, status="cancelled", reason="operator")
        return record


def check_pins(host: Windows, record: Record) -> None:
    require(host.binding() == record["binding"], "installation-changed")
    pins = release(host.root, record["target"])
    require(all(record[key] == value for key, value in pins.items()), "release-changed")


def desktop_identity(service: Service) -> Record:
    require(service.app and service.daemon and service.state, "desktop-required")
    version = service.state.get("version")
    require(isinstance(version, str) and update_resume.APP_VERSION.fullmatch(version), "unknown-version")
    return {"app": [service.app.pid, service.app.started], "daemon": [service.daemon.pid, service.daemon.started],
            "build": digest(service.state["build"]), "version": version}


def resume_source(host: Windows) -> tuple[Service, Record]:
    directory = Path(os.environ.get("FREEHAND_SESSION", ""))
    cursor = os.environ.get("FREEHAND_UPDATE_TURN", "")
    require(directory.is_absolute() and update_resume.SESSION.fullmatch(directory.name)
            and update_resume.CURSOR.fullmatch(cursor) and directory.is_dir()
            and directory.parent.resolve() == (home_path() / "sessions").resolve(), "desktop-turn-required")
    # * The requesting turn is active. This identification probe grants no authority to stop or update.
    try:
        service = probe(host, restarting=True)
    except Busy as exc:
        raise Refused("desktop-unavailable") from exc
    return service, {"version": update_resume.VERSION, "session": directory.name, "cursor": cursor,
                     "origin": desktop_identity(service)}


def enqueue(host: Windows, target: str, *, auto_resume: bool = False) -> Record:
    # * Scheduling is distinct from authorization. The worker cannot advance until the requester sees its ACK.
    with admission.reader():
        pins = release(host.root, target)
        binding = host.binding()
        if auto_resume:
            service, ticket = resume_source(host)
            challenge = uuid.uuid4().hex
        with queue():
            previous = latest()
            if previous:
                prior = read(host.root, previous, previous=True)
                require(prior["status"] not in LIVE, "already-requested")
                if prior.get("resume_status") in ("pending", "reopening", "ready", "claimed"):
                    require(not update_resume.worker_alive(folder(previous)), "already-requested")
            request_id = uuid.uuid4().hex
            directory = folder(request_id)
            directory.mkdir()
            for name in SNAPSHOT:
                source = SOURCE / name
                destination = directory / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, destination)
            created = time.time()
            record = {"id": request_id, "root": digest(identity(host.root)), "binding": binding, **pins}
            if auto_resume:
                record.update(resume=ticket, resume_status="pending", resume_reason="")
                try:
                    record["resume_binding"] = update_resume.binding(record, home_path())
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    raise Refused("desktop-turn-required") from exc
                record["resume_proof"] = update_resume.proof(record, challenge)
            save(record, status="queued", phase="handoff", reason="", head=pins["base"], was_running=None,
                 created=created, expires=created + HANDSHAKE_SECONDS)
            atomic(admission.directory() / "latest.json", {"id": request_id})
        if auto_resume:
            try:
                body = {"id": request_id, "challenge": challenge}
                reply = service_call(service.state, "/api/update-resume/bind", body)
            except (OSError, ValueError, Busy, Refused, http.client.HTTPException):
                reply = {}
            if reply != {"result": "bound"}:
                # * Never schedule an update with a silently downgraded continuation request.
                reason = "resume-draft" if reply.get("result") == "draft" else "desktop-turn-required"
                with queue():
                    record = read(host.root, request_id)
                    if record["status"] == "queued":
                        save(record, status="failed", reason=reason)
                    return record
        try:
            host.task("register", request_id)
            while True:
                with queue():
                    record = read(host.root, request_id)
                    if record["status"] == "ready":
                        return save(record, status="waiting", phase="idle", expires=None)
                    if record["status"] != "queued":
                        return record
                time.sleep(0.2)
        except Exception:
            with queue():
                record = read(host.root, request_id)
                if record["status"] in {"queued", "ready"}:
                    save(record, status="failed", reason="handoff-failed")
                return record
        finally:
            if record["status"] not in {"waiting", "applying"}:
                host.task("remove", request_id)


def checkpoint(host: Windows, record: Record, phase: str, **changes: Any) -> None:
    with queue():
        save(record, phase=phase, head=actual_head(host.root), **changes)


def promote(host: Windows, record: Record, gate: BinaryIO, service: Service, desktop: Desktop | None,
            attempt: Attempt) -> None:
    """Stop before the pinned fast-forward. No branch lookup, rollback or fallback to a forced updater."""
    attempt.previous = service
    stop(host, service, desktop, attempt)
    attempt.stopped = True
    checkpoint(host, record, "pre-ff")
    check_leases()
    require(not host.processes(), "process-changed")
    check_pins(host, record)
    check_leases()
    checkpoint(host, record, "ff")
    require(record["head"] == record["base"], "base-changed")
    with admission.replacing():
        git(host.root, "merge", "--ff-only", "--no-edit", "--no-autostash", record["target"], gate=gate)
        attempt.advanced = True
        verify_head(host.root, record)
        for phase in ("build", "sync", "install"):
            checkpoint(host, record, phase)
            host.install(phase, gate)
            verify_head(host.root, record)
        if record.get("resume_revision") and record["was_running"]:
            try:
                attempt.installed = host.binding()
            except (Refused, OSError, ValueError, KeyError, TypeError):
                # * An optional recovery witness cannot turn an otherwise verified install into a failure.
                attempt.installed = None


def check_delivery(host: Windows, record: Record) -> None:
    """Under queue.lock, never act on an old snapshot or on behalf of another request."""
    require(latest() == record["id"] and read(host.root, record["id"], owner=True) == record, "stale")
    require(record["resume_binding"] == update_resume.binding(record, home_path()), "stale")


def verify_base(host: Windows, record: Record) -> None:
    # * A changed integration worktree can veto promotion without affecting the installed release.
    require(record["head"] == record["base"], "base-changed")
    require(host.binding() == record["binding"], "installation-changed")
    require(check_checkout(host.root, "refs/heads/dev", host.root / ".git") == record["base"], "base-changed")
    require(not (admission.directory() / "generation.pending").exists(), "replacement-incomplete")


def failure_service(host: Windows, record: Record, attempt: Attempt) -> Service:
    """Under shared admission, choose exactly one known-good Desktop or decline. Never repair an install."""
    phase = record["phase"]
    if phase in ("idle", "stop"):
        require(not attempt.shutdown_sent, "shutdown-uncertain")
        verify_base(host, record)
        return probe(host, restarting=True)
    require(attempt.stopped and record["was_running"] is True, "desktop-not-stopped")
    if phase == "restart":
        # * Task Scheduler can start the app even if no reply survives. Never dispatch a second launch.
        require(attempt.restart_pid and record["reason"] != "restart-pid-changed", "restart-unconfirmed")
        require(attempt.installed and host.binding() == attempt.installed, "installation-changed")
        require(not (admission.directory() / "generation.pending").exists(), "replacement-incomplete")
        verify_head(host.root, record)
        running = probe(host, restarting=True)
        require(running.app and running.app.pid == attempt.restart_pid, "restart-pid-changed")
        return running
    require(phase in ("pre-ff", "ff") and not attempt.advanced and not attempt.restart_pid, "partial-install")
    verify_base(host, record)
    check_leases()
    require(not host.processes() and not (home_path() / "web.json").exists(), "desktop-changed")
    with queue():
        check_delivery(host, record)
        save(record, resume_status="reopening")
    try:
        running = restart(host, attempt)
    except (Refused, OSError, ValueError, http.client.HTTPException) as exc:
        raise Refused("reopen-unconfirmed") from exc
    verify_base(host, record)
    return running


def deliver_resume(host: Windows, record: Record, attempt: Attempt) -> Record:
    """One attempt only. Losing an acknowledgement cannot undo a claim or change the installation outcome."""
    result = "unconfirmed"
    try:
        require(record["resume_status"] == "pending", "stale")
        if record["phase"] in ("idle", "stop") and not attempt.shutdown_sent:
            require(attempt.prepared, "editor-unconfirmed")
        if record["phase"] == "idle":
            # * A failed probe can precede the requesting turn's final save. Hold no admission or queue lock here.
            deadline = time.monotonic() + CONFIRM_TURN_SECONDS
            expires = record["expires"]
            while (not record.get("resume_revision") and time.monotonic() < deadline
                   and (expires is None or time.time() < expires)):
                time.sleep(0.2)
                with queue():
                    current = read(host.root, record["id"], owner=True)
                    if "resume_revision" in current:
                        record["resume_revision"] = current["resume_revision"]
                    require(current == record and latest() == record["id"], "stale")
        else:
            require(attempt.previous and record["resume"]["origin"] == desktop_identity(attempt.previous),
                    "desktop-changed")
        require(record.get("resume_revision"), "turn-unconfirmed")
        with admission.reader():
            service = attempt.restarted if record["status"] == "succeeded" else failure_service(host, record, attempt)
            require(service, "desktop-changed")
            if record["phase"] in ("idle", "stop"):
                require(service == attempt.prepared, "desktop-changed")
            else:
                require(service.app and service.app.pid == attempt.restart_pid
                        and service.app.started == attempt.restart_started, "launch-unconfirmed")
            destination = desktop_identity(service)
            update_resume.check_result(record, destination)
            require(service == probe(host, restarting=True), "desktop-changed")
            challenge = uuid.uuid4().hex
            with queue():
                check_delivery(host, record)
                record.update(resume_status="ready", resume_destination=destination)
                save(record, resume_proof=update_resume.proof(record, challenge))
            body = {"id": record["id"], "challenge": challenge}
            reply = service_call(service.state, "/api/update-resume/start", body)
            if reply.get("result") in ("started", "busy", "draft", "stale", "unavailable"):
                result = reply["result"]
    except (Refused, update_resume.Unavailable, Busy) as exc:
        result = str(exc)
    except (admission.Updating, OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
        # ! Never copy an HTTP exception, session data or a process response into the worker receipt.
        result = "delivery-failed"
    with queue():
        current = read(host.root, record["id"], owner=True)
        if current.get("resume_status") == "claimed" and result == "started":
            return save(current, resume_status="started", resume_reason="")
        if current.get("resume_status") in ("pending", "reopening", "ready"):
            reason = "unconfirmed" if result == "started" else result
            return save(current, resume_status="skipped", resume_reason=reason)
        return current


def try_update(host: Windows, request_id: str, attempt: Attempt) -> Record:
    """Admit only the idle interval confirmed again under the exclusive OS lease."""
    before = probe(host)
    with ExitStack() as stack:
        desktop = None
        if before.app:
            # * The renderer needs the live HTTP writer for its draft flush. Refuse legacy shells without an ACK.
            require(before.daemon, "unbound-service")
            desktop = stack.enter_context(host.prepare_app(before.app.pid, before.daemon.pid))
            desktop.wait_ready(host, request_id, DESKTOP_PREPARE_SECONDS)
        try:
            gate = stack.enter_context(admission.exclusive())
        except BlockingIOError:
            raise Busy("in-use") from None
        with queue():
            record = read(host.root, request_id, owner=True)
            if record["status"] != "waiting":
                return record
        if desktop and "resume" in record:
            stack.callback(attempt.capture_preparation, desktop, before)
        check_pins(host, record)
        service = probe(host)
        if service != before:
            raise Busy("service-changed")
        if desktop:
            # * Reconfirm the frozen renderer under admission without issuing another storage POST.
            desktop.send(b" check")
            desktop.wait_ready(host, request_id, DESKTOP_CONFIRM_SECONDS)
            if probe(host) != service:
                raise Busy("service-changed")
        # * A shared session probe can deny the next queued turn its nonblocking writer lease.
        check_leases()
        # * Cancellation and stop authorization share the same transaction. Neither wins on an old snapshot.
        with queue():
            record = read(host.root, request_id, owner=True)
            if record["status"] != "waiting":
                return record
            if desktop:
                desktop.check()
            save(record, status="applying", phase="stop", reason="", was_running=service.app is not None)
        promote(host, record, gate, service, desktop, attempt)
    # * Desktop needs a new launch lease. The last installation check must finish before admission reopens.
    if record["was_running"]:
        checkpoint(host, record, "restart")
        attempt.restarted = restart(host, attempt)
    checkpoint(host, record, "done", status="succeeded")
    return record


def run_worker(host: Windows, request_id: str) -> Record:
    """A worker is authorized only by a durable queued -> ready -> waiting handshake."""
    with filelock.hold(folder(request_id) / "worker.lock", blocking=False):
        with queue():
            record = read(host.root, request_id, owner=True)
            if record["status"] != "queued":
                return record
        attempt = Attempt()
        try:
            # * Removing the demand-only definition does not stop its running instance. There is no logon trigger.
            host.task("remove", request_id)
            check_pins(host, record)
            with queue():
                record = read(host.root, request_id, owner=True)
                if record["status"] != "queued":
                    return record
                save(record, status="ready")
            while True:
                with queue():
                    record = read(host.root, request_id, owner=True)
                    if record["status"] not in {"ready", "waiting"}:
                        return record
                if record["status"] == "ready":
                    time.sleep(0.2)
                    continue
                try:
                    record = try_update(host, request_id, attempt)
                    if record["status"] != "succeeded":
                        return record
                    break
                except Busy as exc:
                    # * Only a refusal after stop authorization belongs to a terminal attempt.
                    if attempt.previous is None:
                        attempt = Attempt()
                    with queue():
                        record = read(host.root, request_id, owner=True)
                        if record["status"] == "applying":
                            raise
                        if record["status"] != "waiting":
                            return record
                        if record["reason"] != str(exc):
                            save(record, reason=str(exc))
                    time.sleep(POLL_SECONDS)
        except Exception as exc:
            # ! External errors can contain a complete command, URL or credentials. Expose only a phase and code.
            reason = str(exc) if isinstance(exc, (Refused, Busy)) else "unknown"
            with queue():
                record = read(host.root, request_id, owner=True)
                if record["status"] not in LIVE:
                    return record
                accepted = record["status"] in ("waiting", "applying")
                save(record, status="failed", reason=reason, head=actual_head(host.root))
                if not accepted:
                    return record
        # * No status inspection, late worker or failed delivery can enter this branch a second time.
        return deliver_resume(host, record, attempt) if "resume" in record else record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="action", required=True)
    request = commands.add_parser("request-update", allow_abbrev=False,
                                  help="request a reviewed integration/next fast-forward")
    request.add_argument("--target", required=True, help="operator-approved full commit SHA")
    request.add_argument("--reviewed", action="store_true", required=True, help="confirm checks for this exact commit")
    request.add_argument("--auto-resume", action="store_true", help="continue or report failure in Desktop")
    for name in ("update-status", "cancel-update", "worker"):
        command = commands.add_parser(name)
        command.add_argument("--id", required=name != "update-status", help="32 lowercase hexadecimal digits")
    args = parser.parse_args(argv)
    try:
        require(os.name == "nt", "windows-required")
        if args.action == "worker":
            require(SOURCE == folder(args.id) and Path(sys.executable).name.lower() == "pythonw.exe",
                    "invalid-worker")
            record = run_worker(Windows(Path.cwd().resolve()), args.id)
            return 0 if record["status"] in {"succeeded", "cancelled", "expired"} else 1
        host = Windows(SOURCE)
        if args.action == "request-update":
            record = enqueue(host, args.target.lower(), auto_resume=args.auto_resume)
        else:
            record = inspect_request(host, args.id, cancel=args.action == "cancel-update")
        for key in PUBLIC + ("resume_status", "resume_reason"):
            value = record.get(key)
            if value is not None:
                print(f"{key.upper()}={int(value) if isinstance(value, bool) else value}")
        return int(args.action == "request-update" and record["status"] != "waiting")
    except Exception as exc:
        if args.action != "worker":
            print("STATUS=failed")
            print("REASON=" + (str(exc) if isinstance(exc, Refused) else "unavailable"))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
