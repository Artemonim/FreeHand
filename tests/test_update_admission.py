"""Admission gate contracts on the real HTTP server, Windows CLI and native file handles."""
from __future__ import annotations

from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import urllib.parse

import pytest

from freehand import __version__, session, update_admission, user_shell, server
from freehand.api.http import ApiError


ROOT = Path(__file__).resolve().parents[1]
WINDOWS = sys.platform == "win32"


def _clean_env(tmp_path: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("FREEHAND_", "GIT_"))}
    profile = tmp_path / "profile"
    local = tmp_path / "local"
    roaming = tmp_path / "roaming"
    for path in (profile, local, roaming):
        path.mkdir(parents=True, exist_ok=True)
    env.update(
        HOME=str(profile), USERPROFILE=str(profile), LOCALAPPDATA=str(local), APPDATA=str(roaming),
        FREEHAND_HOME=str(tmp_path / "freehand-home"), GIT_TERMINAL_PROMPT="0", NO_COLOR="1",
        PYTHONIOENCODING="utf-8",
    )
    env.pop("PYTHONPATH", None)
    return env


@contextmanager
def _exclusive_process(env: dict[str, str]):
    """Hold a real Windows no-share handle in an independent child process without wall-clock sleeps."""
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from freehand import update_admission as a; "
        "f = a.exclusive(); print('locked', flush=True); sys.stdin.buffer.read(1); f.close()"
    )
    proc = subprocess.Popen(
        [sys.executable, "-I", "-c", code, str(ROOT / "src")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=env["TEMP"],
    )
    try:
        assert proc.stdout.readline().strip() == b"locked"
        yield
    finally:
        if proc.poll() is None:
            try:
                proc.communicate(b"x", timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate(timeout=10)


def _run_cli(env: dict[str, str], cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    (cwd / "TEMP").mkdir(exist_ok=True)
    local_env = {**env, "TEMP": str(cwd / "TEMP"), "TMP": str(cwd / "TEMP")}
    return subprocess.run(
        [sys.executable, "-I", "-m", "freehand", *args], cwd=cwd, env=local_env,
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )


@pytest.mark.skipif(not WINDOWS, reason="Windows native admission handle")
def test_real_http_server_admission_gate_bootstrap_and_recovery(tmp_path, monkeypatch):
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "profile"))
    monkeypatch.setenv("HOME", str(tmp_path / "profile"))
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "home"))
    env = _clean_env(tmp_path)
    env["TEMP"] = str(tmp_path / "temp")
    Path(env["TEMP"]).mkdir()
    (tmp_path / "workspace").mkdir()
    httpd, hub = server.make_server(tmp_path / "workspace", 0)
    hub.update_service = True
    hub.build = "synthetic-build"
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    def request(method: str, path: str, body=None, *, auth: bool = True):
        headers = {}
        payload = None
        if auth:
            headers["Authorization"] = f"Bearer {hub.token}"
        if body is not None:
            headers["Content-Type"] = "application/json"
            payload = json.dumps(body)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        try:
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.read(), resp.getheader("Content-Type") or ""
        finally:
            conn.close()

    try:
        status, raw, _ = request("GET", "/api/ping")
        ping = json.loads(raw)
        assert status == 200 and ping["admission"] == 1 and ping["pid"] == os.getpid()
        assert ping["build"] == "synthetic-build" and type(ping["settling"]) is bool

        # A shared lease held by admitted work prevents exclusive replacement.
        with hub.admit():
            with pytest.raises(BlockingIOError):
                update_admission.exclusive()

        with _exclusive_process(env):
            status, _, _ = request("GET", f"/?token={hub.token}")
            assert status == 409
            for method, path in (("GET", "/api/settings"), ("GET", "/api/prompt-cache/status")):
                status, raw, _ = request(method, path)
                assert status == 409 and json.loads(raw)["code"] == "updating"
            for path in ("/api/workbench/state", "/api/settings"):
                body = {} if path.endswith("state") else {"setting": "model", "value": "x"}
                status, raw, _ = request("POST", path, body)
                assert status == 409 and json.loads(raw)["code"] == "updating"

            # Worker probes and an already-loading page's bootstrap stay reachable during replacement.
            assert request("GET", "/api/ping")[0] == 200
            assert request("GET", "/api/state")[0] == 200
            status, raw, _ = request("GET", "/api/ticket?scope=/api/workbench/bootstrap.js")
            assert status == 200
            ticket = json.loads(raw)["ticket"]
            status, raw, kind = request(
                "GET", "/api/workbench/bootstrap.js?ticket=" + urllib.parse.quote(ticket), auth=False,
            )
            assert status == 200 and "freehandSavedState" in raw.decode("utf-8")
            assert "javascript" in kind

        # Gate release restores ordinary requests; no generation marker exists on a read-only lock cycle.
        status, raw, _ = request("POST", "/api/workbench/state", {"changes": {}})
        assert status == 200, raw
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=10)


