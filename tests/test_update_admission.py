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

from fakes import FakeResponses, say
from freehand import __version__, session, update_admission, user_shell, server
from freehand import control as control_mod
from freehand.api.http import ApiError
from freehand.runtime import agent as agent_mod, timers as timers_mod
from waiting import wait_until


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


@pytest.mark.skipif(not WINDOWS, reason="Windows native admission handle")
def test_cli_admission_precedes_editable_runtime_and_diag(tmp_path):
    # * Only three package modules exist: any eager runtime/session import fails before admission can refuse.
    pkg_root = tmp_path / "partial-pkg"
    pkg_dir = pkg_root / "freehand"
    pkg_dir.mkdir(parents=True)
    for name in ("__init__.py", "cli.py", "update_admission.py"):
        shutil.copyfile(ROOT / "src" / "freehand" / name, pkg_dir / name)
    env = _clean_env(tmp_path)
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    local_env = {**env, "TEMP": str(temp_dir), "TMP": str(temp_dir)}
    work = tmp_path / "work"
    work.mkdir()
    runner = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from freehand import cli\n"
        "raise SystemExit(cli.main(sys.argv[2:]))\n"
    )

    def run_partial(*args: str) -> subprocess.CompletedProcess[str]:
        # * -S also blocks site-packages editable finders from substituting the live checkout.
        return subprocess.run(
            [sys.executable, "-I", "-S", "-c", runner, str(pkg_root), *args],
            cwd=str(work), env=local_env, capture_output=True, text=True, encoding="utf-8", timeout=30,
        )

    with _exclusive_process(env):
        headless = run_partial("-p", "x", "--json")
        assert headless.returncode == 75, (headless.stdout, headless.stderr)
        lines = [line for line in headless.stdout.splitlines() if line.strip()]
        assert len(lines) == 1
        event = json.loads(lines[0])
        assert event["type"] == "result" and event["status"] == "error"
        assert isinstance(event["summary"], str) and event["summary"]
        assert headless.stderr.strip() and "Traceback" not in headless.stderr

        diag = run_partial("diag", "--json")
        assert diag.returncode == 75, (diag.stdout, diag.stderr)
        assert diag.stdout.strip() == ""
        assert diag.stderr.strip() and "Traceback" not in diag.stderr

        version = run_partial("--version")
        assert version.returncode == 0 and version.stdout.strip() == f"freehand {__version__}"

    assert not Path(env["FREEHAND_HOME"]).exists()


