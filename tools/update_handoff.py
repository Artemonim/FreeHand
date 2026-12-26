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
import tempfile
import time
from typing import Any, BinaryIO, Iterator
import uuid

SOURCE = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    # * Isolated Python has no site packages or script directory. Worker imports are from the request snapshot.
    sys.path.insert(0, str(SOURCE / "src"))

from freehand import update_admission as admission
from freehand.runtime import filelock

CANDIDATE = "refs/heads/integration/next"
SHA = re.compile(r"[0-9a-f]{40}")
REQUEST_ID = re.compile(r"[0-9a-f]{32}")
HANDSHAKE_SECONDS = 60
PENDING_SECONDS = 1800
POLL_SECONDS = 3
DESKTOP_PREPARE_SECONDS = 20
DESKTOP_CONFIRM_SECONDS = 5
DESKTOP_HOLD_SECONDS = 90
STOP_SECONDS = 30
START_SECONDS = 45
SNAPSHOT = ("tools/update_handoff.py", "tools/update_handoff.ps1", "build.ps1", "src/freehand/__init__.py",
            "src/freehand/update_admission.py", "src/freehand/runtime/__init__.py",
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


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def identity(path: Path) -> list[Any]:
    info = path.stat()
    return [os.path.normcase(str(path.resolve())), info.st_dev, info.st_ino]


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

    def read(self) -> bytes:
        require(time.monotonic() < self.deadline, "desktop-timeout")
        self.stream.seek(0)
        return self.stream.read(128)

    def check(self) -> None:
        require(self.read() == self.expected, "desktop-changed")

    def send(self, command: bytes) -> None:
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

    def restart(self) -> int:
        output = self.shell("restart")
        pid, = re.findall(r"^APP_PID=(\d+)\r?$", output, re.MULTILINE)
        return int(pid)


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


def stop(host: Windows, service: Service, desktop: Desktop | None) -> None:
    if service.daemon:
        state = service.state
        require(state and service == probe(host), "service-changed")
        check_leases()
        if service.app:
            require(desktop, "desktop-unavailable")
            desktop.check()
        reply = service_call(state, "/api/shutdown", {"update_pid": service.daemon.pid, "build": state["build"]})
        require(reply.get("ok") is True, "shutdown-not-confirmed")
        wait_for_exit(host, service)
    if service.app and service.app in host.processes():
        require(desktop, "desktop-unavailable")
        desktop.send(b" quit")
        wait_for_exit(host, service, closing_app=True)
    require(not host.processes() and not (home_path() / "web.json").exists(), "shutdown-incomplete")


def restart(host: Windows) -> None:
    pid = host.restart()
    deadline = time.monotonic() + START_SECONDS
    while True:
        try:
            service = probe(host, restarting=True)
            require(service.app and service.app.pid == pid, "restart-pid-changed")
            if service.daemon:
                return
        except Busy:
            pass
        require(time.monotonic() < deadline, "restart-timeout")
        time.sleep(0.5)


def atomic(path: Path, value: Record) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        json.dump(value, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stream.name, path)


def folder(request_id: str) -> Path:
    require(isinstance(request_id, str) and REQUEST_ID.fullmatch(request_id), "invalid-id")
    return admission.directory() / request_id


def save(record: Record, **changes: Any) -> Record:
    record.update(changes)
    atomic(folder(record["id"]) / "state.json", record)
    return record


def queue():
    directory = admission.directory()
    directory.mkdir(exist_ok=True)
    return filelock.hold(directory / "queue.lock")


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
        return record
    require(request_id == latest(), "superseded")
    if status in CANCELLABLE and not record["created"] <= time.time() < record["expires"]:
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


def enqueue(host: Windows, target: str) -> Record:
    # * Scheduling is distinct from authorization. The worker cannot advance until the requester sees its ACK.
    with admission.reader():
        pins = release(host.root, target)
        binding = host.binding()
        with queue():
            previous = latest()
            if previous:
                prior = read(host.root, previous, previous=True)
                require(prior["status"] not in LIVE, "already-requested")
            request_id = uuid.uuid4().hex
            directory = folder(request_id)
            directory.mkdir()
            for name in SNAPSHOT:
                source = SOURCE / name
                destination = directory / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, destination)
            created = time.time()
            record = save({"id": request_id, "root": digest(identity(host.root)), "binding": binding, **pins},
                          status="queued", phase="handoff", reason="", head=pins["base"], was_running=None,
                          created=created, expires=created + HANDSHAKE_SECONDS)
            atomic(admission.directory() / "latest.json", {"id": request_id})
        try:
            host.task("register", request_id)
            while True:
                with queue():
                    record = read(host.root, request_id)
                    if record["status"] == "ready":
                        return save(record, status="waiting", phase="idle", expires=time.time() + PENDING_SECONDS)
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