@pytest.mark.skipif(not WINDOWS, reason="Windows native admission handle")
def test_update_shutdown_binding_drain_and_refusal_recovery(tmp_path, monkeypatch):
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "profile"))
    monkeypatch.setenv("HOME", str(tmp_path / "profile"))
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "home"))
    env = _clean_env(tmp_path)
    env["TEMP"] = str(tmp_path / "temp")
    Path(env["TEMP"]).mkdir()
    httpd, hub = server.make_server(tmp_path / "workspace", 0)
    hub.update_service = True
    hub.build = "synthetic-build"
    callbacks: list[dict] = []
    hub.on_shutdown = lambda: callbacks.append({"pid": os.getpid()})
    with hub.admit():
        with pytest.raises(ApiError) as caught:
            with hub.drain_for_update():
                pass
        assert caught.value.status == 409
        assert callbacks == [] and hub.draining is False
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    def post(path: str, body: dict):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        try:
            conn.request("POST", path, json.dumps(body), {
                "Authorization": f"Bearer {hub.token}", "Content-Type": "application/json",
            })
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else {}
        finally:
            conn.close()

    try:
        # Without the external exclusive gate an update-labelled shutdown cannot stop the service.
        status, body = post("/api/shutdown", {"update_pid": os.getpid(), "build": hub.build})
        assert status == 409 and callbacks == [] and hub.draining is False

        with _exclusive_process(env):
            for payload in (
                {"update_pid": os.getpid() + 1, "build": hub.build},
                {"update_pid": os.getpid(), "build": "wrong-build"},
            ):
                assert post("/api/shutdown", payload)[0] == 409
                assert callbacks == [] and hub.draining is False
            # Ordinary shutdown cannot bypass the active gate either.
            assert post("/api/shutdown", {})[0] == 409 and callbacks == []

            status, body = post("/api/shutdown", {"update_pid": os.getpid(), "build": hub.build})
            assert status == 200 and body == {"ok": True}
            assert len(callbacks) == 1 and hub.draining is True
            status, body = post("/api/workbench/state", {"changes": {}})
            assert status == 409 and body["code"] == "updating"
    finally:
        hub.draining = False
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=10)