@pytest.mark.skipif(not WINDOWS, reason="Windows native admission handle")
def test_diag_admission_windows_lock_and_damaged_or_missing_home(tmp_path):
    env = _clean_env(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    freehand_home = Path(env["FREEHAND_HOME"])
    admission_dir = Path(env["USERPROFILE"]) / ".freehand-update"

    # * Admission lock lives under the profile outside FREEHAND_HOME; diag leaves home absent and creates no marker.
    report = _run_cli(env, work, "diag", "--json")
    assert report.returncode == 0, report.stderr
    assert isinstance(json.loads(report.stdout)["groups"], list)
    assert not freehand_home.exists()
    assert admission_dir.is_dir() and {p.name for p in admission_dir.iterdir()} == {"admission.lock"}

    freehand_home.mkdir()
    cfg_path = freehand_home / "config.json"
    cfg_path.write_text("{broken", encoding="utf-8")

    def home_snapshot() -> dict[str, tuple[bytes, int]]:
        return {str(p.relative_to(freehand_home)): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in freehand_home.rglob("*") if p.is_file()}

    before = home_snapshot()
    damaged = _run_cli(env, work, "diag", "--json")
    assert damaged.returncode == 0 and json.loads(damaged.stdout)["groups"] == [], damaged.stderr
    assert home_snapshot() == before and {p.name for p in freehand_home.iterdir()} == {"config.json"}

    with _exclusive_process(env):
        refused = _run_cli(env, work, "diag", "--json")
        assert refused.returncode == 75
        assert refused.stdout.strip() == "" and "Traceback" not in refused.stderr
        assert home_snapshot() == before

    # * --version skips startup generation fencing and the exclusive gate, leaving pending markers untouched.
    pending = admission_dir / "generation.pending"
    pending.write_text("pending-marker", encoding="utf-8")
    version = _run_cli(env, work, "--version")
    assert version.returncode == 0 and version.stdout.strip() == f"freehand {__version__}"
    assert pending.read_text(encoding="utf-8") == "pending-marker"
    assert not (admission_dir / "generation").exists()
    with _exclusive_process(env):
        locked_version = _run_cli(env, work, "--version")
        assert locked_version.returncode == 0
        assert locked_version.stdout.strip() == f"freehand {__version__}"
    assert pending.exists() and not (admission_dir / "generation").exists()


@pytest.mark.skipif(not WINDOWS, reason="Windows native admission handle")
def test_queued_receipt_keeps_settling_and_blocks_update_shutdown(tmp_path, monkeypatch):
    env = _clean_env(tmp_path)
    monkeypatch.setenv("USERPROFILE", env["USERPROFILE"])
    monkeypatch.setenv("HOME", env["HOME"])
    monkeypatch.setenv("FREEHAND_HOME", env["FREEHAND_HOME"])

    first_entered = threading.Event()
    release_first = threading.Event()

    def hold_first(_body):
        first_entered.set()
        assert release_first.wait(timeout=15)
        return [say("first turn answer")]

    srv = FakeResponses([hold_first, [say("queued turn answer")]])
    clock = {"wall": 1_800_000_000.0}
    monkeypatch.setattr(agent_mod, "now", lambda: clock["wall"])
    session.save_setting("api_base", srv.url)
    project = tmp_path / "project"
    project.mkdir()
    session.set_trust(project, True)

    httpd, hub = server.make_server(project, 0)
    hub.update_service = True
    hub.build = "synthetic-build-tu"
    callbacks: list[int] = []
    hub.on_shutdown = lambda: callbacks.append(os.getpid())
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    def request(method: str, path: str, body=None):
        headers = {"Authorization": f"Bearer {hub.token}"}
        payload = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            payload = json.dumps(body)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        try:
            conn.request(method, path, payload, headers)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else {}
        finally:
            conn.close()

    queued_text = "queued receipt payload 7f3c"
    shutdown_body = {"update_pid": os.getpid(), "build": hub.build}
    try:
        status, made = request("POST", "/api/sessions", {})
        assert status == 200, made
        sid = made["id"]
        status, started = request("POST", f"/api/sessions/{sid}/message", {"text": "initial prompt"})
        assert status == 200 and started == {"result": "started"}, (status, started)
        assert first_entered.wait(timeout=10)

        status, ping = request("GET", "/api/ping")
        assert status == 200 and ping["busy"] is True and ping["settling"] is True
        received_wall = clock["wall"]
        status, queued = request("POST", f"/api/sessions/{sid}/message", {"text": queued_text, "mode": "queue"})
        assert status == 200 and queued == {"result": "queued"}

        c = hub.controller(sid)

        def check_queued_state() -> None:
            # * Check dict keys structurally: tmp_path contains the test name, so path values hold "_receipt".
            snapshot = json.loads(json.dumps(c.state()))
            keys: set[str] = set()

            def collect_keys(node: object) -> None:
                if isinstance(node, dict):
                    for key, value in node.items():
                        keys.add(key)
                        collect_keys(value)
                elif isinstance(node, list):
                    for item in node:
                        collect_keys(item)

            collect_keys(snapshot)
            assert "_receipt" not in keys
            matches = [m for m in snapshot["queued_messages"] if m.get("text") == queued_text]
            assert len(matches) == 1 and matches[0]["mode"] == "queue"
            assert "_receipt" not in matches[0] and queued_text in snapshot["queued"]

        check_queued_state()
        with _exclusive_process(env):
            status, busy_ping = request("GET", "/api/ping")
            assert status == 200 and busy_ping["busy"] is True and busy_ping["settling"] is True
            # * Repeated refused update-shutdowns must neither shut down nor lose/drop the deferred receipt.
            for _ in range(2):
                status, _body = request("POST", "/api/shutdown", shutdown_body)
                assert status == 409 and callbacks == [] and hub.draining is False
            check_queued_state()

        delivered_wall = received_wall + 120  # * Past the 60s threshold so the note carries delivered time.
        clock["wall"] = delivered_wall
        release_first.set()
        wait_until(lambda: not hub.busy() and not hub.update_busy() and len(srv.requests) >= 2,
                   timeout=20, what="queued receipt turn and idle settling")

        delivery_requests = [
            r for r in srv.requests
            if any(role == "user" and queued_text in text for role, text in _item_texts(r.get("input", [])))
        ]
        assert len(delivery_requests) == 1
        wire_input = delivery_requests[0]["input"]
        assert sum(1 for role, text in _item_texts(wire_input) if role == "user" and queued_text in text) == 1
        stamp = timers_mod.local(received_wall)
        arrivals = [
            text for role, text in _item_texts(wire_input)
            if role == "developer" and text.startswith("[harness]") and stamp in text
        ]
        assert len(arrivals) == 1 and f"delivered {timers_mod.local(delivered_wall)}" in arrivals[0]

        saved = json.loads((c.dir / "transcript.json").read_text(encoding="utf-8"))["items"]
        assert sum(1 for role, text in _item_texts(saved) if role == "user" and queued_text in text) == 1
        assert sum(1 for role, text in _item_texts(saved)
                   if role == "developer" and text.startswith("[harness]") and stamp in text) == 1

        status, idle_ping = request("GET", "/api/ping")
        assert status == 200 and idle_ping["busy"] is False and idle_ping["settling"] is False
        with _exclusive_process(env):
            status, body = request("POST", "/api/shutdown", shutdown_body)
            assert status == 200 and body == {"ok": True} and callbacks == [os.getpid()] and hub.draining is True
    finally:
        release_first.set()
        hub.draining = False
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=10)
        srv.close()


