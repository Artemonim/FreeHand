"""End-to-end and integration contracts for the one-shot update worker on disposable repositories."""
from __future__ import annotations

from contextlib import ExitStack
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from typing import NamedTuple
import uuid

import pytest

from fakes import SERVER_POLL_INTERVAL
from freehand import __version__, update_admission, update_resume
from freehand.runtime import filelock
from waiting import wait_until


ROOT = Path(__file__).resolve().parents[1]
WINDOWS = sys.platform == "win32"
PWSH_NAME = "pwsh.exe"

_CSHARP_SHIM = r"""
using System;
using System.Diagnostics;
using System.Text;

public static class PwshBoundaryShim {
    private static string Quote(string value) {
        return "\"" + value.Replace("\"", "\\\"") + "\"";
    }
    public static int Main(string[] args) {
        if (args.Length < 4 || args[2] != "-File") return 64;
        string python = Environment.GetEnvironmentVariable("FAKE_BRIDGE_PYTHON");
        string script = Environment.GetEnvironmentVariable("FAKE_BRIDGE_SCRIPT");
        StringBuilder command = new StringBuilder();
        command.Append(Quote(script)).Append(" --bridge ").Append(Quote(args[3]));
        for (int i = 4; i < args.Length; i++) command.Append(" ").Append(Quote(args[i]));
        ProcessStartInfo psi = new ProcessStartInfo(python, command.ToString());
        psi.UseShellExecute = false;
        psi.CreateNoWindow = true;
        psi.RedirectStandardOutput = true;
        psi.RedirectStandardError = true;
        using (Process child = Process.Start(psi)) {
            string stdout = child.StandardOutput.ReadToEnd();
            string stderr = child.StandardError.ReadToEnd();
            child.WaitForExit();
            Console.Out.Write(stdout);
            Console.Out.Flush();
            Console.Error.Write(stderr);
            Console.Error.Flush();
            return child.ExitCode;
        }
    }
}
"""

