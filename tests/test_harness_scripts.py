"""Local desktop harness scripts: idle checks, install replace, and logon autostart."""
from __future__ import annotations

import ctypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import xml.etree.ElementTree as ET

import pytest

from freehand.runtime import filelock


ROOT = Path(__file__).resolve().parents[1]
PWSH = shutil.which("pwsh")
WINDOWS = sys.platform == "win32"

_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000
_WAIT_TIMEOUT = 0x102
_ASSIGN_ACCESS = (
    _PROCESS_SET_QUOTA | _PROCESS_TERMINATE | _PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE
)
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9


class _JobBasicLimitInformation(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _JobIoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _JobExtendedLimitInformation(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JobBasicLimitInformation),
        ("IoInfo", _JobIoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


_WIN32 = None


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
        _cleanup_tasks(env["FREEHAND_HARNESS_TASK"])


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
        _cleanup_tasks(env["FREEHAND_HARNESS_TASK"])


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
        _cleanup_tasks(name)


@pytest.mark.skipif(not PWSH or not WINDOWS, reason="Scheduled tasks are a Windows logon feature")
def test_autostart_creates_the_logon_task_when_missing(tmp_path):
    env = _harness_env(tmp_path)
    name = "FreehandHarnessTest-" + uuid.uuid4().hex
    env["FREEHAND_HARNESS_TASK"] = name
    _write_install(tmp_path, marker="live")
    try:
        _cleanup_tasks(name)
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
        _cleanup_tasks(name)


@pytest.mark.skipif(not PWSH or not WINDOWS, reason="Windows harness scripts")
def test_update_launches_desktop_outside_the_callers_job_object(tmp_path):
    env = _harness_env(tmp_path)
    task_prefix = env["FREEHAND_HARNESS_TASK"]
    ping = {"busy": False, "warming": False, "version": "0.1.4", "build": "old", "pid": 1}
    _write_unpacked(tmp_path, marker="new", app_exe=_stub_exe(tmp_path, wait=True))
    _write_install(tmp_path, marker="old")
    app_exe = tmp_path / "install" / "Freehand.exe"
    shutil.copy2(_ping_exe(), app_exe)
    (tmp_path / "startup" / "Freehand.lnk").write_bytes(b"")
    stub = None
    sentinel = None
    update = None
    job = None
    pwsh_handle = None
    app_handle = None
    started_pid = ""
    try:
        with _FakeService(ping=ping) as svc:
            _write_web_json(tmp_path, svc.url)
            stub = subprocess.Popen(
                [str(app_exe), "-t", "127.0.0.1"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            probe = _run("status", env=env)
            probe_fields = fields(probe.stdout)
            assert probe.returncode == 0, probe.stdout + probe.stderr
            assert probe_fields["APP_RUNNING"] == "1"
            assert probe_fields["APP_PID"] == str(stub.pid)
            assert probe_fields["PING"] == "ok"
            job = _JobObject()
            sentinel = subprocess.Popen(
                [str(_ping_exe()), "-t", "127.0.0.1"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            sentinel_handle = _open_verified_process(sentinel.pid, _ASSIGN_ACCESS, _ping_exe())
            try:
                job.assign(sentinel_handle)
                assert job.contains(sentinel_handle) is True
            finally:
                _close_handle(sentinel_handle)
            update = subprocess.Popen(
                [PWSH, "-NoProfile", "-File", str(ROOT / "run.ps1"), "update", "-SkipBuild"],
                cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
            )
            pwsh_handle = _open_verified_process(update.pid, _ASSIGN_ACCESS, Path(PWSH))
            job.assign(pwsh_handle)
            assert job.contains(pwsh_handle) is True
            stdout, stderr = update.communicate(timeout=120)
        assert update.returncode == 0, stdout + stderr
        parsed = fields(stdout)
        assert parsed["STATUS"] == "ok"
        assert parsed["RESTART"] == "ok"
        assert parsed["WAS_RUNNING"] == "1"
        assert parsed["APP_RUNNING"] == "1"
        assert parsed["DAEMON_RUNNING"] == "0"
        assert parsed["DAEMON_PID"] == ""
        assert parsed["PING"] == "ok"
        assert parsed["AUTOSTART"] == "present"
        assert parsed["LAUNCH_MODE"] == "scheduled_task"
        started_pid = parsed["STARTED_PID"]
        assert started_pid.isdigit()
        _require_hidden_stub(app_exe, wait=True, pid=int(started_pid))
        assert int(started_pid) != stub.pid
        assert parsed["APP_PID"] == started_pid
        assert _task_names(task_prefix) == []

        app_handle = _open_verified_process(
            int(started_pid),
            _PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE | _PROCESS_TERMINATE,
            app_exe,
        )
        assert job.contains(app_handle) is False
        assert sentinel.poll() is None
        job.close()
        assert sentinel.wait(timeout=10) is not None
        assert _win32().WaitForSingleObject(app_handle, 500) == _WAIT_TIMEOUT
    finally:
        try:
            if job is not None and job.handle:
                try:
                    job.terminate()
                finally:
                    job.close()
            if app_handle:
                try:
                    _terminate_verified_handle(app_handle, app_exe)
                finally:
                    _close_handle(app_handle)
            _close_handle(pwsh_handle)
            for proc in (update, sentinel, stub):
                if proc is not None and proc.poll() is None:
                    proc.kill()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
        finally:
            try:
                _kill_processes_at(app_exe)
            finally:
                _cleanup_tasks(task_prefix)


@pytest.mark.skipif(not PWSH or not WINDOWS, reason="Windows harness scripts")
def test_failed_launch_removes_launch_task_and_keeps_autostart(tmp_path):
    env = _harness_env(tmp_path)
    task_name = env["FREEHAND_HARNESS_TASK"]
    ping = {"busy": False, "warming": False, "version": "0.1.4", "build": "old", "pid": 1}
    # * The windowless stub exits as soon as it records how Task Scheduler launched it.
    _write_unpacked(tmp_path, marker="new")
    _write_install(tmp_path, marker="old")
    app_exe = tmp_path / "install" / "Freehand.exe"
    shutil.copy2(_ping_exe(), app_exe)
    stub = None
    update = None
    observer = None
    try:
        auto = _run("autostart", env=env)
        assert auto.returncode == 0, auto.stdout + auto.stderr
        assert fields(auto.stdout)["AUTOSTART"] == "created"
        assert _task_exists(task_name)
        with _FakeService(ping=ping) as svc:
            _write_web_json(tmp_path, svc.url)
            stub = subprocess.Popen(
                [str(app_exe), "-t", "127.0.0.1"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            status = _run("status", env=env)
            status_fields = fields(status.stdout)
            assert status.returncode == 0, status.stdout + status.stderr
            assert status_fields["APP_RUNNING"] == "1"
            assert status_fields["APP_PID"] == str(stub.pid)
            observer = _start_launch_task_observer(task_name)
            update = subprocess.Popen(
                [PWSH, "-NoProfile", "-File", str(ROOT / "run.ps1"), "update", "-SkipBuild"],
                cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
            )
            observed, _ = observer.communicate(timeout=35)
            stdout, stderr = update.communicate(timeout=120)
        parsed = fields(stdout)
        assert update.returncode != 0, stdout + stderr
        assert parsed["STATUS"] == "failed"
        assert parsed["REASON"].strip() != ""
        _require_hidden_stub(app_exe, wait=False)
        remaining = _task_names(task_name)
        assert [name for name in remaining if name != task_name] == []
        assert task_name in remaining
        assert _task_exists(task_name)
        auto_xml = ET.fromstring(_task_xml(task_name))
        assert any(_local(el.tag) == "LogonTrigger" for el in auto_xml.iter())
        auto_execs = [el for el in auto_xml.iter() if _local(el.tag) == "Exec"]
        assert len(auto_execs) == 1
        assert _norm_path(_child_text(auto_execs[0], "Command")) == _norm_path(str(app_exe))

        observed_fields = fields(observed)
        launch_name = observed_fields.get("TASK_NAME", "")
        assert re.fullmatch(re.escape(task_name) + r"-Launch-[0-9a-fA-F]{8,}", launch_name), launch_name
        assert launch_name != task_name
        assert observed_fields.get("PRINCIPAL_LOGON_TYPE") == "Interactive"
        assert observed_fields.get("PRINCIPAL_RUN_LEVEL") == "Limited"
        launch_xml = _extract_marked_block(observed, "TASK_XML_BEGIN", "TASK_XML_END")
        _assert_launch_task_definition(launch_xml, tmp_path / "install")
    finally:
        try:
            for proc in (observer, update, stub):
                if proc is not None and proc.poll() is None:
                    proc.kill()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
        finally:
            try:
                _kill_processes_at(app_exe)
            finally:
                _cleanup_tasks(task_name)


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


def _ping_exe() -> Path:
    path = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "PING.EXE"
    if not path.is_file():
        raise FileNotFoundError("no ping executable")
    return path


_STUB_SOURCE = """using System;
using System.IO;
using System.Runtime.InteropServices;

public static class Program {
    [DllImport("kernel32.dll")] static extern IntPtr GetConsoleWindow();
    [DllImport("kernel32.dll")] static extern uint GetCurrentProcessId();
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr window);

    public static int Main() {
        try {
            IntPtr console = GetConsoleWindow();
            bool visible = console != IntPtr.Zero && IsWindowVisible(console);
            string path = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "console.receipt");
            string record = GetCurrentProcessId() + " MODE " + (visible ? "visible" : "hidden");
            File.WriteAllText(path + ".tmp", record, System.Text.Encoding.ASCII);
            File.Move(path + ".tmp", path);
            WAIT_STATEMENT
            return 0;
        } catch (Exception) {
            // ! An unhandled exception in a GUI executable can raise an interactive error dialog.
            return 1;
        }
    }
}
"""


def _require_gui_subsystem(exe: Path) -> None:
    # * The subsystem field has the same offset in PE32 and PE32+ optional headers.
    data = exe.read_bytes()
    pe = int.from_bytes(data[60:64], "little")
    optional = pe + 24
    if (data[:2] != b"MZ" or pe < 64 or data[pe:pe + 4] != b"PE\0\0"
            or int.from_bytes(data[pe + 20:pe + 22], "little") < 70
            or int.from_bytes(data[optional:optional + 2], "little") not in (0x10B, 0x20B)
            or data[optional + 68:optional + 70] != b"\x02\x00"):
        raise RuntimeError("Desktop stub requires a Windows GUI executable (PE subsystem 2)")


def _require_hidden_stub(exe: Path, *, wait: bool, pid: int | None = None) -> None:
    # * Scheduled actions are outside the pytest process tree, including the one that exits before discovery.
    _require_gui_subsystem(exe)
    receipt = exe.parent / "console.receipt"
    if wait:
        # * A running process can be discovered before the CLR enters Main and publishes the receipt.
        deadline = time.monotonic() + 5
        while not receipt.is_file() and time.monotonic() < deadline:
            time.sleep(0.025)
    try:
        record = receipt.read_text(encoding="ascii")
    except (OSError, UnicodeError):
        raise RuntimeError("Cannot read the desktop stub's console receipt") from None
    mode = "wait" if wait else "exit"
    match = re.fullmatch(rf"([1-9][0-9]*) {mode} hidden", record)
    if not match or (pid is not None and int(match[1]) != pid):
        raise RuntimeError("Missing or invalid hidden-console receipt from the desktop stub")


def _stub_exe(tmp_path: Path, *, wait: bool = False) -> Path:
    # * Interactive scheduled actions cannot inherit the caller's CREATE_NO_WINDOW flag.
    mode = "wait" if wait else "exit"
    stub_dir = tmp_path / "stub" / mode
    stub_dir.mkdir(parents=True, exist_ok=True)
    source = stub_dir / "FreehandStub.cs"
    exe = stub_dir / "FreehandStub.exe"
    if exe.is_file():
        _require_gui_subsystem(exe)
        return exe
    pause = "System.Threading.Thread.Sleep(System.Threading.Timeout.Infinite);" if wait else ""
    source.write_text(_STUB_SOURCE.replace("MODE", mode).replace("WAIT_STATEMENT", pause), encoding="ascii")
    result = subprocess.run(
        [
            str(_csharp_compiler()), "/nologo", "/target:winexe",
            "/out:FreehandStub.exe", "FreehandStub.cs",
        ],
        cwd=str(stub_dir), capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert exe.is_file()
    _require_gui_subsystem(exe)
    return exe


def _csharp_compiler() -> Path:
    system = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    for framework in ("Framework64", "Framework"):
        candidate = system / "Microsoft.NET" / framework / "v4.0.30319" / "csc.exe"
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("no C# compiler for the inert desktop stub")


def _write_layout(root: Path, marker: str, app_exe: Path | None = None) -> None:
    root.mkdir(parents=True, exist_ok=True)
    stub = _stub_exe(root.parent)
    shutil.copy2(app_exe or stub, root / "Freehand.exe")
    daemon_dir = root / "resources" / "freehand"
    daemon_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(stub, daemon_dir / "freehand.exe")
    (root / "marker.txt").write_text(marker, encoding="utf-8")


def _write_unpacked(tmp_path: Path, marker: str, app_exe: Path | None = None) -> None:
    _write_layout(tmp_path / "unpacked", marker, app_exe)


def _write_install(tmp_path: Path, marker: str, app_exe: Path | None = None) -> None:
    _write_layout(tmp_path / "install", marker, app_exe)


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


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _task_exists(name: str) -> bool:
    if not WINDOWS or not PWSH:
        return False
    guard = _ps_quote(name)
    script = (
        "$ErrorActionPreference = 'Stop'; "
        f"try {{ $task = Get-ScheduledTask -TaskName {guard} -ErrorAction Stop; "
        "if ($null -ne $task) { Write-Output 'yes' } else { Write-Output 'no' } } "
        "catch { if ($_.CategoryInfo.Category -eq 'ObjectNotFound') { Write-Output 'no' } "
        "else { [Console]::Error.WriteLine($_.Exception.Message); exit 1 } }"
    )
    result = subprocess.run(
        [PWSH, "-NoProfile", "-Command", script],
        capture_output=True, text=True, timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Get-ScheduledTask failed for {name!r}: "
            f"exit={result.returncode} stdout={result.stdout!r} stderr={result.stderr!r}"
        )
    answer = result.stdout.strip()
    if answer not in ("yes", "no"):
        raise RuntimeError(
            f"Get-ScheduledTask returned an unexpected answer for {name!r}: "
            f"exit={result.returncode} stdout={result.stdout!r} stderr={result.stderr!r}"
        )
    return answer == "yes"


def _task_info(name: str) -> str:
    result = subprocess.run(
        [PWSH, "-NoProfile", "-Command", f"Export-ScheduledTask -TaskName '{name}'"],
        capture_output=True, text=True, timeout=30,
    )
    return result.stdout + result.stderr


def _remove_task(name: str) -> None:
    if not WINDOWS or not PWSH or not name.startswith("FreehandHarnessTest"):
        return
    guard = _ps_quote(name)
    script = (
        "$ErrorActionPreference = 'Stop'; "
        f"try {{ $task = Get-ScheduledTask -TaskName {guard} -ErrorAction Stop; "
        "if ($null -ne $task) { "
        "Unregister-ScheduledTask -InputObject $task -Confirm:$false -ErrorAction Stop } } "
        "catch { if ($_.CategoryInfo.Category -eq 'ObjectNotFound') { exit 0 } "
        "else { [Console]::Error.WriteLine($_.Exception.Message); exit 1 } }"
    )
    result = subprocess.run(
        [PWSH, "-NoProfile", "-Command", script],
        capture_output=True, text=True, timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Unregister-ScheduledTask failed for {name!r}: "
            f"exit={result.returncode} stdout={result.stdout!r} stderr={result.stderr!r}"
        )


def _task_names(prefix: str) -> list[str]:
    if not WINDOWS or not PWSH:
        return []
    guard = _ps_quote(prefix)
    script = (
        "$ErrorActionPreference = 'Stop'; "
        f"try {{ $tasks = @(Get-ScheduledTask -TaskName ({guard} + '*') -ErrorAction Stop); "
        "foreach ($task in $tasks) { Write-Output $task.TaskName } } "
        "catch { [Console]::Error.WriteLine($_.Exception.Message); exit 1 }"
    )
    result = subprocess.run(
        [PWSH, "-NoProfile", "-Command", script],
        capture_output=True, text=True, timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Get-ScheduledTask enumeration failed for {prefix!r}: "
            f"exit={result.returncode} stdout={result.stdout!r} stderr={result.stderr!r}"
        )
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _remove_tasks_with_prefix(prefix: str) -> None:
    if not WINDOWS or not PWSH or not prefix.startswith("FreehandHarnessTest"):
        return
    guard = _ps_quote(prefix)
    script = (
        "$ErrorActionPreference = 'Stop'; "
        f"$tasks = @(Get-ScheduledTask -TaskName ({guard} + '*') -ErrorAction Stop); "
        "foreach ($task in $tasks) { "
        "Unregister-ScheduledTask -InputObject $task -Confirm:$false -ErrorAction Stop }; "
        "exit 0"
    )
    result = subprocess.run(
        [PWSH, "-NoProfile", "-Command", script],
        capture_output=True, text=True, timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Scheduled task prefix cleanup failed for {prefix!r}: "
            f"exit={result.returncode} stdout={result.stdout!r} stderr={result.stderr!r}"
        )


def _cleanup_tasks(prefix: str) -> None:
    if not WINDOWS or not PWSH or not prefix.startswith("FreehandHarnessTest"):
        return
    try:
        names = _task_names(prefix)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        _remove_tasks_with_prefix(prefix)
        raise
    errors: list[str] = []
    for name in names:
        try:
            _remove_task(name)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            errors.append(f"{name}: {exc}")
    remaining = _task_names(prefix)
    if errors or remaining:
        details = []
        if errors:
            details.append("removal failed: " + "; ".join(errors))
        if remaining:
            details.append(f"tasks remain after cleanup: {remaining!r}")
        raise RuntimeError(f"Cleanup failed for prefix {prefix!r}: " + ", ".join(details))


def _task_xml(name: str) -> str:
    escaped = name.replace("'", "''")
    result = subprocess.run(
        [PWSH, "-NoProfile", "-Command", f"Export-ScheduledTask -TaskName '{escaped}'"],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout.strip()


def _start_launch_task_observer(task_prefix: str, timeout_seconds: float = 25) -> subprocess.Popen[str]:
    prefix = task_prefix.replace("'", "''")
    script = (
        "$prefix = '%s'; "
        "$deadline = (Get-Date).AddSeconds(%s); "
        "$name = $null; "
        "while (-not $name -and (Get-Date) -lt $deadline) { "
        "$task = Get-ScheduledTask -TaskName ($prefix + '-Launch-*') -ErrorAction SilentlyContinue | "
        "Select-Object -First 1; "
        "if ($task) { $name = $task.TaskName } else { Start-Sleep -Milliseconds 100 } }; "
        "if ($name) { Write-Output ('TASK_NAME=' + $name); "
        "$task = Get-ScheduledTask -TaskName $name; "
        "Write-Output ('PRINCIPAL_LOGON_TYPE=' + $task.Principal.LogonType); "
        "Write-Output ('PRINCIPAL_RUN_LEVEL=' + $task.Principal.RunLevel); "
        "Write-Output 'TASK_XML_BEGIN'; Export-ScheduledTask -TaskName $name; "
        "Write-Output 'TASK_XML_END' }"
    ) % (prefix, timeout_seconds)
    return subprocess.Popen(
        [PWSH, "-NoProfile", "-Command", script],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )


def _extract_marked_block(text: str, start: str, end: str) -> str:
    _, found, rest = text.partition(start)
    assert found, f"missing marker {start}"
    block, closed, _ = rest.partition(end)
    assert closed, f"missing marker {end}"
    return block.strip()


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child_text(parent: ET.Element, name: str) -> str | None:
    for child in parent:
        if _local(child.tag) == name:
            return (child.text or "").strip()
    return None


def _norm_path(value: str | None) -> str:
    assert value is not None, "missing path value"
    cleaned = value.strip().strip('"')
    assert cleaned, "empty path value"
    return os.path.normcase(os.path.normpath(cleaned))


def _assert_launch_task_definition(xml_text: str, install_root: Path) -> None:
    root = ET.fromstring(xml_text)
    trigger_nodes = [el for el in root.iter() if _local(el.tag).endswith("Trigger")]
    assert trigger_nodes == []
    principals = [el for el in root.iter() if _local(el.tag) == "Principal"]
    assert len(principals) == 1
    assert _child_text(principals[0], "LogonType") == "InteractiveToken"
    assert _child_text(principals[0], "RunLevel") in (None, "LeastPrivilege")
    setting_names = (
        "ExecutionTimeLimit", "DisallowStartIfOnBatteries", "StopIfGoingOnBatteries", "StopOnIdleEnd"
    )
    settings = {}
    for el in root.iter():
        local = _local(el.tag)
        if local in setting_names:
            settings[local] = (el.text or "").strip()
    assert settings.get("ExecutionTimeLimit") == "PT0S"
    assert settings.get("DisallowStartIfOnBatteries") == "false"
    assert settings.get("StopIfGoingOnBatteries") == "false"
    assert settings.get("StopOnIdleEnd") == "false"
    execs = [el for el in root.iter() if _local(el.tag) == "Exec"]
    assert len(execs) == 1
    expected = install_root / "Freehand.exe"
    assert _norm_path(_child_text(execs[0], "Command")) == _norm_path(str(expected))
    assert _norm_path(_child_text(execs[0], "WorkingDirectory")) == _norm_path(str(install_root))


def _win32():
    global _WIN32
    if _WIN32 is None:
        dll = ctypes.WinDLL("kernel32", use_last_error=True)
        dll.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        dll.CreateJobObjectW.restype = ctypes.c_void_p
        dll.SetInformationJobObject.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32,
        ]
        dll.SetInformationJobObject.restype = ctypes.c_int
        dll.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        dll.AssignProcessToJobObject.restype = ctypes.c_int
        dll.IsProcessInJob.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
        dll.IsProcessInJob.restype = ctypes.c_int
        dll.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        dll.TerminateJobObject.restype = ctypes.c_int
        dll.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        dll.OpenProcess.restype = ctypes.c_void_p
        dll.QueryFullProcessImageNameW.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_wchar), ctypes.POINTER(ctypes.c_uint32),
        ]
        dll.QueryFullProcessImageNameW.restype = ctypes.c_int
        dll.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        dll.TerminateProcess.restype = ctypes.c_int
        dll.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        dll.WaitForSingleObject.restype = ctypes.c_uint32
        dll.CloseHandle.argtypes = [ctypes.c_void_p]
        dll.CloseHandle.restype = ctypes.c_int
        _WIN32 = dll
    return _WIN32


class _JobObject:
    def __init__(self):
        self._api = _win32()
        self.handle = self._api.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        info = _JobExtendedLimitInformation()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = self._api.SetInformationJobObject(
            self.handle, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(info), ctypes.sizeof(info)
        )
        if not ok:
            error = ctypes.get_last_error()
            self.close()
            raise ctypes.WinError(error)

    def assign(self, process_handle) -> None:
        if not self._api.AssignProcessToJobObject(self.handle, process_handle):
            raise ctypes.WinError(ctypes.get_last_error())

    def contains(self, process_handle) -> bool:
        result = ctypes.c_int(0)
        if not self._api.IsProcessInJob(process_handle, self.handle, ctypes.byref(result)):
            raise ctypes.WinError(ctypes.get_last_error())
        return bool(result.value)

    def terminate(self, exit_code: int = 1) -> None:
        if self.handle and not self._api.TerminateJobObject(self.handle, exit_code):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self) -> None:
        if self.handle:
            self._api.CloseHandle(self.handle)
            self.handle = None


def _open_process(pid: int, access: int) -> int:
    handle = _win32().OpenProcess(access, False, int(pid))
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


def _close_handle(handle) -> None:
    if handle:
        _win32().CloseHandle(handle)


def _process_image_path(handle) -> str | None:
    if not WINDOWS or not handle:
        return None
    size = ctypes.c_uint32(32768)
    buffer = ctypes.create_unicode_buffer(size.value)
    ok = _win32().QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size))
    if not ok:
        return None
    return buffer.value or None


def _process_image_matches(handle, expected_exe: Path) -> bool:
    actual = _process_image_path(handle)
    return actual is not None and _norm_path(actual) == _norm_path(str(expected_exe))


def _open_verified_process(pid: int, access: int, expected_exe: Path) -> int:
    handle = _open_process(pid, access | _PROCESS_QUERY_LIMITED_INFORMATION)
    actual = _process_image_path(handle)
    if actual is None or _norm_path(actual) != _norm_path(str(expected_exe)):
        _close_handle(handle)
        raise AssertionError(f"process {pid} image {actual!r} does not match {expected_exe}")
    return handle


def _terminate_verified_handle(handle, expected_exe: Path) -> None:
    if not WINDOWS or not handle or not _process_image_matches(handle, expected_exe):
        return
    _win32().TerminateProcess(handle, 1)


def _terminate_verified_pid(pid: int, expected_exe: Path) -> None:
    if not WINDOWS or pid <= 0:
        return
    api = _win32()
    handle = api.OpenProcess(
        _PROCESS_QUERY_LIMITED_INFORMATION | _PROCESS_TERMINATE, False, int(pid)
    )
    if not handle:
        return
    try:
        _terminate_verified_handle(handle, expected_exe)
    finally:
        api.CloseHandle(handle)


def _kill_processes_at(exe_path: Path) -> None:
    if not WINDOWS or not PWSH:
        return
    wanted = str(exe_path).replace("'", "''")
    script = (
        "$wanted = [System.IO.Path]::GetFullPath('%s'); "
        "Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and "
        "([System.IO.Path]::GetFullPath($_.ExecutablePath) -eq $wanted) } | "
        "ForEach-Object { $_.ProcessId }"
    ) % wanted
    result = subprocess.run(
        [PWSH, "-NoProfile", "-Command", script],
        capture_output=True, text=True, timeout=30,
    )
    if result.returncode != 0:
        return
    for line in result.stdout.splitlines():
        pid = line.strip()
        if pid.isdigit():
            _terminate_verified_pid(int(pid), exe_path)


@pytest.mark.skipif(not PWSH or not WINDOWS, reason="Windows harness scripts")
def test_update_lease_force_unknown_and_forced_shutdown(tmp_path):
    """Active leases block update, -Force only overrides confirmed work, and unknown state always blocks."""
    lease_sid = "sid"

    def hold_lease(env: dict[str, str]):
        sessions = Path(env["FREEHAND_HOME"]) / "sessions"
        session_dir = sessions / lease_sid
        session_dir.mkdir(parents=True, exist_ok=True)
        return filelock.hold(filelock.session_lock_path(session_dir), blocking=True)

    case_a = tmp_path / "a"
    case_a.mkdir()
    env_a = _harness_env(case_a)
    _write_unpacked(case_a, marker="new")
    _write_install(case_a, marker="old")
    ping = {"busy": False, "warming": False, "version": "0.1.4", "build": "old", "pid": 1}
    with hold_lease(env_a), _FakeService(ping=ping) as svc:
        _write_web_json(case_a, svc.url)
        result = _run("update", "-SkipBuild", "-NoRestart", env=env_a)
    parsed = fields(result.stdout)
    assert result.returncode == 2, result.stdout + result.stderr
    assert parsed["STATUS"] == "busy" and parsed["BUSY_REASON"] == "session"
    assert parsed["ACTIVE_SESSIONS"] == lease_sid and int(parsed["LEASE_BUSY"]) >= 1
    assert parsed["FORCE"] == "0" and "FORCE_SCOPE" not in parsed
    assert (case_a / "install" / "marker.txt").read_text(encoding="utf-8") == "old"

    case_b = tmp_path / "b"
    case_b.mkdir()
    env_b = _harness_env(case_b)
    sessions = Path(env_b["FREEHAND_HOME"]) / "sessions"
    helper = ROOT / "src" / "freehand" / "runtime" / "filelock.py"
    empty = subprocess.run([sys.executable, "-IB", str(helper), str(sessions)],
                           capture_output=True, text=True, timeout=30)
    assert empty.returncode == 0 and json.loads(empty.stdout) == {"busy": []}
    assert not sessions.exists()
    with hold_lease(env_b):
        (sessions / "other").mkdir()
        probe = subprocess.run([sys.executable, "-IB", str(helper), str(sessions)],
                               capture_output=True, text=True, timeout=30)
        assert probe.returncode == 0 and json.loads(probe.stdout) == {"busy": [lease_sid]}
        assert not filelock.session_lock_path(sessions / "other").exists()
        assert filelock.session_lock_path(sessions / lease_sid).is_file()

    case_c = tmp_path / "c"
    case_c.mkdir()
    env_c = _harness_env(case_c)
    _write_unpacked(case_c, marker="new")
    _write_install(case_c, marker="old")
    long_stub = _stub_exe(case_c, wait=True)
    daemon_exe = case_c / "install" / "resources" / "freehand" / "freehand.exe"
    shutil.copy2(long_stub, daemon_exe)
    daemon = subprocess.Popen([str(daemon_exe), "web", "--daemon"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        _require_hidden_stub(daemon_exe, wait=True, pid=daemon.pid)
        with hold_lease(env_c), _FakeService(ping=ping, post_status=409) as svc:
            _write_web_json(case_c, svc.url)
            result = _run("update", "-SkipBuild", "-Force", env=env_c)
        parsed = fields(result.stdout)
        assert result.returncode == 0, result.stdout + result.stderr
        assert parsed["STATUS"] == "ok" and parsed["FORCE"] == "1"
        assert parsed["FORCE_SCOPE"] == "installed-app-and-daemon-only"
        assert parsed["SHUTDOWN"] == "forced"
        assert (case_c / "install" / "marker.txt").read_text(encoding="utf-8") == "new"
        assert daemon.wait(timeout=5) is not None
    finally:
        if daemon.poll() is None:
            daemon.kill()
            daemon.wait(timeout=5)
        _cleanup_tasks(env_c["FREEHAND_HARNESS_TASK"])

    for label in ("bad-web", "bad-probe"):
        case_d = tmp_path / label
        case_d.mkdir()
        env_d = _harness_env(case_d)
        _write_unpacked(case_d, marker="new")
        _write_install(case_d, marker="old", app_exe=_stub_exe(case_d, wait=True))
        app = subprocess.Popen([str(case_d / "install" / "Freehand.exe")],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            _require_hidden_stub(case_d / "install" / "Freehand.exe", wait=True, pid=app.pid)
            if label == "bad-web":
                _write_web_json(case_d, "http://127.0.0.1:1")
                (Path(env_d["FREEHAND_HOME"]) / "web.json").write_text("{not json", encoding="utf-8")
                result = _run("update", "-SkipBuild", "-NoRestart", "-Force", env=env_d)
            else:
                with _FakeService(ping=ping) as svc:
                    _write_web_json(case_d, svc.url)
                    (Path(env_d["FREEHAND_HOME"]) / "sessions").write_text("not a directory", encoding="utf-8")
                    result = _run("update", "-SkipBuild", "-NoRestart", "-Force", env=env_d)
            parsed = fields(result.stdout)
            assert result.returncode == 2, result.stdout + result.stderr
            assert parsed["STATUS"] == "busy" and parsed["BUSY_REASON"] == "unknown"
            assert (case_d / "install" / "marker.txt").read_text(encoding="utf-8") == "old"
        finally:
            app.terminate()
            app.wait(timeout=5)