@pytest.mark.skipif(not WINDOWS, reason="Windows native admission handle")
def test_controller_update_busy_waits_brief_lock_and_fails_closed_on_timeout(tmp_path, monkeypatch):
    env = _clean_env(tmp_path)
    monkeypatch.setenv("USERPROFILE", env["USERPROFILE"])
    monkeypatch.setenv("HOME", env["HOME"])
    monkeypatch.setenv("FREEHAND_HOME", env["FREEHAND_HOME"])
    project = tmp_path / "project"
    project.mkdir()
    session.set_trust(project, True)

    httpd, hub = server.make_server(project, 0)
    hub.update_service = True
    hub.build = "synthetic-build"
    callbacks: list[int] = []
    hub.on_shutdown = lambda: callbacks.append(os.getpid())
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    def request(method: str, path: str, body: dict | None = None):
        headers = {"Authorization": f"Bearer {hub.token}"}
        payload = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            payload = json.dumps(body)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        try:
            conn.request(method, path, payload, headers)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else {}
        finally:
            conn.close()

    try:
        status, made = request("POST", "/api/sessions", {})
        assert status == 200, made
        sid = made["id"]
        c = hub.controller(sid)

        # * Idle controller is free, and update_busy() stays reentrant on the owning thread.
        assert c.update_busy() is False
        status, ping = request("GET", "/api/ping")
        assert status == 200 and ping["settling"] is False
        with c.lock:
            assert c.update_busy() is False

        real_lock = c.lock
        entered = threading.Event()

        class _LockProbe:
            """Delegate RLock operations while observing update_busy() acquire calls."""

            def acquire(self, blocking=True, timeout=-1):
                # * Only update_busy() calls lock.acquire(...) directly; with-blocks use __enter__.
                entered.set()
                return real_lock.acquire(True, timeout) if blocking else real_lock.acquire(False)

            def release(self):
                return real_lock.release()

            def __enter__(self):
                real_lock.acquire()
                return self

            def __exit__(self, *_exc):
                real_lock.release()
                return False

        monkeypatch.setattr(c, "lock", _LockProbe())
        monkeypatch.setattr(control_mod, "_UPDATE_BUSY_LOCK_TIMEOUT_S", 0.5)

        def run_brief_contention(fn, name: str):
            locked = threading.Event()
            release_lock = threading.Event()

            def hold_lock():
                real_lock.acquire()
                try:
                    locked.set()
                    assert release_lock.wait(timeout=15)
                finally:
                    real_lock.release()

            holder = threading.Thread(target=hold_lock, daemon=True)
            outcome: list = []
            holder.start()
            try:
                assert locked.wait(timeout=10)
                entered.clear()

                def run_caller():
                    outcome.append(fn())

                caller = threading.Thread(target=run_caller, name=name, daemon=True)
                caller.start()
                # * The holder still owns real_lock when entered fires, so the caller really contended.
                assert entered.wait(timeout=10)
                release_lock.set()
                caller.join(timeout=10)
                assert not caller.is_alive()
                holder.join(timeout=10)
                return outcome
            finally:
                release_lock.set()
                holder.join(timeout=10)

        # * Reverting update_busy() to blocking=False reports False while idle and fails here.
        assert run_brief_contention(c.update_busy, "brief-update-busy-caller") == [False]
        ping_outcome = run_brief_contention(lambda: request("GET", "/api/ping"), "brief-ping-caller")
        assert len(ping_outcome) == 1
        assert ping_outcome[0][0] == 200 and ping_outcome[0][1]["settling"] is False

        # * Holding the lock past the timeout must fail closed locally, in /api/ping and for shutdown.
        monkeypatch.setattr(c, "lock", real_lock)
        monkeypatch.setattr(control_mod, "_UPDATE_BUSY_LOCK_TIMEOUT_S", 0.05)
        locked = threading.Event()
        release_lock = threading.Event()

        def hold_until_released():
            real_lock.acquire()
            try:
                locked.set()
                assert release_lock.wait(timeout=15)
            finally:
                real_lock.release()

        holder = threading.Thread(target=hold_until_released, daemon=True)
        holder.start()
        try:
            assert locked.wait(timeout=10)
            assert c.update_busy() is True
            status, ping = request("GET", "/api/ping")
            assert status == 200 and ping["settling"] is True

            with update_admission.exclusive():
                status, _body = request(
                    "POST", "/api/shutdown", {"update_pid": os.getpid(), "build": hub.build}
                )
                assert status == 409 and callbacks == [] and hub.draining is False
        finally:
            release_lock.set()
            holder.join(timeout=10)

        assert not holder.is_alive()
        assert c.update_busy() is False
        status, ping = request("GET", "/api/ping")
        assert status == 200 and ping["settling"] is False
    finally:
        hub.draining = False
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=10)


def _item_texts(items: list[dict]) -> list[tuple[str | None, str]]:
    pairs: list[tuple[str | None, str]] = []
    for item in items:
        content = item.get("content")
        if isinstance(content, str):
            pairs.append((item.get("role"), content))
        elif isinstance(content, list):
            text = "".join(part.get("text", "") for part in content if isinstance(part, dict))
            pairs.append((item.get("role"), text))
    return pairs