@pytest.mark.skipif(not WINDOWS, reason="Windows CLI admission gate")
def test_windows_cli_exit_75_json_version_and_no_session_writes(tmp_path):
    env = _clean_env(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    with _exclusive_process(env):
        headless = _run_cli(env, work, "-p", "never-run-model", "--json")
        assert headless.returncode == 75
        lines = [line for line in headless.stdout.splitlines() if line.strip()]
        assert len(lines) == 1
        event = json.loads(lines[0])
        assert event["type"] == "result" and event["status"] == "error"
        assert isinstance(event["summary"], str) and event["summary"]

        status = _run_cli(env, work, "status")
        assert status.returncode == 75
        version = _run_cli(env, work, "--version")
        assert version.returncode == 0 and version.stdout.strip() == f"freehand {__version__}"

    sessions = Path(env["FREEHAND_HOME"]) / "sessions"
    assert not sessions.exists() or list(sessions.iterdir()) == []
    normal = _run_cli(env, work, "--version")
    assert normal.returncode == 0


@pytest.mark.skipif(not WINDOWS, reason="Windows process creation timestamps")
def test_generation_fences_preexisting_process_and_recovers_pending_marker(tmp_path, monkeypatch):
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "profile"))
    monkeypatch.setenv("HOME", str(tmp_path / "profile"))
    env = _clean_env(tmp_path)
    env["OPENAI_API_KEY"] = "synthetic-status-probe-value"
    update_dir = tmp_path / "profile" / ".freehand-update"
    update_dir.mkdir(parents=True)
    admission_src = str(ROOT / "src")
    ready_code = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from freehand import cli; print('started', flush=True); sys.stdin.buffer.read(1); "
        "raise SystemExit(cli.main(['status']))"
    )
    early = subprocess.Popen(
        [sys.executable, "-I", "-c", ready_code, admission_src], cwd=str(tmp_path),
        env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        assert early.stdout.readline().strip() == "started"
        # Publish a completed replacement while the older process has not yet entered admission.
        with update_admission.replacing():
            (update_dir / "generation.pending").write_text("interrupted", encoding="utf-8")
        assert not (update_dir / "generation.pending").exists()
        assert (update_dir / "generation").is_file()

        out, err = early.communicate("x", timeout=30)
        assert early.returncode == 75, (out, err)
        assert not (Path(env["FREEHAND_HOME"]) / "sessions").exists()

        def fresh_launch() -> int:
            result = _run_cli(env, tmp_path, "status")
            return result.returncode

        # A same-tick timestamp may refuse once; recovery must never become a persistent lockout.
        codes = [fresh_launch() for _ in range(3)]
        assert 0 in codes
        first_zero = codes.index(0)
        assert all(code == 0 for code in codes[first_zero:])

        # Simulate a crashed replacement leaving generation.pending after the exclusive owner died.
        (update_dir / "generation.pending").write_text("crashed", encoding="utf-8")
        codes = [fresh_launch() for _ in range(3)]
        assert codes[0] == 75 and 0 in codes
        assert not (update_dir / "generation.pending").exists()
    finally:
        if early.poll() is None:
            early.kill()
            early.wait(timeout=10)


@pytest.mark.skipif(not WINDOWS, reason="Windows sharing violation mapped to Node EBUSY")
@pytest.mark.skipif(shutil.which("node") is None, reason="Node runtime required")
def test_node_fs_open_reports_ebusy_against_python_exclusive_admission(tmp_path, monkeypatch):
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "profile"))
    monkeypatch.setenv("HOME", str(tmp_path / "profile"))
    env = _clean_env(tmp_path)
    node_script = (
        "const fs = require('node:fs');"
        "try { const fd = fs.openSync(process.argv[1], 'r'); fs.closeSync(fd); process.stdout.write('open'); }"
        "catch (e) { process.stdout.write(String(e.code || 'unknown')); }"
    )
    lock = tmp_path / "profile" / ".freehand-update" / "admission.lock"
    with update_admission.exclusive():
        result = subprocess.run(
            ["node", "-e", node_script, str(lock)], env=env, cwd=tmp_path,
            capture_output=True, text=True, timeout=15,
        )
        assert result.returncode == 0 and result.stdout == "EBUSY", result.stderr

def test_shell_command_share_holds_admission_lease_and_busy_flag(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    profile.mkdir()
    monkeypatch.setenv("USERPROFILE", str(profile))
    monkeypatch.setenv("HOME", str(profile))
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "fh-home"))
    workdir = tmp_path / "project"
    workdir.mkdir()
    session.set_trust(workdir, True)
    httpd, hub = server.make_server(workdir, 0)
    hub.update_service = True
    hub.build = "synthetic-build"
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    def request(method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        headers = {"Authorization": f"Bearer {hub.token}"}
        payload = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            payload = json.dumps(body)
        try:
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read() or b"{}")
        finally:
            conn.close()

    started = threading.Event()
    release = threading.Event()

    started_flag = started
    def run_shell_boundary(command, cwd, limit, started=None):
        started_flag.set()
        release.wait(timeout=15)
        return 0, "synthetic shell output"
    monkeypatch.setattr(user_shell, "run_shell", run_shell_boundary)
    try:
        status, made = request("POST", "/api/sessions", {})
        assert status == 200
        sid = made["id"]
        outcome = {}

        def run_shell_post():
            outcome["reply"] = request("POST", f"/api/sessions/{sid}/shell", {"command": "echo hi", "share": True})

        worker = threading.Thread(target=run_shell_post)
        worker.start()
        assert started.wait(timeout=10)
        status, ping = request("GET", "/api/ping")
        assert status == 200 and ping["busy"] is True and ping["settling"] is True
        # * update_admission.exclusive() relies on Windows share modes; POSIX reader() is a nullcontext.
        if WINDOWS:
            with pytest.raises(BlockingIOError):
                update_admission.exclusive()
        release.set()
        worker.join(timeout=15)
        assert not worker.is_alive()
        status, reply = outcome["reply"]
        assert status == 200 and reply["rc"] == 0 and reply["shared"] is True
        after_ping = request("GET", "/api/ping")[1]
        assert after_ping["busy"] is False and after_ping["settling"] is False
        if WINDOWS:
            with update_admission.exclusive():
                pass
    finally:
        release.set()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=10)