def promote(host: Windows, record: Record, gate: BinaryIO, service: Service, desktop: Desktop | None) -> None:
    """Stop before the pinned fast-forward. No branch lookup, rollback or fallback to a forced updater."""
    stop(host, service, desktop)
    checkpoint(host, record, "pre-ff")
    check_leases()
    require(not host.processes(), "process-changed")
    check_pins(host, record)
    check_leases()
    checkpoint(host, record, "ff")
    require(record["head"] == record["base"], "base-changed")
    with admission.replacing():
        git(host.root, "merge", "--ff-only", "--no-edit", "--no-autostash", record["target"], gate=gate)
        verify_head(host.root, record)
        for phase in ("build", "sync", "install"):
            checkpoint(host, record, phase)
            host.install(phase, gate)
            verify_head(host.root, record)


def try_update(host: Windows, request_id: str) -> Record:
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
        check_pins(host, record)
        service = probe(host)
        if service != before:
            raise Busy("service-changed")
        if desktop:
            # * Reconfirm the frozen renderer under admission without issuing another storage POST.
            desktop.send(b" check")
            desktop.wait_ready(host, request_id, DESKTOP_CONFIRM_SECONDS)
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
        promote(host, record, gate, service, desktop)
    # * Desktop needs a new launch lease. The last installation check must finish before admission reopens.
    if record["was_running"]:
        checkpoint(host, record, "restart")
        restart(host)
    checkpoint(host, record, "done", status="succeeded")
    return record


def run_worker(host: Windows, request_id: str) -> Record:
    """A worker is authorized only by a durable queued -> ready -> waiting handshake."""
    with filelock.hold(folder(request_id) / "worker.lock", blocking=False):
        with queue():
            record = read(host.root, request_id, owner=True)
            if record["status"] != "queued":
                return record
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
                    return try_update(host, request_id)
                except Busy as exc:
                    with queue():
                        record = read(host.root, request_id, owner=True)
                        if record["status"] == "applying":
                            return save(record, status="failed", reason=str(exc), head=actual_head(host.root))
                        if record["status"] != "waiting":
                            return record
                        if record["reason"] != str(exc):
                            save(record, reason=str(exc))
                    time.sleep(POLL_SECONDS)
        except Exception as exc:
            # ! External errors can contain a complete command, URL or credentials. Expose only a phase and code.
            reason = str(exc) if isinstance(exc, Refused) else "unknown"
            with queue():
                record = read(host.root, request_id, owner=True)
                if record["status"] in LIVE:
                    save(record, status="failed", reason=reason, head=actual_head(host.root))
                return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="action", required=True)
    request = commands.add_parser("request-update", help="request a reviewed integration/next fast-forward")
    request.add_argument("--target", required=True, help="operator-approved full commit SHA")
    request.add_argument("--reviewed", action="store_true", required=True, help="confirm checks for this exact commit")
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
            record = enqueue(host, args.target.lower())
        else:
            record = inspect_request(host, args.id, cancel=args.action == "cancel-update")
        for field in PUBLIC:
            value = record[field]
            if value is not None:
                print(f"{field.upper()}={int(value) if isinstance(value, bool) else value}")
        return int(args.action == "request-update" and record["status"] != "waiting")
    except Exception as exc:
        if args.action != "worker":
            print("STATUS=failed")
            print("REASON=" + (str(exc) if isinstance(exc, Refused) else "unavailable"))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