_FAKE_BRIDGE = r'''"""Simulated PowerShell/Task Scheduler/installer boundary for disposable update tests."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

sys.path.insert(0, os.environ["FAKE_ADMISSION_SRC"])
from freehand import update_admission
from freehand.runtime import filelock


def save_json(path, value):
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    tmp.write_text(json.dumps(value), encoding="utf-8")
    os.replace(tmp, path)


def git_head(root):
    out = subprocess.run(
        ["git", "--no-optional-locks", "rev-parse", "--verify", "HEAD"], cwd=root,
        capture_output=True, text=True, timeout=15,
    )
    return out.stdout.strip() if out.returncode == 0 else "unknown"


def bundle(dir_path):
    rels = ("Freehand.exe", "resources/freehand/freehand.exe", "resources/app.asar")
    files = {}
    for rel in rels:
        p = Path(dir_path) / rel
        files[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    marker = {"protocol": 1, **files}
    (Path(dir_path) / "update-admission.json").write_text(json.dumps(marker), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--bridge", required=True)
    parser.add_argument("-Operation", dest="op", required=True)
    parser.add_argument("-RequestId", dest="request_id")
    parser.add_argument("-Interpreter", dest="interpreter")
    args = parser.parse_args()
    bdir = Path(os.environ["FAKE_BOUNDARY_DIR"])
    cfg = json.loads((bdir / "config.json").read_text(encoding="utf-8"))
    root = Path(cfg["root"])
    state_path = bdir / "state.json"
    with filelock.hold(bdir / "state.lock"):
        state = json.loads(state_path.read_text(encoding="utf-8"))
        op = args.op
        mutating = op in ("build", "sync", "install", "restart")
        event = {
            "op": op, "request_id": args.request_id, "bridge": str(Path(args.bridge).resolve()),
            "head": git_head(root) if mutating else None, "gate_closed": update_admission.closed(),
        }
        if op in ("build", "sync", "install"):
            # Real bridge refuses a phase not owned by a staged applying request.
            staged_root = Path(cfg["profile"]) / ".freehand-update"
            bridge_path = Path(args.bridge).resolve()
            if not bridge_path.is_relative_to(staged_root.resolve()):
                sys.stderr.write("bridge outside snapshot")
                return 41
            req_id = bridge_path.parent.parent.name
            staged = json.loads((bridge_path.parent.parent / "state.json").read_text(encoding="utf-8"))
            if staged["id"] != req_id or staged["status"] != "applying" or staged["phase"] != op:
                return 42
            event["phase_ok"] = True
        if op != "processes":
            with (bdir / "events.jsonl").open("a", encoding="utf-8") as log:
                log.write(json.dumps(event) + "\n")

        if op == "identity":
            print(json.dumps({
                "sid": "S-1-5-21-synthetic", "session": 1, "prefix": cfg["prefix"], "bin": cfg["bin"],
                "uv": cfg["uv"], "install": cfg["install"], "home": cfg["home"],
            }))
            return 0
        if op == "processes":
            rows = []
            if state.get("app_running"):
                rows.append({"role": "app", "pid": state["app_pid"], "started": state["app_started"]})
            if state.get("daemon_running"):
                rows.append({"role": "daemon", "pid": state["daemon_pid"], "started": state["daemon_started"]})
            if state.get("pre_ff_intruder") or state.get("heal_web_after_failure"):
                queue_dir = Path(cfg["profile"]) / ".freehand-update"
                staged = next(
                    (json.loads(p.read_text(encoding="utf-8")) for p in queue_dir.glob("*/state.json")),
                    {},
                )
                if state.get("pre_ff_intruder") and staged.get("phase") == "pre-ff":
                    seen = state.get("intruder_seen", 0) + 1
                    state["intruder_seen"] = seen
                    save_json(state_path, state)
                    if seen <= state.get("pre_ff_intruder_calls", 1):
                        rows.append({"role": "other", "pid": 629001, "started": 5001})
                if (state.get("heal_web_after_failure") and state.get("defer_web_on_restart")
                        and staged.get("status") == "failed" and staged.get("phase") == "restart"):
                    save_json(Path(cfg["home"]) / "web.json", cfg["web"])
            post_script = state.get("post_shutdown_rows")
            if post_script and state.get("service_shutdown"):
                n = state.get("post_shutdown_calls", 0)
                state["post_shutdown_calls"] = n + 1
                spec = post_script.get(str(n), post_script.get("*"))
                if spec is not None:
                    rows = [dict(r) for r in spec["rows"]]
                    state.update(spec.get("state", {}))
                save_json(state_path, state)
                event["process_rows"] = rows
            with (bdir / "events.jsonl").open("a", encoding="utf-8") as log:
                log.write(json.dumps(event) + "\n")
            print(json.dumps(rows))
            return 0
        if op == "register":
            req = args.request_id or ""
            if len(req) != 32 or not args.interpreter or Path(args.interpreter).name.lower() != "pythonw.exe":
                return 43
            staged_script = Path(cfg["profile"]) / ".freehand-update" / req / "tools/update_handoff.py"
            if not staged_script.is_file():
                return 44
            tasks = state.setdefault("tasks", {})
            if req in tasks:
                return 45
            tasks[req] = {"interpreter": args.interpreter, "cwd": str(root), "started": 1}
            save_json(state_path, state)
            return 0
        if op == "remove":
            state.setdefault("tasks", {}).pop(args.request_id or "", None)
            save_json(state_path, state)
            return 0
        if op == "restart":
            if state.get("fail_restart"):
                return 9
            state["app_running"] = True
            state["app_pid"] = state.get("app_pid", 610000) + 1
            state["app_started"] = state.get("app_started", 1000) + 1
            state["daemon_running"] = True
            state["daemon_started"] = state.get("daemon_started", 2000) + 1
            web = cfg["web"]
            if state.get("defer_web_on_restart"):
                (Path(cfg["home"]) / "web.json").unlink(missing_ok=True)
            else:
                save_json(Path(cfg["home"]) / "web.json", web)
            save_json(state_path, state)
            print(f"APP_PID={state['app_pid']}")
            if state.get("emit_launch_ticks") and not state.get("omit_launch_ticks"):
                print(f"APP_LAUNCH_STARTED={state.get('launch_ticks_override') or state['app_started']}")
            return 0

        if state.get("fail_phase") == op:
            sys.stderr.write(os.environ.get("FAKE_FAIL_SECRET", "synthetic failure"))
            return 9
        if op == "build":
            unpacked = root / "desktop/dist/win-unpacked"
            content = f"bundle-for-{event['head']}\n".encode("utf-8")
            for rel in ("Freehand.exe", "resources/freehand/freehand.exe", "resources/app.asar"):
                target = unpacked / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content + rel.encode("ascii"))
            bundle(unpacked)
        elif op == "sync":
            Path(cfg["receipt"]).write_text("synced\n", encoding="utf-8")
        elif op == "install":
            unpacked = root / "desktop/dist/win-unpacked"
            install = Path(cfg["install"])
            for rel in ("Freehand.exe", "resources/freehand/freehand.exe", "resources/app.asar"):
                target = install / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes((unpacked / rel).read_bytes())
            shutil_copy = unpacked / "update-admission.json"
            (install / "update-admission.json").write_bytes(shutil_copy.read_bytes())
            if state.get("corrupt_install"):
                with (install / "Freehand.exe").open("ab") as corrupted:
                    corrupted.write(b"corrupted-copy")
        save_json(state_path, state)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _load_worker(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _git_env(env: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in env.items() if not k.upper().startswith("GIT_")} | {
        "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1",
    }


class FakeClock:
    """Monotonic and wall clock advanced only by worker sleeps, with synchronous external hooks."""

    def __init__(self, wall: float = 1_800_000_000.0):
        self.wall = wall
        self.mono = 1000.0
        self.hooks = []

    def time(self):
        return self.wall

    def monotonic(self):
        return self.mono

    def sleep(self, seconds):
        self.mono += seconds
        if seconds >= 1.0:
            self.wall += seconds
        for hook in list(self.hooks):
            hook(seconds)
        threading.Event().wait(0)

    def __getattr__(self, name):
        return getattr(time, name)


def _git(env: dict[str, str], cwd: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "--no-optional-locks", *args], cwd=cwd, env=_git_env(env),
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert out.returncode == 0, f"git {args}: {out.stderr}"
    return out.stdout.strip()


class _GitTemplate(NamedTuple):
    root: Path
    base: str
    target: str
    tree: str


def _build_git_template(directory: Path) -> _GitTemplate:
    """Keep both branches in a standalone repo so no worktree paths survive copying."""
    root = directory / "primary"
    root.mkdir()
    profile = directory / "profile"
    profile.mkdir()
    env = {**os.environ, "HOME": str(profile), "USERPROFILE": str(profile), "XDG_CONFIG_HOME": str(profile)}

    def git(*args: str) -> str:
        return _git(env, root, *args)

    git("init", "-b", "dev")
    git("config", "user.name", "Synthetic Test")
    git("config", "user.email", "synthetic@example.invalid")
    git("config", "core.autocrlf", "false")
    (root / ".gitignore").write_text("dist/\n__pycache__/\n*.pyc\n", encoding="utf-8")
    for name in _load_worker(ROOT / "tools/update_handoff.py", "worker_paths_for_copy").SNAPSHOT:
        dst = root / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, dst)
    (root / "release-marker.txt").write_text("base release\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "base")
    base = git("rev-parse", "HEAD")
    git("checkout", "-b", "integration/next")
    (root / "release-marker.txt").write_text("reviewed release\n", encoding="utf-8")
    (root / "reviewed-feature.txt").write_text("candidate content\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "target")
    target = git("rev-parse", "HEAD")
    tree = git("rev-parse", "HEAD^{tree}")
    git("checkout", "dev")
    return _GitTemplate(root, base, target, tree)


class HandoffRig:
    def __init__(self, tmp_path: Path, monkeypatch, assets: tuple[Path, _GitTemplate]):
        shim_dir, template = assets
        self.base_dir = tmp_path
        self.profile = tmp_path / "profile"
        self.local = tmp_path / "local"
        self.roaming = tmp_path / "roaming"
        self.home = tmp_path / "fh-home"
        self.temp = tmp_path / "temp"
        self.root = tmp_path / "repos" / "primary"
        self.candidate = tmp_path / "repos" / "candidate"
        self.bdir = tmp_path / "boundary"
        self.fakebin = tmp_path / "fakebin"
        for path in (self.profile, self.local, self.roaming, self.home, self.temp,
                     self.bdir, self.fakebin, self.root.parent):
            path.mkdir(parents=True, exist_ok=True)
        self.root = self.root.resolve()
        self.candidate = self.candidate.resolve()
        self.prefix = tmp_path / "uv-tools" / "freehand-ai"
        self.bin_dir = tmp_path / "uv-bin"
        self.install = self.local / "Programs" / "freehand-desktop"
        for path in (self.prefix, self.bin_dir, self.install):
            path.mkdir(parents=True, exist_ok=True)
        self.uv = tmp_path / "uv-tools" / "uv.exe"
        self.uv.write_bytes(b"synthetic uv")
        self.receipt = self.prefix / "uv-receipt.toml"
        self.receipt.write_text("initial receipt\n", encoding="utf-8")
        (self.bin_dir / "freehand.exe").write_bytes(b"initial launcher")
        self._write_bundle(self.install, "initial-install")

        # Native shim named pwsh.exe prevents PowerShell auto-loading or touching Task Scheduler.
        shutil.copyfile(shim_dir / PWSH_NAME, self.fakebin / PWSH_NAME)
        script = self.bdir / "fake_bridge.py"
        script.write_text(_FAKE_BRIDGE, encoding="utf-8")
        cfg = {
            "root": str(self.root), "profile": str(self.profile), "home": str(self.home),
            "prefix": str(self.prefix), "bin": str(self.bin_dir), "uv": str(self.uv),
            "install": str(self.install), "receipt": str(self.receipt), "web": {},
        }
        (self.bdir / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        self.state_lock = self.bdir / "state.lock"
        with filelock.hold(self.state_lock):
            self._save_state_unlocked({
                "tasks": {}, "app_running": False, "app_pid": 610001, "app_started": 1001,
                "daemon_running": False, "daemon_pid": os.getpid(), "daemon_started": 2001, "fail_phase": None,
            })

        for key in list(os.environ):
            if key.startswith(("FREEHAND_HARNESS_", "GIT_")) or key in ("FREEHAND_BIN", "FREEHAND_WEB_BUILD"):
                monkeypatch.delenv(key, raising=False)
        env_updates = {
            "USERPROFILE": str(self.profile), "HOME": str(self.profile), "LOCALAPPDATA": str(self.local),
            "APPDATA": str(self.roaming), "FREEHAND_HOME": str(self.home), "XDG_CONFIG_HOME": str(self.profile),
            "TEMP": str(self.temp), "TMP": str(self.temp),
            "PATH": str(self.fakebin) + os.pathsep + os.environ.get("PATH", ""),
            "FAKE_BRIDGE_SCRIPT": str(script), "FAKE_BRIDGE_PYTHON": str(Path(sys.executable).resolve()),
            "FAKE_BOUNDARY_DIR": str(self.bdir), "FAKE_ADMISSION_SRC": str(ROOT / "src"),
        }
        for key, value in env_updates.items():
            monkeypatch.setenv(key, value)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}

        # * Copy bytes rather than preserving read-only attributes on Windows Git objects.
        shutil.copytree(template.root, self.root, copy_function=shutil.copyfile)
        self.git(self.root, "worktree", "add", str(self.candidate), "integration/next")
        self.base, self.target, self.tree = template.base, template.target, template.tree
        self._start_service()

    def _write_bundle(self, directory: Path, tag: str) -> None:
        for rel in ("Freehand.exe", "resources/freehand/freehand.exe", "resources/app.asar"):
            target = directory / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(f"{tag}:{rel}\n".encode("utf-8"))
        rels = ("Freehand.exe", "resources/freehand/freehand.exe", "resources/app.asar")
        hashes = {rel: hashlib.sha256((directory / rel).read_bytes()).hexdigest() for rel in rels}
        (directory / "update-admission.json").write_text(json.dumps({"protocol": 1, **hashes}), encoding="utf-8")

    def git(self, cwd: Path, *args: str) -> str:
        return _git(self.env, cwd, *args)

    def _save_state_unlocked(self, state: dict) -> None:
        (self.bdir / "state.json").write_text(json.dumps(state), encoding="utf-8")

    def _read_state_unlocked(self) -> dict:
        return json.loads((self.bdir / "state.json").read_text(encoding="utf-8"))

    def read_state(self) -> dict:
        with filelock.hold(self.state_lock):
            return self._read_state_unlocked()

    def task_registered(self, request_id: str) -> bool:
        # * Keep the poll deadline in wait_until and expose any errors from reading the snapshot.
        with ExitStack() as stack:
            try:
                stack.enter_context(filelock.hold(self.state_lock, blocking=False))
            except BlockingIOError:
                return False
            return request_id in self._read_state_unlocked().get("tasks", {})

    def update_state(self, **changes) -> dict:
        with filelock.hold(self.state_lock):
            state = self._read_state_unlocked()
            state.update(changes)
            self._save_state_unlocked(state)
            return state

    def events(self, op: str | None = None) -> list[dict]:
        path = self.bdir / "events.jsonl"
        if not path.exists():
            return []
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [row for row in rows if op is None or row["op"] == op]

    def _start_service(self) -> None:
        rig = self
        self.service = {
            "busy": False, "warming": False, "settling": False, "session_busy": False,
            "shutdown_status": 200, "token": "synthetic-token-" + uuid.uuid4().hex,
            "build": "synthetic-build-1", "shutdowns": [], "keep_service_on_shutdown": False,
            "drop_shutdown_reply": False, "resume_bind_result": "bound", "resume_start_result": "started",
        }
        self.drop_resume_ack = 0
        self.resume_posts = []
        self.shutdown_hook = None

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def reply(self, status: int, payload: dict):
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                s = rig.service
                if self.path == "/api/ping":
                    self.reply(200, {
                        "pid": os.getpid(), "build": s["build"], "admission": 1,
                        "busy": s["busy"], "warming": s["warming"], "settling": s["settling"],
                    })
                elif self.path == "/api/state":
                    rows = [{"id": "synthetic-session", "busy": s["session_busy"]}] if s["session_busy"] else []
                    self.reply(200, {"sessions": rows, "pinned": [], "no_project": {"sessions": []}, "projects": []})
                else:
                    self.reply(404, {})

            def do_POST(self):
                if self.path in ("/api/update-resume/bind", "/api/update-resume/start"):
                    length = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(length) or b"{}")
                    self.handle_resume(self.path, body)
                    return
                if self.path != "/api/shutdown":
                    self.reply(404, {})
                    return
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                s = rig.service
                if rig.shutdown_hook is not None:
                    rig.shutdown_hook(s)
                s["shutdowns"].append({
                    "body": body, "head": rig.git(rig.root, "rev-parse", "HEAD"),
                    "gate_closed": update_admission.closed(), "token_header": self.headers.get("Authorization"),
                })
                status = s["shutdown_status"]
                if status == 200 and not s["keep_service_on_shutdown"]:
                    rig.update_state(daemon_running=False, service_shutdown=True)
                    if not s.get("keep_web_on_shutdown"):
                        (rig.home / "web.json").unlink(missing_ok=True)
                if status == 200 and s.get("drop_shutdown_reply"):
                    self.close_connection = True
                    return
                self.reply(status, {"ok": True} if status == 200 else {"code": "refused"})

            def handle_resume(self, path: str, body: dict) -> None:
                # * External Desktop service contract: fixed results, proof check and durable claim before start.
                if self.headers.get("Authorization") != "Bearer " + rig.service["token"]:
                    self.reply(401, {})
                    return
                status, payload = 200, {"result": "unavailable"}
                if path.endswith("/bind"):
                    payload = {"result": rig.service["resume_bind_result"]}
                    rig.resume_posts.append({"path": path, "body": body, "status": status, "payload": payload})
                    self.reply(status, payload)
                    return
                rid = body.get("id") if isinstance(body, dict) else None
                if (isinstance(body, dict) and set(body) == {"id", "challenge"} and isinstance(rid, str)
                        and update_resume.REQUEST_ID.fullmatch(rid)):
                    state_path = update_admission.directory() / rid / "state.json"
                    if state_path.is_file():
                        current = json.loads(state_path.read_text("utf-8"))
                        challenge = body["challenge"]
                        if (isinstance(challenge, str) and current.get("resume_status") == "ready"
                                and current.get("resume_proof") == update_resume.proof(current, challenge)):
                            result = rig.service["resume_start_result"]
                            if result == "started":
                                try:
                                    update_resume.claim(current, rig.home)
                                except update_resume.Unavailable:
                                    status, payload = 409, {"code": "stale"}
                                else:
                                    payload = {"result": "started"}
                            else:
                                payload = {"result": result}
                        else:
                            status, payload = 409, {"code": "unauthorized"}
                rig.resume_posts.append({"path": path, "body": body, "status": status, "payload": payload})
                if status == 200 and rig.drop_resume_ack > 0:
                    rig.drop_resume_ack -= 1
                    self.close_connection = True
                    return
                self.reply(status, payload)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True,
        )
        self.thread.start()
        port = self.httpd.server_address[1]
        token = self.service["token"]
        self.web = {
            "url": f"http://127.0.0.1:{port}/?token={token}", "token": token, "pid": os.getpid(),
            "build": self.service["build"], "version": __version__, "started": time.time(),
        }
        cfg = json.loads((self.bdir / "config.json").read_text(encoding="utf-8"))
        cfg["web"] = self.web
        (self.bdir / "config.json").write_text(json.dumps(cfg), encoding="utf-8")

    def set_service(self, *, daemon: bool, app: bool = False) -> None:
        self.update_state(daemon_running=daemon, app_running=app)
        web_path = self.home / "web.json"
        if daemon:
            web_path.write_text(json.dumps(self.web), encoding="utf-8")
        else:
            web_path.unlink(missing_ok=True)

    def set_web(self, web: dict) -> None:
        self.web = dict(web)
        cfg = json.loads((self.bdir / "config.json").read_text(encoding="utf-8"))
        cfg["web"] = self.web
        (self.bdir / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "web.json").write_text(json.dumps(self.web), encoding="utf-8")

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=10)


# * The lock polling module registers the same fixture under its own module node.
_TEMPLATE = pytest.StashKey[_GitTemplate]()


@pytest.fixture(scope="session")
def pwsh_shim(tmp_path_factory, request):
    if not WINDOWS:
        pytest.skip("Windows update worker")
    csc = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    if not csc.is_file():
        pytest.skip("Framework C# compiler unavailable")
    out = tmp_path_factory.mktemp("update-pwsh-shim")
    source = out / "PwshShim.cs"
    exe = out / PWSH_NAME
    source.write_text(_CSHARP_SHIM, encoding="ascii")
    result = subprocess.run(
        [str(csc), "/nologo", "/target:exe", f"/out:{exe}", str(source)],
        cwd=out, capture_output=True, text=True, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    stash = request.session.stash
    if _TEMPLATE not in stash:
        stash[_TEMPLATE] = _build_git_template(tmp_path_factory.mktemp("handoff-git"))
    return out, stash[_TEMPLATE]


@pytest.fixture()
def rig(tmp_path, monkeypatch, pwsh_shim):
    value = HandoffRig(tmp_path, monkeypatch, pwsh_shim)
    yield value
    value.close()


def _module_for(rig: HandoffRig, name: str = "worker_under_test", source_dir: Path | None = None):
    path = (source_dir or rig.root) / "tools/update_handoff.py"
    return _load_worker(path, f"{name}_{uuid.uuid4().hex}")


def _fields(text: str) -> dict[str, str]:
    result = {}
    for line in text.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            result[key] = value
    return result


def _stage_request(mod, rig: HandoffRig, host, status: str = "queued", phase: str = "handoff", clock=None,
                   *, legacy_pending: bool = False):
    request_id = uuid.uuid4().hex
    directory = mod.folder(request_id)
    directory.mkdir(parents=True, exist_ok=True)
    for name in mod.SNAPSHOT:
        dst = directory / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(mod.SOURCE / name, dst)
    pins = mod.release(rig.root, rig.target)
    active_clock = clock or mod.time
    now = active_clock.time()
    record = mod.save(
        {"id": request_id, "root": mod.digest(mod.identity(rig.root)), "binding": host.binding(), **pins},
        status=status, phase=phase, reason="", head=pins["base"], was_running=None,
        created=now, expires=None if status == "waiting" else now + mod.HANDSHAKE_SECONDS,
    )
    mod.atomic(mod.admission.directory() / "latest.json", {"id": request_id})
    if status == "queued":
        # * Staged workers need a stand-in for the foreground requester under queue.lock.
        def acknowledge_ready(seconds):
            if seconds >= 1.0:
                return
            with mod.queue():
                current = mod.read(rig.root, request_id, owner=True)
                if current["status"] == "ready":
                    expires = active_clock.time() + 1800 if legacy_pending else None
                    mod.save(current, status="waiting", phase="idle", expires=expires)
        active_clock.hooks.append(acknowledge_ready)
    return record


def _open_pulse(path: Path):
    """Open a delete-on-close pulse without setting delete-on-close on the tester's handle."""
    import _winapi
    import msvcrt

    handle = _winapi.CreateFile(str(path), 0xC0000000, 7, _winapi.NULL, 3, 0, _winapi.NULL)
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
    except BaseException:
        _winapi.CloseHandle(handle)
        raise
    return os.fdopen(fd, "r+b", buffering=0)


def _run_staged_worker(mod, rig: HandoffRig, request_id: str):
    host = _make_host(mod, rig)
    host.bridge = mod.folder(request_id) / "tools/update_handoff.ps1"
    return mod.run_worker(host, request_id)


def _desktop_pulse_responder(rig: HandoffRig, mode: dict | None = None):
    """Synchronous simulated renderer for in-process worker runs; returns hook and state."""
    mode = mode if mode is not None else {}
    state = {"seen_len": 0, "quits": 0, "quit_gate_closed": False}

    def respond():
        folder = update_admission.directory()
        for path in folder.glob("prepare-*"):
            try:
                with _open_pulse(path) as stream:
                    stream.seek(0)
                    data = stream.read(128)
                    if len(data) < state["seen_len"] or not data[: state["seen_len"]]:
                        state["seen_len"] = 0
                    new = data[state["seen_len"]:]
                    if not new:
                        continue
                    state["seen_len"] = len(data)
                    if new == b" quit":
                        state["quits"] += 1
                        state["quit_gate_closed"] = update_admission.closed()
                        rig.update_state(app_running=False)
                    elif new == b" check":
                        reply = mode.get("confirm_reply", b" ready")
                        if reply is None:
                            continue
                        stream.write(reply)
                        state["seen_len"] += len(reply)
                    else:
                        reply = mode.get("initial_reply", b" ready")
                        if reply is None:
                            continue
                        stream.write(reply)
                        state["seen_len"] += len(reply)
            except (FileNotFoundError, PermissionError):
                continue

    return respond, state


def _make_host(mod, rig: HandoffRig):
    return mod.Windows(rig.root)


# --- Group 1: real staged worker process, stop before FF, order and was_running ---


@pytest.mark.parametrize("was_running", [True, False])
def test_real_snapshot_worker_success_order_pins_and_restart_policy(rig: HandoffRig, was_running: bool):
    mod = _module_for(rig, "enqueue_entry")
    mod.time = FakeClock()
    rig.set_service(daemon=True, app=was_running)
    pythonw = Path(sys.executable).resolve().with_name("pythonw.exe")

    # Request through the real staged-free CLI script and real release/binding checks.
    req_proc = subprocess.Popen(
        [str(pythonw), "-ISB", str(rig.root / "tools/update_handoff.py"), "request-update",
         "--target", rig.target, "--reviewed"],
        cwd=str(rig.root), env=rig.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    worker_proc = None
    stop_pulse = threading.Event()
    pulse_state = {}

    def pulse_loop():
        seen_len = 0
        while not stop_pulse.is_set():
            for path in update_admission.directory().glob("prepare-*"):
                try:
                    with _open_pulse(path) as stream:
                        stream.seek(0)
                        data = stream.read(128)
                        if len(data) < seen_len:
                            seen_len = 0
                        new = data[seen_len:]
                        if not new:
                            continue
                        seen_len = len(data)
                        if new == b" quit":
                            pulse_state["quit_gate"] = update_admission.closed()
                            rig.update_state(app_running=False)
                        elif new in (b" check",):
                            stream.write(b" ready")
                            seen_len += 6
                        else:
                            stream.write(b" ready")
                            seen_len += 6
                except (FileNotFoundError, PermissionError):
                    continue
            stop_pulse.wait(0.01)

    pulse_thread = threading.Thread(target=pulse_loop, daemon=True)
    pulse_thread.start()
    try:
        wait_until(
            lambda: (mod.admission.directory() / "latest.json").is_file() or req_proc.poll() is not None,
            timeout=20, what="staged request",
        )
        assert (mod.admission.directory() / "latest.json").is_file(), (
            "request-update exited before staging", req_proc.communicate(timeout=5),
        )
        latest = json.loads((mod.admission.directory() / "latest.json").read_text(encoding="utf-8"))["id"]
        wait_until(
            lambda: rig.task_registered(latest), timeout=15, what="scheduler registration",
        )
        snapshot = mod.admission.directory() / latest
        assert (snapshot / "tools/update_handoff.py").is_file()
        assert (snapshot / "tools/update_handoff.ps1").is_file()

        worker_proc = subprocess.Popen(
            [str(pythonw), "-ISB", str(snapshot / "tools/update_handoff.py"), "worker", "--id", latest],
            cwd=str(rig.root), env=rig.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        req_out, req_err = req_proc.communicate(timeout=40)
        assert req_proc.returncode == 0, (req_out, req_err)
        req_fields = _fields(req_out)
        assert req_fields["ID"] == latest and req_fields["STATUS"] == "waiting"
        assert "RESUME_STATUS" not in req_fields and rig.resume_posts == []
        work_out, work_err = worker_proc.communicate(timeout=60)
        assert worker_proc.returncode == 0, (
            work_out, work_err, (snapshot / "state.json").read_text(encoding="utf-8"), rig.events(),
        )
    finally:
        stop_pulse.set()
        pulse_thread.join(timeout=5)
        if worker_proc and worker_proc.poll() is None:
            worker_proc.kill()
            worker_proc.wait(timeout=10)
        if req_proc.poll() is None:
            req_proc.kill()
            req_proc.wait(timeout=10)
        else:
            req_proc.communicate()

    # Independent git and receipt oracle.
    record = json.loads((mod.admission.directory() / latest / "state.json").read_text(encoding="utf-8"))
    assert record["status"] == "succeeded" and record["phase"] == "done"
    assert "resume" not in record and "resume_status" not in record
    assert record["base"] == rig.base and record["target"] == rig.target and record["tree"] == rig.tree
    assert record["was_running"] is was_running and record["head"] == rig.target
    assert rig.git(rig.root, "rev-parse", "HEAD") == rig.target
    assert rig.git(rig.root, "rev-parse", "HEAD^{tree}") == rig.tree
    assert rig.git(rig.root, "symbolic-ref", "HEAD") == "refs/heads/dev"
    assert rig.git(rig.root, "status", "--porcelain=v1", "--untracked-files=all") == ""

    # Stop and shutdown happened at base under exclusive admission before any build saw target HEAD.
    assert len(rig.service["shutdowns"]) == 1
    shutdown = rig.service["shutdowns"][0]
    assert shutdown["head"] == rig.base and shutdown["gate_closed"] is True
    assert shutdown["body"] == {"update_pid": os.getpid(), "build": rig.service["build"]}

    ops = [row["op"] for row in rig.events() if row["op"] in {"build", "sync", "install", "restart"}]
    expected_ops = ["build", "sync", "install", "restart"] if was_running else ["build", "sync", "install"]
    assert ops == expected_ops
    for row in rig.events():
        if row["op"] in {"build", "sync", "install"}:
            assert row["head"] == rig.target and row["gate_closed"] is True and row.get("phase_ok") is True
        if row["op"] == "restart":
            assert row["head"] == rig.target and row["gate_closed"] is False
            assert rig.install.joinpath("update-admission.json").is_file()

    state = rig.read_state()
    assert state["tasks"] == {}, "one-shot task removed at worker startup"
    assert state["app_running"] is was_running
    assert (rig.home / "web.json").exists() is was_running
    assert not update_admission.closed(), "exclusive gate released after success"
    if was_running:
        assert pulse_state.get("quit_gate") is True
        assert not list(update_admission.directory().glob("prepare-*")), "temporary pulse cleaned up"


# --- Group 2: busy / lease / contention safety and pin vetoes ---


@pytest.mark.parametrize(
    "block_kind,expected_reason,promote_after_release",
    [
        ("busy", "busy", False), ("warming", "warming", False), ("settling", "settling", False),
        ("session_row", "session", False), ("lease", "session", False), ("reader", "in-use", True),
    ],
)
def test_worker_never_interrupts_active_work_and_retries_after_release(
    rig: HandoffRig, block_kind: str, expected_reason: str, promote_after_release: bool,
):
    mod = _module_for(rig, "busy_worker")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=False)
    record = _stage_request(mod, rig, host)
    lease_ctx = None

    if block_kind in ("busy", "warming", "settling"):
        rig.service["busy" if block_kind == "busy" else block_kind] = True
    elif block_kind == "session_row":
        rig.service["session_busy"] = True
    elif block_kind == "lease":
        session_dir = rig.home / "sessions" / "synthetic-lease"
        session_dir.mkdir(parents=True)
        lease_ctx = filelock.hold(filelock.session_lock_path(session_dir))
        lease_ctx.__enter__()
    elif block_kind == "reader":
        lease_ctx = update_admission.reader()
        lease_ctx.__enter__()

    released = []

    def release_once(seconds):
        if released or seconds < 1.0:
            return
        current = mod.read(rig.root, record["id"], owner=True)
        assert current["status"] == "waiting" and current["reason"] == expected_reason
        assert current["head"] == rig.base and rig.service["shutdowns"] == []
        released.append(True)
        if promote_after_release:
            if block_kind in ("busy", "warming", "settling"):
                rig.service[block_kind] = False
            elif block_kind == "session_row":
                rig.service["session_busy"] = False
            elif lease_ctx is not None:
                lease_ctx.__exit__(None, None, None)
        else:
            # Withdraw through the real cancellation transaction once safety was observed.
            mod.inspect_request(host, record["id"], cancel=True)

    clock.hooks.append(release_once)
    try:
        result = _run_staged_worker(mod, rig, record["id"])
    finally:
        if not released and lease_ctx is not None:
            lease_ctx.__exit__(None, None, None)

    assert released, f"{expected_reason} must trigger retry rather than immediate promotion"
    if promote_after_release:
        assert result["status"] == "succeeded" and result["target"] == rig.target
        assert result["was_running"] is False
        assert rig.git(rig.root, "rev-parse", "HEAD") == rig.target
        assert len(rig.service["shutdowns"]) == 1 and rig.service["shutdowns"][0]["head"] == rig.base
    else:
        assert result["status"] == "cancelled"
        assert rig.git(rig.root, "rev-parse", "HEAD") == rig.base
        assert rig.service["shutdowns"] == [] and not rig.events("build")
        assert not update_admission.closed()


@pytest.mark.parametrize(
    "block_kind,expected_reason,cancel_at_retry",
    [
        ("settling", "settling", False),
        ("busy", "busy", False),
        ("warming", "warming", False),
        ("session_busy", "session", False),
        ("service_changed", "service-changed", False),
        ("settling", "settling", True),
        ("service_changed", "service-changed", True),
    ],
)
def test_post_confirm_reprobe_keeps_request_waiting_and_recovers_or_cancels(
    rig: HandoffRig, block_kind: str, expected_reason: str, cancel_at_retry: bool,
):
    mod = _module_for(rig, "confirm_reprobe")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=True)
    original_web = dict(rig.web)
    record = _stage_request(mod, rig, host)

    respond, pulse_state = _desktop_pulse_responder(rig)
    tracker = {"injected": False, "boundary_seen": False}

    def set_condition():
        if block_kind == "service_changed":
            new_build = rig.service["build"] + "-replaced"
            rig.service["build"] = new_build
            rig.set_web({**rig.web, "build": new_build})
        else:
            rig.service[block_kind] = True

    def clear_condition():
        if block_kind == "service_changed":
            rig.service["build"] = original_web["build"]
            rig.set_web(original_web)
        else:
            rig.service[block_kind] = False

    def drive(seconds):
        before_len = pulse_state["seen_len"]
        respond()
        delta = pulse_state["seen_len"] - before_len
        # * The renderer just wrote " ready" for " check"; try_update re-probes immediately after wake.
        if not tracker["injected"] and before_len > 0 and delta == len(b" check") + len(b" ready"):
            tracker["injected"] = True
            set_condition()
            return
        if tracker["injected"] and not tracker["boundary_seen"] and seconds >= 1.0:
            tracker["boundary_seen"] = True
            state_file = mod.folder(record["id"]) / "state.json"
            current = json.loads(state_file.read_text(encoding="utf-8"))
            assert current["status"] == "waiting" and current["reason"] == expected_reason
            assert current["head"] == rig.base and rig.git(rig.root, "rev-parse", "HEAD") == rig.base
            assert rig.service["shutdowns"] == []
            assert not update_admission.closed()
            assert list(update_admission.directory().glob("prepare-*")) == []
            if cancel_at_retry:
                # * A waiting request refused after Desktop confirm must remain cancellable.
                cancelled = mod.inspect_request(host, record["id"], cancel=True)
                assert cancelled["status"] == "cancelled"
            else:
                clear_condition()

    clock.hooks.append(drive)
    result = _run_staged_worker(mod, rig, record["id"])

    assert tracker["injected"] and tracker["boundary_seen"]
    assert not update_admission.closed()
    assert list(update_admission.directory().glob("prepare-*")) == []
    if cancel_at_retry:
        assert result["status"] == "cancelled"
        assert rig.git(rig.root, "rev-parse", "HEAD") == rig.base
        assert rig.service["shutdowns"] == [] and not rig.events("build")
        return

    assert result["status"] == "succeeded" and result["phase"] == "done"
    assert result["was_running"] is True
    assert result["head"] == rig.target and rig.git(rig.root, "rev-parse", "HEAD") == rig.target
    assert len(rig.service["shutdowns"]) == 1 and rig.service["shutdowns"][0]["gate_closed"] is True


@pytest.mark.parametrize("activity", ["settling", "busy", "warming", "session_busy"])
def test_stop_probe_ignores_activity_after_applying_until_atomic_shutdown(rig: HandoffRig, activity: str):
    mod = _module_for(rig, "stop_activity_clears")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=True)
    record = _stage_request(mod, rig, host)
    host.bridge = mod.folder(record["id"]) / "tools/update_handoff.ps1"

    real_processes = host.processes
    flipped = []

    def processes_boundary():
        state_file = mod.folder(record["id"]) / "state.json"
        if state_file.is_file() and not flipped:
            current = json.loads(state_file.read_text(encoding="utf-8"))
            if current["status"] == "applying":
                flipped.append(True)
                rig.service[activity] = True
        return real_processes()

    host.processes = processes_boundary

    def clear_activity_at_shutdown(s):
        # * Activity cleared before /api/shutdown: the real server's shutdown gate sees an idle service.
        for key in ("settling", "busy", "warming", "session_busy"):
            s[key] = False

    rig.shutdown_hook = clear_activity_at_shutdown
    respond, _pulse_state = _desktop_pulse_responder(rig)
    clock.hooks.append(lambda _seconds: respond())

    result = mod.run_worker(host, record["id"])

    assert flipped
    assert result["status"] == "succeeded" and result["was_running"] is True
    assert result["head"] == rig.target and rig.git(rig.root, "rev-parse", "HEAD") == rig.target
    assert len(rig.service["shutdowns"]) == 1 and rig.service["shutdowns"][0]["gate_closed"] is True
    assert not update_admission.closed()


@pytest.mark.parametrize("activity", ["settling", "session_busy"])
def test_stop_persists_activity_into_shutdown_409_atomic_gate(rig: HandoffRig, activity: str):
    mod = _module_for(rig, "stop_activity_409")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=True)
    record = _stage_request(mod, rig, host)
    host.bridge = mod.folder(record["id"]) / "tools/update_handoff.ps1"

    real_processes = host.processes
    flipped = []

    def processes_boundary():
        state_file = mod.folder(record["id"]) / "state.json"
        if state_file.is_file() and not flipped:
            current = json.loads(state_file.read_text(encoding="utf-8"))
            if current["status"] == "applying":
                flipped.append(True)
                rig.service[activity] = True
        return real_processes()

    host.processes = processes_boundary

    def refuse_shutdown_409(s):
        # * Matches real drain_for_update(): activity still set at /api/shutdown returns HTTP 409.
        s["shutdown_status"] = 409

    rig.shutdown_hook = refuse_shutdown_409
    respond, _pulse_state = _desktop_pulse_responder(rig)
    clock.hooks.append(lambda _seconds: respond())

    result = mod.run_worker(host, record["id"])

    assert flipped
    assert result["status"] == "failed" and result["phase"] == "stop"
    assert result["reason"] == "service-refused" and result["reason"] != activity
    assert result["was_running"] is True
    assert len(rig.service["shutdowns"]) == 1
    assert result["head"] == rig.base and rig.git(rig.root, "rev-parse", "HEAD") == rig.base
    assert not rig.events("build") and not update_admission.closed()


@pytest.mark.parametrize("identity_change", ["build", "state_pid"])
def test_stop_probe_still_enforces_identity_after_applying(rig: HandoffRig, identity_change: str):
    mod = _module_for(rig, "stop_identity_guard")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=True)
    record = _stage_request(mod, rig, host)
    host.bridge = mod.folder(record["id"]) / "tools/update_handoff.ps1"

    real_processes = host.processes
    flipped = []

    def processes_boundary():
        state_file = mod.folder(record["id"]) / "state.json"
        if state_file.is_file() and not flipped:
            current = json.loads(state_file.read_text(encoding="utf-8"))
            if current["status"] == "applying":
                flipped.append(True)
                rig.service["settling"] = True
                rig.service["busy"] = True
                if identity_change == "build":
                    new_build = rig.service["build"] + "-replaced"
                    rig.service["build"] = new_build
                    rig.set_web({**rig.web, "build": new_build})
                else:
                    rig.set_web({**rig.web, "pid": os.getpid() + 1})
        return real_processes()

    host.processes = processes_boundary
    respond, _pulse_state = _desktop_pulse_responder(rig)
    clock.hooks.append(lambda _seconds: respond())

    result = mod.run_worker(host, record["id"])

    assert flipped
    assert result["status"] == "failed" and result["phase"] == "stop"
    assert result["reason"] in {"service-changed", "unbound-service"}
    assert rig.service["shutdowns"] == [] and not rig.events("build")
    assert result["head"] == rig.base and rig.git(rig.root, "rev-parse", "HEAD") == rig.base
    assert not update_admission.closed()


@pytest.mark.parametrize("mutation", ["dirty_primary", "dirty_candidate", "moved_candidate", "wrong_branch"])
def test_pin_and_cleanliness_vetoes_prevent_stop_and_ff(rig: HandoffRig, mutation: str):
    mod = _module_for(rig, "pins_worker")
    mod.time = FakeClock()
    host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=False)
    record = _stage_request(mod, rig, host)

    if mutation == "dirty_primary":
        (rig.root / "untracked-local-file.txt").write_text("local work", encoding="utf-8")
    elif mutation == "dirty_candidate":
        (rig.candidate / "candidate-untracked.txt").write_text("candidate work", encoding="utf-8")
    elif mutation == "moved_candidate":
        (rig.candidate / "moved.txt").write_text("moved branch", encoding="utf-8")
        rig.git(rig.candidate, "add", "moved.txt")
        rig.git(rig.candidate, "commit", "-m", "moved")
    elif mutation == "wrong_branch":
        rig.git(rig.root, "checkout", "-b", "other-branch")

    result = _run_staged_worker(mod, rig, record["id"])
    assert result["status"] == "failed"
    assert result["reason"] in {"dirty-checkout", "candidate-changed", "wrong-branch"}
    expected_head = rig.git(rig.root, "rev-parse", "HEAD")
    assert rig.service["shutdowns"] == []
    assert not rig.events("build") and not rig.events("install")
    assert result["head"] == expected_head
    assert not update_admission.closed(), "gate released after pin veto"


@pytest.mark.parametrize("bad_target_kind", ["branch_name", "short_sha", "non_descendant", "same_as_base"])
def test_request_update_rejects_unpinned_or_invalid_release_without_scheduling(rig: HandoffRig, bad_target_kind: str):
    mod = _module_for(rig, "request_entry")
    mod.time = FakeClock()
    if bad_target_kind == "branch_name":
        target = "integration/next"
    elif bad_target_kind == "short_sha":
        target = rig.target[:12]
    elif bad_target_kind == "non_descendant":
        tree = rig.git(rig.candidate, "rev-parse", "HEAD^{tree}")
        target = rig.git(rig.root, "commit-tree", tree, "-m", "unrelated root")
    else:
        # Build a clean checkout of integration/next at base by renaming the old branch and creating a fresh
        # branch ref: no reset, force or update-ref can mask dirty-state or worktree protection defects.
        target = rig.base
        rig.git(rig.candidate, "branch", "-m", "integration/next", "parked-reviewed-target")
        rig.git(rig.candidate, "checkout", "-b", "integration/next", rig.base)
        assert rig.git(rig.candidate, "symbolic-ref", "HEAD") == "refs/heads/integration/next"
        assert rig.git(rig.candidate, "rev-parse", "HEAD") == target

    rc = mod.main(["request-update", "--target", target, "--reviewed"])
    assert rc == 1
    assert not rig.events("register"), "invalid release never registers a task"
    assert rig.git(rig.root, "rev-parse", "HEAD") == rig.base
    assert rig.git(rig.candidate, "status", "--porcelain=v1") == ""
    if bad_target_kind == "same_as_base":
        assert rig.git(rig.candidate, "rev-parse", "HEAD") == target


# --- Group 7: single-flight, cancel/expiry, worker death, partial failure and retry ---


def test_single_flight_concurrent_requests_schedule_only_one(rig: HandoffRig):
    mod = _module_for(rig, "single_flight")
    host = _make_host(mod, rig)
    real_task = host.task
    first_registered = threading.Event()
    second_done = threading.Event()
    calls = []

    def task_boundary(operation: str, request_id: str) -> None:
        calls.append((operation, request_id))
        if operation == "register":
            real_task(operation, request_id)
            first_registered.set()
            # Hold the first enqueue after task registration until the overlapping request has been refused.
            second_done.wait(timeout=15)

    host.task = task_boundary  # External Task Scheduler boundary wrapper; business logic untouched.
    outcomes: list = []

    def first_enqueue():
        try:
            outcomes.append(("ok", mod.enqueue(host, rig.target)))
        except mod.Refused as exc:
            outcomes.append(("err", type(exc).__name__, str(exc)))

    t1 = threading.Thread(target=first_enqueue)
    t1.start()
    assert first_registered.wait(timeout=15)
    second_error = None
    try:
        with pytest.raises(mod.Refused) as caught:
            mod.enqueue(host, rig.target)
        second_error = str(caught.value)
    finally:
        second_done.set()
    latest = mod.latest()
    assert latest is not None
    mod.inspect_request(host, latest, cancel=True)
    t1.join(timeout=20)
    assert not t1.is_alive()

    assert second_error == "already-requested"
    assert sum(1 for op, _ in calls if op == "register") == 1
    assert len(list(mod.admission.directory().glob("*/state.json"))) == 1
    assert len(outcomes) == 1 and outcomes[0][0] == "ok" and outcomes[0][1]["id"] == latest
    assert outcomes[0][1]["status"] == "cancelled"


def test_single_flight_enqueue_wins_handshake_then_second_refused(rig: HandoffRig):
    mod = _module_for(rig, "single_flight_handshake")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    request_box = {}

    def drive_handshake():
        wait_until(lambda: len(rig.events("register")) == 1, timeout=15, what="register call")
        latest = mod.latest()
        if latest:
            request_box["id"] = latest
            worker = threading.Thread(target=mod.run_worker, args=(host, latest), daemon=True)
            worker.start()
            request_box["worker"] = worker

    driver = threading.Thread(target=drive_handshake)
    driver.start()
    try:
        first = mod.enqueue(host, rig.target)
    finally:
        driver.join(timeout=15)
    assert first["status"] == "waiting"
    request_id = request_box["id"]
    with pytest.raises(mod.Refused) as caught:
        mod.enqueue(host, rig.target)
    assert str(caught.value) == "already-requested"
    assert len(rig.events("register")) == 1

    cancelled = mod.inspect_request(host, request_id, cancel=True)
    assert cancelled["status"] == "cancelled"
    request_box["worker"].join(timeout=10)
    assert not request_box["worker"].is_alive()
    assert mod.run_worker(host, request_id)["status"] == "cancelled"


def test_cancel_is_idempotent_and_closed_during_applying(rig: HandoffRig, capsys):
    mod = _module_for(rig, "cancel_worker")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=False)
    record = _stage_request(mod, rig, host)

    with filelock.hold(mod.folder(record["id"]) / "worker.lock"):
        assert mod.main(["cancel-update", "--id", record["id"]]) == 0
        assert _fields(capsys.readouterr().out)["STATUS"] == "cancelled"
    assert mod.main(["cancel-update", "--id", record["id"]]) == 0
    assert _fields(capsys.readouterr().out)["STATUS"] == "cancelled"
    assert mod.main(["cancel-update", "--id", record["id"]]) == 0
    assert _fields(capsys.readouterr().out)["STATUS"] == "cancelled"
    assert _run_staged_worker(mod, rig, record["id"])["status"] == "cancelled"
    assert rig.git(rig.root, "rev-parse", "HEAD") == rig.base
    assert rig.service["shutdowns"] == [] and not rig.events("install")

    applying = _stage_request(mod, rig, host, status="applying", phase="build")
    with filelock.hold(mod.folder(applying["id"]) / "worker.lock"):
        assert mod.main(["cancel-update", "--id", applying["id"]]) == 1
        assert _fields(capsys.readouterr().out)["REASON"] == "too-late"
        assert mod.read(rig.root, applying["id"], owner=True)["status"] == "applying"


def test_cancel_during_desktop_ack_releases_pause_and_prevents_ff(rig: HandoffRig):
    mod = _module_for(rig, "cancel_ack_worker")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=True)
    record = _stage_request(mod, rig, host)
    respond, pulse_state = _desktop_pulse_responder(rig)
    cancels = []

    def cancel_on_first_wait(seconds):
        respond()
        if not cancels and seconds == 0.1 and pulse_state["seen_len"] > 0:
            current = mod.read(rig.root, record["id"], owner=True)
            if current["phase"] == "idle":
                cancels.append(mod.inspect_request(host, record["id"], cancel=True))

    clock.hooks.append(cancel_on_first_wait)
    result = _run_staged_worker(mod, rig, record["id"])
    assert cancels and result["status"] == "cancelled"
    assert rig.service["shutdowns"] == []
    assert rig.git(rig.root, "rev-parse", "HEAD") == rig.base
    assert not list(update_admission.directory().glob("prepare-*"))
    assert rig.read_state()["app_running"] is True, "cancelled Desktop remains open and enabled"


@pytest.mark.parametrize("status", ["ready", "waiting"])
def test_expired_handshake_and_pending_request_allow_fresh_request(rig: HandoffRig, status: str):
    mod = _module_for(rig, "expiry_worker")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    rig.set_service(daemon=True if status == "waiting" else False, app=False)
    record = _stage_request(mod, rig, host, legacy_pending=status == "waiting")
    if status == "ready":
        # * Ready is still pre-acknowledgement and bounded by its 60-second handshake deadline.
        record["status"] = "ready"
        record["phase"] = "handoff"
        record["expires"] = clock.time() - 1
        mod.save(record)
        expired = mod.inspect_request(host, record["id"])
        assert expired["status"] == "expired" and expired["reason"] == "deadline"
    else:
        rig.service["busy"] = True

        def advance_past_deadline(seconds):
            if seconds >= 1.0 and clock.time() <= record["expires"]:
                with mod.queue():
                    current = mod.read(rig.root, record["id"], owner=True)
                clock.wall = current["expires"] + 1

        clock.hooks.append(advance_past_deadline)
        expired = _run_staged_worker(mod, rig, record["id"])
        assert expired["status"] == "expired" and expired["reason"] == "deadline"

    assert rig.git(rig.root, "rev-parse", "HEAD") == rig.base
    assert rig.service["shutdowns"] == []
    # * Short handshake sleeps do not advance wall time, so deliver cancellation on the first wait.
    fresh_id = None

    def cancel_on_first_wait(_seconds):
        nonlocal fresh_id
        try:
            assert fresh_id is None
            with mod.queue():
                fresh_id = mod.latest()
                assert fresh_id and fresh_id != record["id"]
                assert fresh_id in rig.read_state()["tasks"]
                rec = mod.read(rig.root, fresh_id, owner=True)
                assert rec["status"] == "queued"
                mod.save(rec, status="cancelled", reason="operator")
        except Exception as exc:
            # * enqueue converts ordinary exceptions into a failed handoff, masking the original error.
            pytest.fail(f"Fresh request cancellation failed: {exc!r}")

    clock.hooks[:] = [cancel_on_first_wait]
    fresh = mod.enqueue(host, rig.target)
    assert fresh["id"] == fresh_id and fresh["status"] == "cancelled"
    assert fresh["reason"] == "operator"


def test_dead_worker_applying_becomes_interrupted_with_actual_head_and_no_lockout(rig: HandoffRig):
    mod = _module_for(rig, "dead_worker")
    mod.time = FakeClock()
    host = _make_host(mod, rig)
    rig.set_service(daemon=False, app=False)
    record = _stage_request(mod, rig, host, status="applying", phase="ff")
    record["head"] = rig.base  # Stale pre-FF checkpoint before worker died.
    mod.save(record)

    # Real process holds worker.lock and is killed; OS lock release is the oracle of death.
    script = rig.bdir / "lock_holder.py"
    script.write_text(
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from pathlib import Path\n"
        "from freehand.runtime import filelock\n"
        "with filelock.hold(Path(sys.argv[2]) / 'worker.lock'):\n"
        "    print('held', flush=True)\n"
        "    sys.stdin.buffer.read(1)\n",
        encoding="utf-8",
    )
    holder = subprocess.Popen(
        [sys.executable, "-I", str(script), str(ROOT / "src"), str(mod.folder(record["id"]))],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        holder.kill()
        holder.communicate(timeout=10)
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=10)

    # Advance real dev to the approved target while no worker is alive (partial promotion aftermath).
    rig.git(rig.root, "merge", "--ff-only", rig.target)
    assert rig.git(rig.root, "rev-parse", "HEAD") == rig.target

    status = mod.inspect_request(host, record["id"])
    assert status["status"] == "interrupted" and status["reason"] == "worker-exited"
    assert status["head"] == rig.target, "status refresh records actual HEAD, not stale pre-FF checkpoint"
    assert not update_admission.closed(), "dead worker holds no exclusive admission lock"
    # Repeating the same promotion is impossible because base == target now; a new target C can be requested.
    (rig.candidate / "next-release.txt").write_text("next release\n", encoding="utf-8")
    rig.git(rig.candidate, "add", "next-release.txt")
    rig.git(rig.candidate, "commit", "-m", "next target")
    next_target = rig.git(rig.candidate, "rev-parse", "HEAD")
    pins = mod.release(rig.root, next_target)
    assert pins["base"] == rig.target and pins["target"] == next_target


@pytest.mark.parametrize(
    "fail_phase,expect_ff", [("shutdown", False), ("build", True), ("sync", True), ("install", True)],
)
def test_partial_failure_records_head_keeps_no_secrets_and_releases_admission(
    rig: HandoffRig, fail_phase: str, expect_ff: bool,
):
    mod = _module_for(rig, "failure_worker")
    mod.time = FakeClock()
    host = _make_host(mod, rig)
    secret_marker = "SYNTHETIC-SECRET-TOKEN-9f8e7d"
    rig.service["token"] = "token-" + secret_marker
    port = rig.httpd.server_address[1]
    rig.web["token"] = rig.service["token"]
    rig.web["url"] = f"http://127.0.0.1:{port}/?token={rig.service['token']}"
    cfg = json.loads((rig.bdir / "config.json").read_text(encoding="utf-8"))
    cfg["web"] = rig.web
    (rig.bdir / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    rig.set_service(daemon=True, app=False)
    os.environ["FAKE_FAIL_SECRET"] = secret_marker

    if fail_phase == "shutdown":
        rig.service["shutdown_status"] = 409
    else:
        rig.update_state(fail_phase=fail_phase)

    record = _stage_request(mod, rig, host)
    try:
        result = _run_staged_worker(mod, rig, record["id"])
    finally:
        os.environ.pop("FAKE_FAIL_SECRET", None)

    assert result["status"] == "failed"
    expected_head = rig.target if expect_ff else rig.base
    assert result["head"] == expected_head and result["head"] != "unknown"
    assert rig.git(rig.root, "rev-parse", "HEAD") == expected_head
    if expect_ff:
        assert rig.git(rig.root, "rev-parse", "HEAD^{tree}") == rig.tree
        assert result["phase"] == fail_phase
    # Fixed reason codes only; bearer token, URL and raw child stderr never cross into state.json.
    raw_state = (mod.folder(record["id"]) / "state.json").read_text(encoding="utf-8")
    assert secret_marker not in raw_state and rig.service["token"] not in raw_state
    assert "://" not in result["reason"]
    assert not update_admission.closed()
    # No automatic rollback, reset or cleanup of the checkout happened after partial failure.
    assert rig.git(rig.root, "status", "--porcelain=v1") == ""


def test_in_process_real_retry_after_refused_shutdown(rig: HandoffRig):
    mod = _module_for(rig, "real_retry_worker")
    mod.time = FakeClock()
    host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=False)
    rig.service["shutdown_status"] = 409
    first = _stage_request(mod, rig, host)
    failed = _run_staged_worker(mod, rig, first["id"])
    assert failed["status"] == "failed" and failed["reason"] == "service-refused"

    rig.service["shutdown_status"] = 200
    result_box = []

    def run_first_retry():
        result_box.append(mod.enqueue(host, rig.target))

    t = threading.Thread(target=run_first_retry)
    t.start()
    try:
        wait_until(lambda: len(rig.events("register")) >= 1, timeout=15, what="second register")
        new_id = mod.latest()
        assert new_id and new_id != first["id"]
        worker_result = _run_staged_worker(mod, rig, new_id)
        t.join(timeout=20)
    finally:
        if t.is_alive():
            t.join(timeout=5)
    assert result_box and result_box[0]["id"] == new_id and result_box[0]["status"] in {"waiting", "succeeded"}
    assert worker_result["status"] == "succeeded"
    assert rig.git(rig.root, "rev-parse", "HEAD") == rig.target
    assert not update_admission.closed()

def test_restart_failure_after_install_leaves_gate_open_and_target_head(rig: HandoffRig):
    mod = _module_for(rig, "restart_failure_worker")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=True)
    rig.update_state(fail_restart=True)
    record = _stage_request(mod, rig, host)
    respond, pulse_state = _desktop_pulse_responder(rig)
    clock.hooks.append(lambda _seconds: respond())

    result = _run_staged_worker(mod, rig, record["id"])
    assert result["status"] == "failed" and result["reason"] == "restart-failed"
    assert result["phase"] == "restart" and result["was_running"] is True
    assert result["head"] == rig.target and rig.git(rig.root, "rev-parse", "HEAD") == rig.target
    assert rig.git(rig.root, "rev-parse", "HEAD^{tree}") == rig.tree
    assert len(rig.events("restart")) == 1, "no blind restart retry or rollback"
    assert pulse_state["quits"] == 1
    assert not update_admission.closed(), "admission already released before Desktop restart"

def test_install_copy_hash_mismatch_blocks_restart_and_records_target_head(rig: HandoffRig):
    mod = _module_for(rig, "copy_mismatch_worker")
    mod.time = FakeClock()
    rig.set_service(daemon=False, app=False)
    rig.update_state(corrupt_install=True)
    _stage_request(mod, rig, _make_host(mod, rig))

    result = _run_staged_worker(mod, rig, mod.latest())
    assert result["status"] == "failed" and result["reason"] == "installation-changed"
    assert result["phase"] == "install" and result["head"] == rig.target
    assert rig.git(rig.root, "rev-parse", "HEAD") == rig.target
    assert not rig.events("restart")
    assert not update_admission.closed()



# --- AutoResume continuation by the real worker (external Desktop and process boundaries simulated) ---


REVISION_FIXTURE = {"state": "c" * 64, "journal": 7, "transcript": "d" * 64}


def _start_posts(rig: HandoffRig) -> list[dict]:
    return [row for row in rig.resume_posts if row["path"].endswith("/start")]


def _origin_for(rig: HandoffRig) -> dict:
    state = rig.read_state()
    return {
        "app": [state["app_pid"], state["app_started"]],
        "daemon": [state["daemon_pid"], state["daemon_started"]],
        "build": update_resume.digest(rig.web["build"]),
        "version": rig.web["version"],
    }


def _make_turn_source(rig: HandoffRig) -> tuple[str, str, Path]:
    sid = uuid.uuid4().hex
    session_dir = rig.home / "sessions" / sid
    session_dir.mkdir(parents=True)
    (session_dir / "session.json").write_text(
        json.dumps({"id": sid, "interactive": True, "cwd": str(rig.root)}), encoding="utf-8",
    )
    cursor = f"{uuid.uuid4().hex}:{uuid.uuid4().hex}"
    return sid, cursor, session_dir


def _stage_resume_request(mod, rig: HandoffRig, host, clock: FakeClock | None = None,
                          status: str = "queued", with_revision: bool = True) -> dict:
    sid, cursor, _session_dir = _make_turn_source(rig)
    record = _stage_request(mod, rig, host, status=status, clock=clock)
    record.update(
        resume={
            "version": 1, "session": sid, "cursor": cursor,
            "origin": _origin_for(rig),
        },
        resume_status="pending", resume_reason="",
    )
    record["resume_binding"] = update_resume.binding(record, rig.home)
    record["resume_proof"] = update_resume.proof(record, uuid.uuid4().hex)
    if with_revision:
        record["resume_revision"] = dict(REVISION_FIXTURE)
    return mod.save(record)


def _commit_candidate(rig: HandoffRig, label: str) -> None:
    marker = rig.candidate / f"moved-{label}.txt"
    marker.write_text("candidate moved after approval\n", encoding="utf-8")
    rig.git(rig.candidate, "add", marker.name)
    rig.git(rig.candidate, "commit", "-m", f"candidate moved {label}")


def _run_worker_with_pulse(mod, rig: HandoffRig, record_id: str, clock: FakeClock,
                           mode: dict | None = None) -> dict:
    respond, _state = _desktop_pulse_responder(rig, mode)
    clock.hooks.append(lambda _seconds: respond())
    return _run_staged_worker(mod, rig, record_id)


def test_auto_resume_real_cli_and_staged_worker_continue_once_on_new_service(rig: HandoffRig):
    sid, cursor, _session_dir = _make_turn_source(rig)
    rig.set_service(daemon=True, app=True)
    rig.update_state(emit_launch_ticks=True)
    origin = _origin_for(rig)
    pythonw = Path(sys.executable).resolve().with_name("pythonw.exe")
    env = {**rig.env, "FREEHAND_SESSION": str(_session_dir), "FREEHAND_UPDATE_TURN": cursor}

    req_proc = subprocess.Popen(
        [str(pythonw), "-ISB", str(rig.root / "tools/update_handoff.py"), "request-update",
         "--target", rig.target, "--reviewed", "--auto-resume"],
        cwd=str(rig.root), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    worker_proc = None
    stop_pulse = threading.Event()
    confirmed = threading.Event()
    pulse_state: dict = {}

    def pulse_loop():
        seen_len = 0
        while not stop_pulse.is_set():
            for path in update_admission.directory().glob("prepare-*"):
                try:
                    with _open_pulse(path) as stream:
                        stream.seek(0)
                        data = stream.read(128)
                        if len(data) < seen_len or not data[:seen_len]:
                            seen_len = 0
                        new = data[seen_len:]
                        if not new:
                            continue
                        if seen_len == 0 and not confirmed.is_set():
                            # * Only the real receipt confirmation API publishes the completed turn's revision.
                            latest_path = update_admission.directory() / "latest.json"
                            req_id = json.loads(latest_path.read_text("utf-8"))["id"]
                            state_file = update_admission.directory() / req_id / "state.json"
                            current = json.loads(state_file.read_text("utf-8"))
                            update_resume.confirm(current, REVISION_FIXTURE)
                            if "resume_revision" not in json.loads(state_file.read_text("utf-8")):
                                continue
                            confirmed.set()
                        seen_len = len(data)
                        if new == b" quit":
                            pulse_state["quit_gate"] = update_admission.closed()
                            rig.update_state(app_running=False)
                        else:
                            stream.write(b" ready")
                            seen_len += 6
                except (FileNotFoundError, PermissionError, OSError):
                    continue
            stop_pulse.wait(0.01)

    pulse_thread = threading.Thread(target=pulse_loop, daemon=True)
    pulse_thread.start()
    try:
        wait_until(
            lambda: (update_admission.directory() / "latest.json").is_file() or req_proc.poll() is not None,
            timeout=20, what="auto-resume request staging",
        )
        assert (update_admission.directory() / "latest.json").is_file(), req_proc.communicate(timeout=5)
        latest = json.loads((update_admission.directory() / "latest.json").read_text("utf-8"))["id"]
        wait_until(lambda: rig.task_registered(latest), timeout=15, what="worker task registration")
        snapshot = update_admission.directory() / latest
        worker_proc = subprocess.Popen(
            [str(pythonw), "-ISB", str(snapshot / "tools/update_handoff.py"), "worker", "--id", latest],
            cwd=str(rig.root), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        req_out, req_err = req_proc.communicate(timeout=40)
        assert req_proc.returncode == 0, (req_out, req_err)
        req_fields = _fields(req_out)
        assert req_fields["ID"] == latest and req_fields["STATUS"] == "waiting"
        assert req_fields["RESUME_STATUS"] == "pending"
        work_out, work_err = worker_proc.communicate(timeout=60)
        assert worker_proc.returncode == 0, (work_out, work_err, (snapshot / "state.json").read_text("utf-8"))
    finally:
        stop_pulse.set()
        pulse_thread.join(timeout=5)
        if worker_proc and worker_proc.poll() is None:
            worker_proc.kill()
            worker_proc.wait(timeout=10)
        if req_proc.poll() is None:
            req_proc.kill()
            req_proc.wait(timeout=10)
        else:
            req_proc.communicate()

    assert confirmed.is_set() and pulse_state.get("quit_gate") is True
    record = json.loads((update_admission.directory() / latest / "state.json").read_text(encoding="utf-8"))
    assert record["status"] == "succeeded" and record["phase"] == "done" and record["was_running"] is True
    assert record["resume_status"] == "started" and record["resume_reason"] == ""
    assert record["resume"]["session"] == sid and record["resume"]["cursor"] == cursor
    assert record["resume"]["origin"] == origin
    assert rig.git(rig.root, "rev-parse", "HEAD") == rig.target

    bind_posts = [row for row in rig.resume_posts if row["path"].endswith("/bind")]
    starts = _start_posts(rig)
    assert len(bind_posts) == 1 and bind_posts[0]["payload"] == {"result": "bound"}
    assert len(starts) == 1 and starts[0]["status"] == 200 and starts[0]["payload"] == {"result": "started"}
    assert starts[0]["body"]["id"] == latest and len(starts[0]["body"]["challenge"]) == 32

    destination = record["resume_destination"]
    final_state = rig.read_state()
    assert destination["app"] == [final_state["app_pid"], final_state["app_started"]]
    assert destination["daemon"] == [final_state["daemon_pid"], final_state["daemon_started"]]
    assert destination["app"] != origin["app"] and destination["daemon"] != origin["daemon"]
    assert destination["version"] == __version__ and len(rig.events("restart")) == 1


@pytest.mark.parametrize("case", ["shutdown_409", "candidate_moved"])
def test_resume_notifies_still_running_confirmed_a_after_refused_or_blocked_stop(rig: HandoffRig, case: str):
    mod = _module_for(rig, f"resume_a_{case}")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=True)
    if case == "shutdown_409":
        rig.service["shutdown_status"] = 409
        record = _stage_resume_request(mod, rig, host, clock=clock)
    else:
        record = _stage_resume_request(mod, rig, host, clock=clock, with_revision=False)
        moved = []

        def confirm_and_move(_seconds):
            if moved or clock.mono < 1000.2:
                return
            current = mod.read(rig.root, record["id"], owner=True)
            if current["status"] != "waiting":
                return
            update_resume.confirm(current, REVISION_FIXTURE)
            _commit_candidate(rig, case)
            moved.append(True)

        clock.hooks.append(confirm_and_move)

    origin = _origin_for(rig)
    result = _run_worker_with_pulse(mod, rig, record["id"], clock)

    assert result["status"] == "failed" and result["resume_status"] == "started"
    expected_phase = "stop" if case == "shutdown_409" else "idle"
    expected_reason = "service-refused" if case == "shutdown_409" else "candidate-changed"
    assert result["phase"] == expected_phase and result["reason"] == expected_reason
    assert result["head"] == rig.base and rig.git(rig.root, "rev-parse", "HEAD") == rig.base
    assert not rig.events("build") and not rig.events("restart")
    starts = _start_posts(rig)
    assert len(starts) == 1 and starts[0]["payload"] == {"result": "started"}
    assert result["resume_destination"]["app"] == origin["app"]
    assert result["resume_destination"]["daemon"] == origin["daemon"]
    assert rig.read_state()["app_running"] is True
    if case == "shutdown_409":
        assert len(rig.service["shutdowns"]) == 1 and rig.read_state()["daemon_running"] is True
    else:
        assert moved and rig.service["shutdowns"] == [] and result["was_running"] is None


def test_resume_lost_shutdown_ack_is_ambiguous_and_never_notifies(rig: HandoffRig):
    mod = _module_for(rig, "resume_lost_shutdown")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=True)
    rig.service["drop_shutdown_reply"] = True
    record = _stage_resume_request(mod, rig, host, clock=clock)

    result = _run_worker_with_pulse(mod, rig, record["id"], clock)
    assert result["status"] == "failed" and result["phase"] == "stop"
    assert result["resume_status"] == "skipped" and result["resume_reason"] == "shutdown-uncertain"
    assert _start_posts(rig) == [] and len(rig.service["shutdowns"]) == 1
    assert not rig.events("restart") and not rig.events("build")
    assert rig.git(rig.root, "rev-parse", "HEAD") == rig.base
    assert not update_admission.closed()


@pytest.mark.parametrize(
    "case,mode,expected_reason",
    [
        ("unsaved", {"initial_reply": b" unsaved"}, "desktop-unsaved"),
        ("no_ack", {"initial_reply": None}, "desktop-timeout"),
    ],
)
def test_resume_without_current_editor_ack_skips_notice(rig: HandoffRig, case: str, mode: dict, expected_reason: str):
    mod = _module_for(rig, f"resume_editor_{case}")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=True)
    record = _stage_resume_request(mod, rig, host, clock=clock)

    result = _run_worker_with_pulse(mod, rig, record["id"], clock, mode=mode)
    assert result["status"] == "failed" and result["reason"] == expected_reason and result["phase"] == "idle"
    assert result["resume_status"] == "skipped" and result["resume_reason"] == "editor-unconfirmed"
    assert _start_posts(rig) == [] and rig.service["shutdowns"] == [] and not rig.events("restart")
    assert rig.read_state()["app_running"] is True
    assert rig.git(rig.root, "rev-parse", "HEAD") == rig.base


@pytest.mark.parametrize("intruder_calls,expected_resume,expected_reason", [
    (1, "started", None),
    (99, "skipped", "desktop-changed"),
])
def test_resume_pre_ff_reopens_stopped_desktop_at_most_once_only_when_idle(
    rig: HandoffRig, intruder_calls: int, expected_resume: str, expected_reason: str | None,
):
    mod = _module_for(rig, f"resume_reopen_{intruder_calls}")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=True)
    rig.update_state(pre_ff_intruder=True, pre_ff_intruder_calls=intruder_calls, emit_launch_ticks=True)
    origin = _origin_for(rig)
    record = _stage_resume_request(mod, rig, host, clock=clock)

    result = _run_worker_with_pulse(mod, rig, record["id"], clock)
    assert result["status"] == "failed" and result["phase"] == "pre-ff" and result["reason"] == "process-changed"
    assert result["resume_status"] == expected_resume and result["head"] == rig.base
    assert rig.git(rig.root, "rev-parse", "HEAD") == rig.base
    starts = _start_posts(rig)
    restarts = rig.events("restart")
    if expected_resume == "started":
        assert expected_reason is None and result["resume_reason"] == ""
        assert len(restarts) == 1 and len(starts) == 1
        new_pid = rig.read_state()["app_pid"]
        assert result["resume_destination"]["app"][0] == new_pid != origin["app"][0]
    else:
        assert expected_reason is not None and result["resume_reason"] == expected_reason
        assert restarts == [] and starts == []
    assert not update_admission.closed()


@pytest.mark.parametrize("fail_phase", ["build", "sync", "install"])
def test_resume_never_starts_turn_after_partial_ff_build_or_install(rig: HandoffRig, fail_phase: str):
    mod = _module_for(rig, f"resume_partial_{fail_phase}")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=True)
    rig.update_state(fail_phase=fail_phase, emit_launch_ticks=True)
    record = _stage_resume_request(mod, rig, host, clock=clock)

    result = _run_worker_with_pulse(mod, rig, record["id"], clock)
    assert result["status"] == "failed" and result["phase"] == fail_phase
    assert result["resume_status"] == "skipped" and result["resume_reason"] == "partial-install"
    assert _start_posts(rig) == [] and rig.events("restart") == []
    assert result["head"] == rig.target and rig.git(rig.root, "rev-parse", "HEAD") == rig.target
    assert rig.git(rig.root, "status", "--porcelain=v1") == ""
    assert not update_admission.closed()


def test_resume_restart_verification_failure_uses_confirmed_launched_pid_once(rig: HandoffRig):
    mod = _module_for(rig, "resume_restart_verify")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=True)
    rig.update_state(emit_launch_ticks=True, defer_web_on_restart=True, heal_web_after_failure=True)
    origin = _origin_for(rig)
    record = _stage_resume_request(mod, rig, host, clock=clock)

    result = _run_worker_with_pulse(mod, rig, record["id"], clock)
    assert result["status"] == "failed" and result["phase"] == "restart" and result["reason"] == "restart-timeout"
    assert result["head"] == rig.target and result["resume_status"] == "started"
    assert len(rig.events("restart")) == 1, "recovery must never dispatch a second Desktop launch"
    starts = _start_posts(rig)
    assert len(starts) == 1 and starts[0]["payload"] == {"result": "started"}
    final_state = rig.read_state()
    assert result["resume_destination"]["app"] == [final_state["app_pid"], final_state["app_started"]]
    assert result["resume_destination"]["app"] != origin["app"]


@pytest.mark.parametrize("kind", ["missing", "mismatch"])
def test_resume_launch_ticks_missing_or_mismatched_skips_turn_without_second_launch(rig: HandoffRig, kind: str):
    mod = _module_for(rig, f"resume_ticks_{kind}")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=True)
    rig.update_state(
        emit_launch_ticks=True, omit_launch_ticks=(kind == "missing"),
        launch_ticks_override=(999999 if kind == "mismatch" else None),
    )
    record = _stage_resume_request(mod, rig, host, clock=clock)

    result = _run_worker_with_pulse(mod, rig, record["id"], clock)
    assert result["status"] == "succeeded" and result["phase"] == "done"
    assert result["resume_status"] == "skipped" and result["resume_reason"] == "launch-unconfirmed"
    assert _start_posts(rig) == [] and len(rig.events("restart")) == 1
    assert result["head"] == rig.target and rig.git(rig.root, "rev-parse", "HEAD") == rig.target


@pytest.mark.parametrize("case", ["rejected_queued", "cancelled", "expired", "interrupted_via_status"])
def test_resume_dead_or_unaccepted_requests_never_start_turn(rig: HandoffRig, case: str, capsys):
    mod = _module_for(rig, f"resume_dead_{case}")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=True)
    if case == "expired":
        record = _stage_resume_request(mod, rig, host, clock=clock, status="waiting")
        record = mod.save(record, expires=clock.time() - 1)
    else:
        record = _stage_resume_request(mod, rig, host, clock=clock)
    rid = record["id"]

    if case == "rejected_queued":
        _commit_candidate(rig, case)
        result = _run_staged_worker(mod, rig, rid)
        assert result["status"] == "failed" and result["resume_status"] == "skipped"
        assert result["resume_reason"] == "update-failed"
    elif case == "cancelled":
        assert mod.inspect_request(host, rid, cancel=True)["status"] == "cancelled"
        result = _run_staged_worker(mod, rig, rid)
        assert result["status"] == "cancelled" and result["resume_reason"] == "update-cancelled"
        assert result["resume_status"] == "skipped"
    elif case == "expired":
        result = _run_staged_worker(mod, rig, rid)
        assert result["status"] == "expired" and result["resume_reason"] == "update-expired"
        assert result["resume_status"] == "skipped"
    else:
        mod.save(record, status="waiting", phase="idle")
        assert mod.main(["update-status", "--id", rid]) == 0
        fields = _fields(capsys.readouterr().out)
        assert fields["STATUS"] == "interrupted" and fields["RESUME_STATUS"] == "skipped"
        result = _run_staged_worker(mod, rig, rid)
        assert result["status"] == "interrupted" and result["resume_status"] == "skipped"

    assert _start_posts(rig) == [] and rig.service["shutdowns"] == [] and not rig.events("restart")
    assert rig.git(rig.root, "rev-parse", "HEAD") == rig.base


def test_update_status_marks_abandoned_pending_resume_skipped_when_worker_dead(rig: HandoffRig, capsys):
    mod = _module_for(rig, "resume_dead_status")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=True)
    record = _stage_resume_request(mod, rig, host, clock=clock)
    mod.save(record, status="failed", phase="pre-ff", head=rig.base)

    assert mod.main(["update-status", "--id", record["id"]]) == 0
    fields = _fields(capsys.readouterr().out)
    assert fields["STATUS"] == "failed" and fields["RESUME_STATUS"] == "skipped"
    assert fields["RESUME_REASON"] == "worker-exited"
    assert mod.run_worker(host, record["id"])["resume_status"] == "skipped"
    assert _start_posts(rig) == [] and rig.service["shutdowns"] == []


@pytest.mark.parametrize("delivery,expected_state,expected_reason", [
    ("lost_ack", "claimed", "unconfirmed"),
    ("busy", "skipped", "busy"),
])
def test_resume_delivery_failure_or_lost_ack_never_repeats_post_and_update_outcome_stands(
    rig: HandoffRig, delivery: str, expected_state: str, expected_reason: str, capsys,
):
    mod = _module_for(rig, f"resume_once_{delivery}")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=True)
    rig.update_state(emit_launch_ticks=True)
    if delivery == "lost_ack":
        rig.drop_resume_ack = 1
    else:
        rig.service["resume_start_result"] = "busy"
    record = _stage_resume_request(mod, rig, host, clock=clock)
    rid = record["id"]

    result = _run_worker_with_pulse(mod, rig, record["id"], clock)
    assert result["status"] == "succeeded" and result["head"] == rig.target
    assert result["resume_status"] == expected_state and result["resume_reason"] == expected_reason
    assert len(_start_posts(rig)) == 1 and len(rig.events("restart")) == 1

    # * Status inspection, cancellation refusal and a repeated worker run must never replay a consumed request.
    assert mod.main(["update-status", "--id", rid]) == 0
    assert _fields(capsys.readouterr().out)["RESUME_STATUS"] == expected_state
    assert mod.inspect_request(host, rid)["resume_status"] == expected_state
    with pytest.raises(mod.Refused):
        mod.inspect_request(host, rid, cancel=True)
    repeated = _run_staged_worker(mod, rig, rid)
    assert repeated["status"] == "succeeded" and repeated["resume_status"] == expected_state
    assert len(_start_posts(rig)) == 1 and len(rig.events("restart")) == 1
    assert rig.git(rig.root, "rev-parse", "HEAD") == rig.target


def test_request_update_auto_resume_bind_refusal_never_schedules(rig: HandoffRig, monkeypatch, capsys):
    mod = _module_for(rig, "auto_resume_bind_refuse")
    mod.time = FakeClock()
    rig.set_service(daemon=True, app=True)
    rig.service["resume_bind_result"] = "draft"
    _sid, cursor, session_dir = _make_turn_source(rig)
    monkeypatch.setenv("FREEHAND_SESSION", str(session_dir))
    monkeypatch.setenv("FREEHAND_UPDATE_TURN", cursor)

    rc = mod.main(["request-update", "--target", rig.target, "--reviewed", "--auto-resume"])
    fields = _fields(capsys.readouterr().out)
    assert rc == 1 and fields["STATUS"] == "failed" and fields["REASON"] == "resume-draft"
    assert fields["RESUME_STATUS"] == "skipped"
    assert rig.events("register") == [] and rig.read_state()["tasks"] == {}
    assert _start_posts(rig) == []
    assert len([r for r in rig.resume_posts if r["path"].endswith("/bind")]) == 1


@pytest.mark.parametrize("source_case", ["outside_sessions", "no_cursor"])
def test_request_update_auto_resume_refuses_non_desktop_turn_source(rig: HandoffRig, monkeypatch, source_case, capsys):
    mod = _module_for(rig, f"auto_resume_src_{source_case}")
    mod.time = FakeClock()
    rig.set_service(daemon=True, app=True)
    sid, cursor, session_dir = _make_turn_source(rig)
    if source_case == "outside_sessions":
        outside = rig.home / "not-sessions" / sid
        outside.mkdir(parents=True)
        (outside / "session.json").write_text(json.dumps({"id": sid, "interactive": True}), encoding="utf-8")
        monkeypatch.setenv("FREEHAND_SESSION", str(outside))
    else:
        monkeypatch.setenv("FREEHAND_SESSION", str(session_dir))
    if source_case != "no_cursor":
        monkeypatch.setenv("FREEHAND_UPDATE_TURN", cursor)
    else:
        monkeypatch.delenv("FREEHAND_UPDATE_TURN", raising=False)

    assert mod.main(["request-update", "--target", rig.target, "--reviewed", "--auto-resume"]) == 1
    fields = _fields(capsys.readouterr().out)
    assert fields["STATUS"] == "failed" and fields["REASON"] == "desktop-turn-required"
    assert rig.resume_posts == [] and rig.events("register") == [] and rig.read_state()["tasks"] == {}


# --- Stop boundary: Electron children outliving the app, process-changed and timeout (Group stop) ---


def _worker_app_row(rig: HandoffRig) -> dict:
    state = rig.read_state()
    return {"role": "app", "pid": state["app_pid"], "started": state["app_started"]}


def _worker_child_rows() -> list[dict]:
    return [
        {"role": "child", "pid": 770001, "started": 7001},
        {"role": "child", "pid": 770002, "started": 7002},
    ]


def _pre_build_process_snapshots(rig: HandoffRig) -> list[list[dict]]:
    events = rig.events()
    build_indexes = [i for i, e in enumerate(events) if e["op"] == "build"]
    boundary = build_indexes[0] if build_indexes else len(events)
    return [
        e["process_rows"] for e in events[:boundary]
        if e["op"] == "processes" and "process_rows" in e
    ]


@pytest.mark.parametrize("app_in_remaining", [False, True], ids=["app_gone", "app_present"])
def test_stop_waits_for_exiting_children_when_app_exits_before_snapshot(rig: HandoffRig, app_in_remaining):
    mod = _module_for(rig, "stop_children_wait")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=True)
    record = _stage_request(mod, rig, host, clock=clock)

    app_row = _worker_app_row(rig)
    child1, child2 = _worker_child_rows()
    if app_in_remaining:
        script = {
            "1": {"rows": [app_row, child1, child2]},
            "2": {"rows": [app_row, child1, child2]},
            "3": {"rows": [child1, child2]},
            "4": {"rows": [child1]},
        }
    else:
        script = {
            "1": {"rows": [child1, child2], "state": {"app_running": False}},
            "2": {"rows": [child1, child2]},
            "3": {"rows": [child1]},
        }
    rig.update_state(post_shutdown_rows=script)
    respond, pulse_state = _desktop_pulse_responder(rig)
    clock.hooks.append(lambda _seconds: respond())

    result = _run_staged_worker(mod, rig, record["id"])

    assert result["status"] == "succeeded" and result["phase"] == "done"
    assert result["head"] == rig.target and rig.git(rig.root, "rev-parse", "HEAD") == rig.target
    assert len(rig.events("restart")) == 1 and len(rig.events("build")) == 1
    assert pulse_state["quits"] == int(app_in_remaining)
    assert pulse_state["quit_gate_closed"] == app_in_remaining

    snapshots = _pre_build_process_snapshots(rig)
    child_snapshots = [rows for rows in snapshots if any(r["role"] == "child" for r in rows)]
    child_only_snapshots = [rows for rows in snapshots if rows and all(r["role"] == "child" for r in rows)]
    assert len(child_snapshots) >= 3, f"children must be observed in remaining + >=2 closing polls: {snapshots}"
    assert len(child_only_snapshots) >= 2, f"app must be gone while children still closing: {snapshots}"
    assert snapshots[-1] == [], "build must not start while child processes remain"


@pytest.mark.parametrize(
    "case",
    ["other_in_remaining_with_app", "unexpected_app_pid_in_remaining", "intruder_during_child_wait"],
)
def test_stop_rejects_unexpected_process_after_shutdown(rig: HandoffRig, case):
    mod = _module_for(rig, "stop_process_changed")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=True)
    record = _stage_request(mod, rig, host, clock=clock)

    app_row = _worker_app_row(rig)
    child1, _ = _worker_child_rows()
    other_row = {"role": "other", "pid": 880001, "started": 8001}
    if case == "other_in_remaining_with_app":
        script = {
            "0": {"rows": [app_row]},
            "*": {"rows": [app_row, other_row]},
        }
    elif case == "unexpected_app_pid_in_remaining":
        rogue_app = {"role": "app", "pid": app_row["pid"] + 99, "started": 8002}
        script = {"1": {"rows": [rogue_app], "state": {"app_running": False}}}
    else:
        script = {
            "1": {"rows": [child1], "state": {"app_running": False}},
            "2": {"rows": [child1]},
            "3": {"rows": [child1, other_row]},
        }
    rig.update_state(post_shutdown_rows=script)
    respond, pulse_state = _desktop_pulse_responder(rig)
    retained_streams = []

    def tracked_respond():
        respond()
        if not retained_streams:
            paths = list(update_admission.directory().glob("prepare-*"))
            if paths:
                try:
                    retained_streams.append(_open_pulse(paths[0]))
                except (FileNotFoundError, PermissionError):
                    pass

    clock.hooks.append(lambda _seconds: tracked_respond())
    final_pulse_bytes = b""
    try:
        result = _run_staged_worker(mod, rig, record["id"])
        assert retained_streams, "worker must create a pulse file observed by the renderer"
        retained_streams[0].seek(0)
        final_pulse_bytes = retained_streams[0].read()
    finally:
        for stream in retained_streams:
            stream.close()
        assert list(update_admission.directory().glob("prepare-*")) == []

    assert final_pulse_bytes, "retained pulse handle must expose the IPC exchange"
    assert result["status"] == "failed"
    assert result["phase"] == "stop" and result["reason"] == "process-changed"
    assert pulse_state["quits"] == 0, "process-changed must be rejected before sending quit"
    assert b" quit" not in final_pulse_bytes, "process-changed must not write quit to the pulse file"
    assert not rig.events("build") and not rig.events("restart")
    assert result["head"] == rig.base and rig.git(rig.root, "rev-parse", "HEAD") == rig.base
    assert not update_admission.closed()


def test_stop_times_out_when_children_never_exit(rig: HandoffRig):
    mod = _module_for(rig, "stop_children_timeout")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=True)
    record = _stage_request(mod, rig, host, clock=clock)

    app_row = _worker_app_row(rig)
    child1, _ = _worker_child_rows()
    rig.update_state(post_shutdown_rows={
        "0": {"rows": [app_row]},
        "1": {"rows": [child1], "state": {"app_running": False}},
        "*": {"rows": [child1]},
    })
    respond, pulse_state = _desktop_pulse_responder(rig)
    clock.hooks.append(lambda _seconds: respond())

    stop_mono = []

    def on_shutdown(_service):
        stop_mono.append(clock.mono)

    rig.shutdown_hook = on_shutdown
    sleep_calls = []
    real_sleep = clock.sleep

    def recording_sleep(seconds):
        if rig.service["shutdowns"]:
            sleep_calls.append(seconds)
        real_sleep(seconds)

    clock.sleep = recording_sleep
    result = _run_staged_worker(mod, rig, record["id"])

    assert result["status"] == "failed"
    assert result["phase"] == "stop" and result["reason"] == "stop-timeout"
    assert pulse_state["quits"] == 0
    snapshots = _pre_build_process_snapshots(rig)
    assert snapshots and snapshots[0] == [app_row]
    assert len(snapshots) >= 2 and all(rows == [child1] for rows in snapshots[1:])
    assert stop_mono and clock.mono - stop_mono[0] >= mod.STOP_SECONDS
    assert sleep_calls and all(s == 0.5 for s in sleep_calls)
    assert len(sleep_calls) <= int(mod.STOP_SECONDS / 0.5) + 1
    assert not rig.events("build") and not rig.events("restart")
    assert result["head"] == rig.base and rig.git(rig.root, "rev-parse", "HEAD") == rig.base
    assert not update_admission.closed()


def test_stop_rejects_stale_web_json_after_processes_exit(rig: HandoffRig):
    mod = _module_for(rig, "stop_web_json_incomplete")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=True)
    rig.service["keep_web_on_shutdown"] = True
    record = _stage_request(mod, rig, host, clock=clock)

    respond, pulse_state = _desktop_pulse_responder(rig)
    clock.hooks.append(lambda _seconds: respond())
    result = _run_staged_worker(mod, rig, record["id"])

    assert result["status"] == "failed"
    assert result["phase"] == "stop" and result["reason"] == "shutdown-incomplete"
    assert pulse_state["quits"] == 1
    assert (rig.home / "web.json").exists()
    assert not rig.events("build") and not rig.events("restart")
    assert result["head"] == rig.base and rig.git(rig.root, "rev-parse", "HEAD") == rig.base
    assert not update_admission.closed()


@pytest.mark.parametrize("branch", ["cancel", "release"])
def test_real_cli_unlimited_wait_survives_clock_jumps_and_cancel_or_promote(rig: HandoffRig, capsys, branch: str):
    """Real request-update ACK yields explicit null expiry that neither wall bound nor 1800s ends."""
    mod = _module_for(rig, f"unlimited_wait_{branch}")
    mod.time = FakeClock()
    owner_host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=False)
    rig.service["session_busy"] = True
    fg_out: dict = {}
    rid_box: list[str] = []

    def run_foreground() -> None:
        try:
            fg_out["rc"] = mod.main(["request-update", "--target", rig.target, "--reviewed"])
        except BaseException as exc:
            fg_out["error"] = exc

    foreground = threading.Thread(target=run_foreground, daemon=True)
    foreground.start()
    worker_clock = FakeClock()
    worker_errors: list[BaseException] = []
    worker_box: dict = {}
    worker_thread: threading.Thread | None = None
    slot_lock = threading.Lock()
    step_ready = threading.Event()
    slot: dict = {"target": None, "phase": 0, "result": None}
    rid = None

    try:
        def registered_or_done() -> bool:
            if not foreground.is_alive():
                return True
            if not rid_box:
                with mod.queue():
                    found = mod.latest()
                if found is not None:
                    rid_box.append(found)
            return bool(rid_box) and rig.task_registered(rid_box[0])

        wait_until(registered_or_done, timeout=20, what="scheduler registration")
        assert "error" not in fg_out and rid_box, fg_out
        rid = rid_box[0]
        assert rig.task_registered(rid), "foreground exited before scheduler registration"

        staged_mod = _module_for(rig, f"staged_wait_{branch}", source_dir=mod.folder(rid))
        staged_mod.time = worker_clock
        staged_host = _make_host(staged_mod, rig)
        staged_host.bridge = staged_mod.folder(rid) / "tools/update_handoff.ps1"

        def on_worker_sleep(seconds: float) -> None:
            # * Busy polls sleep POLL_SECONDS (>= 1s); the ready handshake loop sleeps 0.2s.
            if seconds < 1.0:
                return
            capture = False
            with slot_lock:
                if slot["target"] is not None and slot["phase"] == 0:
                    # * Arm the target wall and let one full real busy iteration run at it.
                    worker_clock.wall = slot["target"]
                    slot["phase"] = 1
                elif slot["phase"] == 1:
                    # * Claim once so later polls never overwrite the published snapshot.
                    slot["phase"] = 2
                    capture = True
            if not capture:
                return
            # * Never hold slot_lock across queue(); FakeClock advanced wall by POLL_SECONDS again.
            with staged_mod.queue():
                current = staged_mod.read(rig.root, rid, owner=True)
            snapshot = (worker_clock.wall, current["status"], current["reason"])
            with slot_lock:
                slot["result"] = snapshot
                slot["phase"] = 3
                step_ready.set()

        worker_clock.hooks.append(on_worker_sleep)

        def run_worker_thread() -> None:
            try:
                worker_box["result"] = staged_mod.run_worker(staged_host, rid)
            except BaseException as exc:
                worker_errors.append(exc)

        worker_thread = threading.Thread(target=run_worker_thread, daemon=True)
        worker_thread.start()
        foreground.join(timeout=30)
        assert not foreground.is_alive() and "error" not in fg_out, fg_out
        req_fields = _fields(capsys.readouterr().out)
        assert fg_out["rc"] == 0 and req_fields.get("ID") == rid
        assert req_fields["STATUS"] == "waiting" and req_fields["PHASE"] == "idle"
        assert req_fields["BASE"] == rig.base and req_fields["TARGET"] == rig.target
        assert "EXPIRES" not in req_fields

        with mod.queue():
            acked = mod.read(rig.root, rid, owner=True)
        assert acked["status"] == "waiting" and acked["phase"] == "idle"
        assert "expires" in acked and acked["expires"] is None
        created = acked["created"]

        # * Each wall jump must hold through a real read at the new wall; 1800 and pre-created edges included.
        for target_wall in (created + 1800.0, created + 3600.0, created - 3600.0, created + 5400.0):
            with slot_lock:
                slot["result"] = None
                slot["target"] = target_wall
                slot["phase"] = 0
                step_ready.clear()
            wait_until(
                lambda: step_ready.is_set() or bool(worker_errors) or not worker_thread.is_alive(),
                timeout=20,
                what=f"busy poll after wall jump to {target_wall}",
            )
            assert not worker_errors and worker_thread.is_alive(), (worker_errors, worker_box.get("result"))
            with slot_lock:
                snapshot = slot["result"]
            assert snapshot is not None
            wall, status, reason = snapshot
            assert target_wall <= wall <= target_wall + mod.POLL_SECONDS
            assert status == "waiting" and reason == "session"

        if branch == "cancel":
            first = mod.inspect_request(owner_host, rid, cancel=True)
            second = mod.inspect_request(owner_host, rid, cancel=True)
            assert (first["status"], first["reason"]) == ("cancelled", "operator")
            assert (second["status"], second["reason"]) == ("cancelled", "operator")
        else:
            rig.service["session_busy"] = False

        worker_thread.join(timeout=60)
        assert not worker_thread.is_alive() and not worker_errors and "result" in worker_box
        result = worker_box["result"]
        assert result["id"] == rid and rig.git(rig.root, "rev-parse", "HEAD") == result["head"]
        assert not update_admission.closed()
        if branch == "cancel":
            assert result["status"] == "cancelled" and result["reason"] == "operator" and result["head"] == rig.base
            assert rig.service["session_busy"] is True and rig.read_state()["daemon_running"] is True
            assert rig.service["shutdowns"] == [] and not rig.events("build")
        else:
            assert result["status"] == "succeeded" and result["phase"] == "done"
            assert result["head"] == rig.target and result["target"] == rig.target
            assert rig.git(rig.root, "rev-parse", "HEAD") == rig.target
            assert len(rig.service["shutdowns"]) == 1 and len(rig.events("build")) == 1
            assert not (update_admission.directory() / "generation.pending").exists()
    finally:
        if foreground.is_alive() or (worker_thread is not None and worker_thread.is_alive()):
            try:
                mod.inspect_request(owner_host, rid, cancel=True)
            except (mod.Refused, OSError):
                # * Best-effort cleanup only; normal-path outcomes are asserted above.
                pass
        foreground.join(timeout=15)
        if worker_thread is not None:
            worker_thread.join(timeout=15)


@pytest.mark.parametrize("case", ["confirmed", "wall_jumps_unconfirmed", "legacy_numeric_expiry"])
def test_failed_idle_resume_delayed_confirmation_and_deadlines(rig: HandoffRig, case: str):
    """Failed-idle notice survives null expires via real revision API and keeps monotonic 10s and legacy bounds."""
    mod = _module_for(rig, f"idle_confirm_{case}")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    rig.set_service(daemon=True, app=True)
    record = _stage_resume_request(mod, rig, host, clock=clock, with_revision=False)
    rid = record["id"]
    origin = _origin_for(rig)
    respond, pulse_state = _desktop_pulse_responder(rig)
    ctrl = {
        "moved": False, "failed_start_mono": None, "last_sleep": None,
        "legacy_exp": None, "confirmed": False, "wall_dir": 1, "walls": set(),
    }

    def drive(seconds: float) -> None:
        respond()
        with mod.queue():
            current = mod.read(rig.root, rid, owner=True)
            if current["status"] == "waiting" and case == "legacy_numeric_expiry" and ctrl["legacy_exp"] is None:
                legacy_exp = current["created"] + 1800
                mod.save(current, expires=legacy_exp)
                ctrl["legacy_exp"] = legacy_exp
        if current["status"] == "waiting":
            if pulse_state["seen_len"] > 0 and not ctrl["moved"]:
                _commit_candidate(rig, case)
                ctrl["moved"] = True
            return
        if current["status"] != "failed" or current["phase"] != "idle":
            return
        if ctrl["failed_start_mono"] is None:
            # * FakeClock.sleep advanced mono by seconds before invoking this first failed/idle poll hook.
            ctrl["failed_start_mono"] = clock.mono - seconds
        ctrl["last_sleep"] = seconds
        elapsed = clock.mono - ctrl["failed_start_mono"]
        if elapsed > 60.0:
            # * Fail on virtual monotonic overrun directly rather than trusting the loop deadline to exit.
            pytest.fail("failed/idle confirmation wait exceeded 60s of virtual monotonic time")
        if case == "confirmed":
            if not ctrl["confirmed"]:
                clock.wall = current["created"] + 7200
                if elapsed >= 2.0:
                    # * Publish outside queue.lock after failed/idle entry so the poll loop must observe it.
                    update_resume.confirm(current, REVISION_FIXTURE)
                    ctrl["confirmed"] = True
        elif case == "wall_jumps_unconfirmed":
            ctrl["wall_dir"] = -ctrl["wall_dir"]
            clock.wall = current["created"] + ctrl["wall_dir"] * 500_000
            ctrl["walls"].add(clock.wall)
        elif case == "legacy_numeric_expiry":
            # * Stay inside the numeric deadline for 3s of monotonic time, then cross expires well before 10s.
            offset = 120 if elapsed >= 3.0 else -120
            clock.wall = ctrl["legacy_exp"] + offset

    clock.hooks.append(drive)
    result = _run_staged_worker(mod, rig, rid)

    assert ctrl["moved"] and result["status"] == "failed" and result["phase"] == "idle"
    assert result["reason"] == "candidate-changed" and result["head"] == rig.base
    assert rig.git(rig.root, "rev-parse", "HEAD") == rig.base
    assert rig.service["shutdowns"] == [] and rig.read_state()["app_running"] is True
    assert not rig.events("build") and not rig.events("restart") and not update_admission.closed()

    elapsed = clock.mono - ctrl["failed_start_mono"]
    if case == "confirmed":
        assert ctrl["confirmed"] and 2.0 <= elapsed < 10.0
        assert result["resume_status"] == "started" and result["resume_reason"] == ""
        assert "expires" in result and result["expires"] is None
        assert result["resume_destination"]["app"] == origin["app"]
        assert len(_start_posts(rig)) == 1 and _start_posts(rig)[0]["payload"] == {"result": "started"}
        assert _run_staged_worker(mod, rig, rid)["resume_status"] == "started"
        assert mod.inspect_request(host, rid)["resume_status"] == "started"
        assert len(_start_posts(rig)) == 1, "a consumed notice never starts the turn a second time"
    elif case == "wall_jumps_unconfirmed":
        assert result["resume_status"] == "skipped" and result["resume_reason"] == "turn-unconfirmed"
        assert "resume_revision" not in result and "expires" in result and result["expires"] is None
        assert _start_posts(rig) == []
        assert 10.0 - 1e-6 <= elapsed <= 10.0 + ctrl["last_sleep"] + 1e-6
        assert len(ctrl["walls"]) == 2 and max(ctrl["walls"]) - min(ctrl["walls"]) >= 999_000
    else:
        assert result["resume_status"] == "skipped" and result["resume_reason"] == "turn-unconfirmed"
        assert _start_posts(rig) == []
        assert result["expires"] == ctrl["legacy_exp"] and result["expires"] is not None
        assert 3.0 <= elapsed < 10.0 and clock.wall >= ctrl["legacy_exp"]


@pytest.mark.parametrize("status", ["queued", "ready", "waiting"])
def test_numeric_deadline_bounds_via_status_and_cancel_cli(rig: HandoffRig, status: str, capsys):
    """Numeric deadlines stay inclusive at created and exclusive at expires on both CLI paths."""
    mod = _module_for(rig, f"numeric_bounds_{status}")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    phase = "idle" if status == "waiting" else "handoff"
    record = _stage_request(mod, rig, host, status=status, phase=phase, clock=clock)
    clock.hooks.clear()
    rid = record["id"]
    created = clock.time()
    ttl = 60 if status in ("queued", "ready") else 1800
    expires = created + ttl

    for offset, live in ((-1.0, False), (0.0, True), (float(ttl - 1), True), (float(ttl), False)):
        record = mod.save(record, status=status, phase=phase, reason="", head=rig.base,
                          was_running=None, created=created, expires=expires)
        clock.wall = created + offset
        with filelock.hold(mod.folder(rid) / "worker.lock"):
            assert mod.main(["update-status", "--id", rid]) == 0
            fields = _fields(capsys.readouterr().out)
            assert fields["ID"] == rid and fields["STATUS"] == (status if live else "expired")
            assert float(fields["EXPIRES"]) == expires
            assert fields["REASON"] == ("" if live else "deadline")

            cancel_rc = mod.main(["cancel-update", "--id", rid])
            cancel_fields = _fields(capsys.readouterr().out)
            if live:
                assert cancel_rc == 0 and cancel_fields["STATUS"] == "cancelled"
                assert mod.main(["cancel-update", "--id", rid]) == 0
                assert _fields(capsys.readouterr().out)["STATUS"] == "cancelled"
            else:
                assert cancel_rc == 1 and cancel_fields["STATUS"] == "failed"
                assert cancel_fields["REASON"] == "too-late"
                assert mod.read(rig.root, rid, owner=True)["status"] == "expired"

    assert rig.git(rig.root, "rev-parse", "HEAD") == rig.base and rig.service["shutdowns"] == []


@pytest.mark.parametrize("status,expires_mode", [
    ("waiting", "null"),
    ("waiting", "missing"),
    ("queued", "null"),
    ("queued", "missing"),
    ("ready", "null"),
    ("ready", "missing"),
])
def test_null_expiry_is_unlimited_only_for_explicit_waiting_key(
    rig: HandoffRig, status: str, expires_mode: str, capsys,
):
    """Only waiting with an explicit expires:null key is unbounded; other null/missing states still expire."""
    mod = _module_for(rig, f"null_expiry_{status}_{expires_mode}")
    clock = FakeClock()
    mod.time = clock
    host = _make_host(mod, rig)
    phase = "idle" if status == "waiting" else "handoff"
    record = _stage_request(mod, rig, host, status=status, phase=phase, clock=clock)
    clock.hooks.clear()
    rid = record["id"]
    created = clock.time()
    if expires_mode == "null":
        record = mod.save(record, expires=None)
    else:
        record.pop("expires", None)
        record = mod.save(record)

    with filelock.hold(mod.folder(rid) / "worker.lock"):
        if status == "waiting" and expires_mode == "null":
            for wall in (created - 3600.0, created, created + 1800.0, created + 7200.0):
                clock.wall = wall
                assert mod.main(["update-status", "--id", rid]) == 0
                fields = _fields(capsys.readouterr().out)
                assert fields["STATUS"] == "waiting" and "EXPIRES" not in fields

            clock.wall = created + 7200.0
            assert mod.main(["cancel-update", "--id", rid]) == 0
            cancelled = _fields(capsys.readouterr().out)
            assert cancelled["STATUS"] == "cancelled" and "EXPIRES" not in cancelled
            clock.wall = created - 3600.0
            assert mod.main(["cancel-update", "--id", rid]) == 0
            again = _fields(capsys.readouterr().out)
            assert again["STATUS"] == "cancelled" and "EXPIRES" not in again
            assert mod.read(rig.root, rid, owner=True)["reason"] == "operator"
        else:
            # * Well inside any handshake TTL so expiry can only come from null/missing field semantics.
            clock.wall = created + 10.0
            assert mod.main(["update-status", "--id", rid]) == 0
            fields = _fields(capsys.readouterr().out)
            assert fields["STATUS"] == "expired" and fields["REASON"] == "deadline"
            assert "EXPIRES" not in fields
            assert mod.main(["cancel-update", "--id", rid]) == 1
            cancel_fields = _fields(capsys.readouterr().out)
            assert cancel_fields["STATUS"] == "failed" and cancel_fields["REASON"] == "too-late"

    assert rig.git(rig.root, "rev-parse", "HEAD") == rig.base and rig.service["shutdowns"] == []
    assert not update_admission.closed()
