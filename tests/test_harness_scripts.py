"""Local desktop harness scripts: idle checks, install replace, and logon autostart."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import uuid

import pytest


ROOT = Path(__file__).resolve().parents[1]
PWSH = shutil.which("pwsh")
WINDOWS = sys.platform == "win32"


def fields(text: str) -> dict[str, str]:
    parsed = {}
    for line in text.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            parsed[key] = value
    return parsed


def test_runner_forwards_every_action_to_the_builder():
    runner = (ROOT / "run.ps1").read_text(encoding="utf-8")
    builder = (ROOT / "build.ps1").read_text(encoding="utf-8")
    assert "Join-Path $PSScriptRoot 'build.ps1'" in runner
    assert "& $builder @forward" in runner
    for action in ("status", "update", "build", "autostart"):
        assert f"'{action}'" in runner
        assert f"'{action}'" in builder
    assert "web.json" in builder
    assert "/api/ping" in builder
    assert "warming" in builder
    assert "Register-ScheduledTask" in builder
    assert "npm run app" in builder


@pytest.mark.skipif(not PWSH or not WINDOWS, reason="Windows harness scripts")
def test_status_is_idle_when_no_server_is_running(tmp_path):
    env = _harness_env(tmp_path)
    result = _run("status", env=env)
    parsed = fields(result.stdout)
    assert result.returncode == 0
    assert parsed["STATUS"] == "idle"
    assert parsed["BUSY"] == "0"
    assert parsed["IDLE"] == "1"
    assert parsed["PING"] == "miss"
    assert parsed["ACTION"] == "status"


@pytest.mark.skipif(not PWSH or not WINDOWS, reason="Windows harness scripts")
def test_update_refuses_a_busy_ping_without_touching_the_install(tmp_path):
    env = _harness_env(tmp_path)
    _write_unpacked(tmp_path, marker="new")
    _write_install(tmp_path, marker="old")
    with _FakeService(ping={"busy": True, "warming": False, "version": "0.1.4", "build": "old", "pid": 1}) as svc:
        _write_web_json(tmp_path, svc.url)
        result = _run("update", "-SkipBuild", "-NoRestart", env=env)
    parsed = fields(result.stdout)
    assert result.returncode == 2
    assert parsed["STATUS"] == "busy"
    assert parsed["BUSY_REASON"] == "service"
    assert (tmp_path / "install" / "marker.txt").read_text(encoding="utf-8") == "old"


@pytest.mark.skipif(not PWSH or not WINDOWS, reason="Windows harness scripts")
def test_update_refuses_keep_alive_warming(tmp_path):
    env = _harness_env(tmp_path)
    _write_unpacked(tmp_path, marker="new")
    _write_install(tmp_path, marker="old")
    ping = {"busy": False, "warming": True, "version": "0.1.4", "build": "old", "pid": 1}
    with _FakeService(ping=ping) as svc:
        _write_web_json(tmp_path, svc.url)
        result = _run("update", "-SkipBuild", "-NoRestart", env=env)
    parsed = fields(result.stdout)
    assert result.returncode == 2
    assert parsed["STATUS"] == "busy"
    assert parsed["BUSY_REASON"] == "keepalive"
    assert (tmp_path / "install" / "marker.txt").read_text(encoding="utf-8") == "old"


@pytest.mark.skipif(not PWSH or not WINDOWS, reason="Windows harness scripts")
def test_update_refuses_a_busy_session_row(tmp_path):
    env = _harness_env(tmp_path)
    _write_unpacked(tmp_path, marker="new")
    _write_install(tmp_path, marker="old")
    ping = {"busy": False, "warming": False, "version": "0.1.4", "build": "old", "pid": 1}
    state = {"sessions": [{"id": "s1", "busy": True}], "pinned": [], "projects": [],
             "no_project": {"sessions": []}}
    with _FakeService(ping=ping, state=state) as svc:
        _write_web_json(tmp_path, svc.url)
        result = _run("update", "-SkipBuild", "-NoRestart", env=env)
    parsed = fields(result.stdout)
    assert result.returncode == 2
    assert parsed["STATUS"] == "busy"
    assert parsed["BUSY_REASON"] == "session"
    assert (tmp_path / "install" / "marker.txt").read_text(encoding="utf-8") == "old"


@pytest.mark.skipif(not PWSH or not WINDOWS, reason="Windows harness scripts")
def test_idle_update_replaces_the_install_without_launching(tmp_path):
    env = _harness_env(tmp_path)
    _write_unpacked(tmp_path, marker="new")
    _write_install(tmp_path, marker="old")
    ping = {"busy": False, "warming": False, "version": "0.1.4", "build": "old", "pid": 1}
    try:
        with _FakeService(ping=ping) as svc:
            _write_web_json(tmp_path, svc.url)
            result = _run("update", "-SkipBuild", "-NoRestart", env=env)
        parsed = fields(result.stdout)
        assert result.returncode == 0, result.stdout + result.stderr
        assert parsed["STATUS"] == "ok"
        assert parsed["RESTART"] == "skipped"
        assert (tmp_path / "install" / "marker.txt").read_text(encoding="utf-8") == "new"
        assert (tmp_path / "install" / "Freehand.exe").is_file()
        daemon = tmp_path / "install" / "resources" / "freehand" / "freehand.exe"
        assert daemon.is_file()
    finally:
        _remove_task(env["FREEHAND_HARNESS_TASK"])


@pytest.mark.skipif(not PWSH or not WINDOWS, reason="Windows harness scripts")
def test_dry_run_does_not_copy_or_register_a_task(tmp_path):
    env = _harness_env(tmp_path)
    env["FREEHAND_HARNESS_TASK"] = "FreehandHarnessTestDryRun-" + uuid.uuid4().hex
    _write_unpacked(tmp_path, marker="new")
    _write_install(tmp_path, marker="old")
    ping = {"busy": False, "warming": False, "version": "0.1.4", "build": "old", "pid": 1}
    try:
        with _FakeService(ping=ping) as svc:
            _write_web_json(tmp_path, svc.url)
            result = _run("update", "-SkipBuild", "-DryRun", env=env)
        parsed = fields(result.stdout)
        assert result.returncode == 0
        assert parsed["STATUS"] == "ok"
        assert parsed["INSTALL_PLAN"] == "would-replace"
        assert (tmp_path / "install" / "marker.txt").read_text(encoding="utf-8") == "old"
        assert not _task_exists(env["FREEHAND_HARNESS_TASK"])
    finally:
        _remove_task(env["FREEHAND_HARNESS_TASK"])


@pytest.mark.skipif(not PWSH or not WINDOWS, reason="Windows harness scripts")
def test_update_refuses_when_ping_fails_and_the_app_is_running(tmp_path):
    env = _harness_env(tmp_path)
    _write_unpacked(tmp_path, marker="new")
    _write_install(tmp_path, marker="old")
    ping_exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "PING.EXE"
    shutil.copy2(ping_exe, tmp_path / "install" / "Freehand.exe")
    proc = subprocess.Popen(
        [str(tmp_path / "install" / "Freehand.exe"), "-t", "127.0.0.1"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    _write_web_json(tmp_path, "http://127.0.0.1:1")
    try:
        result = _run("update", "-SkipBuild", "-NoRestart", env=env)
        parsed = fields(result.stdout)
        assert result.returncode == 2, result.stdout + result.stderr
        assert parsed["STATUS"] == "busy"
        assert parsed["BUSY_REASON"] == "unknown"
        assert (tmp_path / "install" / "marker.txt").read_text(encoding="utf-8") == "old"
    finally:
        proc.terminate()
        proc.wait(timeout=5)


@pytest.mark.skipif(not PWSH or not WINDOWS, reason="Windows harness scripts")
def test_update_aborts_when_shutdown_is_refused_as_busy(tmp_path):
    env = _harness_env(tmp_path)
    _write_unpacked(tmp_path, marker="new")
    _write_install(tmp_path, marker="old")
    ping = {"busy": False, "warming": False, "version": "0.1.4", "build": "old", "pid": 1}
    with _FakeService(ping=ping, post_status=409) as svc:
        _write_web_json(tmp_path, svc.url)
        result = _run("update", "-SkipBuild", "-NoRestart", env=env)
    parsed = fields(result.stdout)
    assert result.returncode == 2, result.stdout + result.stderr
    assert parsed["STATUS"] == "busy"
    assert (tmp_path / "install" / "marker.txt").read_text(encoding="utf-8") == "old"


@pytest.mark.skipif(not PWSH or not WINDOWS, reason="Scheduled tasks are a Windows logon feature")
def test_autostart_leaves_an_existing_startup_shortcut_alone(tmp_path):
    env = _harness_env(tmp_path)
    name = env["FREEHAND_HARNESS_TASK"]
    _write_install(tmp_path, marker="live")
    (tmp_path / "startup" / "Freehand.lnk").write_bytes(b"")
    try:
        result = _run("autostart", env=env)
        parsed = fields(result.stdout)
        assert result.returncode == 0, result.stdout + result.stderr
        assert parsed["AUTOSTART"] == "present"
        assert parsed["TASK_OTHER"] == "startup_folder"
        assert not _task_exists(name)
    finally:
        _remove_task(name)


@pytest.mark.skipif(not PWSH or not WINDOWS, reason="Scheduled tasks are a Windows logon feature")
def test_autostart_creates_the_logon_task_when_missing(tmp_path):
    env = _harness_env(tmp_path)
    name = "FreehandHarnessTest-" + uuid.uuid4().hex
    env["FREEHAND_HARNESS_TASK"] = name
    _write_install(tmp_path, marker="live")
    try:
        _remove_task(name)
        result = _run("autostart", env=env)
        parsed = fields(result.stdout)
        assert result.returncode == 0, result.stdout + result.stderr
        assert parsed["STATUS"] == "ok"
        assert parsed["AUTOSTART"] in ("created", "updated")
        assert _task_exists(name)
        info = _task_info(name)
        assert str(tmp_path / "install" / "Freehand.exe") in info
        assert "LogonTrigger" in info
        again = _run("autostart", env=env)
        assert fields(again.stdout)["AUTOSTART"] == "updated"
    finally:
        _remove_task(name)


def _harness_env(tmp_path: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["FREEHAND_HOME"] = str(tmp_path / "home")
    env["FREEHAND_HARNESS_INSTALL"] = str(tmp_path / "install")
    env["FREEHAND_HARNESS_UNPACKED"] = str(tmp_path / "unpacked")
    env["FREEHAND_HARNESS_TASK"] = "FreehandHarnessTest-" + uuid.uuid4().hex
    startup = tmp_path / "startup"
    startup.mkdir()
    env["FREEHAND_HARNESS_STARTUP"] = str(startup)
    (tmp_path / "home").mkdir()
    return env


def _run(*args: str, env: dict[str, str], timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [PWSH, "-NoProfile", "-File", str(ROOT / "run.ps1"), *args],
        cwd=str(ROOT), capture_output=True, text=True, env=env, timeout=timeout,
    )


def _stub_exe() -> Path:
    system = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    for name in ("where.exe", "cmd.exe"):
        candidate = system / name
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("no stub executable")


def _write_layout(root: Path, marker: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    stub = _stub_exe()
    shutil.copy2(stub, root / "Freehand.exe")
    daemon_dir = root / "resources" / "freehand"
    daemon_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(stub, daemon_dir / "freehand.exe")
    (root / "marker.txt").write_text(marker, encoding="utf-8")


def _write_unpacked(tmp_path: Path, marker: str) -> None:
    _write_layout(tmp_path / "unpacked", marker)


def _write_install(tmp_path: Path, marker: str) -> None:
    _write_layout(tmp_path / "install", marker)


class _FakeService:
    def __init__(self, ping: dict, state: dict | None = None, post_status: int = 200):
        self.ping = ping
        self.state = state or {"sessions": [], "pinned": [], "projects": [], "no_project": {"sessions": []}}
        self.post_status = post_status
        self.httpd = None
        self.thread = None
        self.url = ""

    def __enter__(self):
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                path = self.path.split("?", 1)[0]
                if path == "/api/ping":
                    payload = parent.ping
                elif path == "/api/state":
                    payload = parent.state
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                body = b"{}"
                self.send_response(parent.post_status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{port}"
        return self

    def __exit__(self, *exc):
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
        if self.thread:
            self.thread.join(timeout=5)


def _write_web_json(tmp_path: Path, url: str) -> None:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    payload = {"url": f"{url}/?token=test-token", "token": "test-token"}
    (home / "web.json").write_text(json.dumps(payload), encoding="utf-8")


def _task_exists(name: str) -> bool:
    if not WINDOWS or not PWSH:
        return False
    result = subprocess.run(
        [PWSH, "-NoProfile", "-Command",
         f"if (Get-ScheduledTask -TaskName '{name}' -ErrorAction SilentlyContinue) {{ 'yes' }} else {{ 'no' }}"],
        capture_output=True, text=True, timeout=30,
    )
    return result.stdout.strip() == "yes"


def _task_info(name: str) -> str:
    result = subprocess.run(
        [PWSH, "-NoProfile", "-Command", f"Export-ScheduledTask -TaskName '{name}'"],
        capture_output=True, text=True, timeout=30,
    )
    return result.stdout + result.stderr


def _remove_task(name: str) -> None:
    if not WINDOWS or not PWSH or not name.startswith("FreehandHarnessTest"):
        return
    subprocess.run(
        [PWSH, "-NoProfile", "-Command",
         f"Unregister-ScheduledTask -TaskName '{name}' -Confirm:$false -ErrorAction SilentlyContinue"],
        capture_output=True, text=True, timeout=30,
    )
