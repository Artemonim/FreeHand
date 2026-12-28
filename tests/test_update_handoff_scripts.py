"""Task Scheduler bridge and run.ps1 boundary tests with real cmdlets fully isolated from the host."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid

import pytest


ROOT = Path(__file__).resolve().parents[1]
PWSH = shutil.which("pwsh")
WINDOWS = sys.platform == "win32"
pytestmark = [
    pytest.mark.skipif(not WINDOWS or not PWSH, reason="Windows PowerShell boundary tests"),
]


_SCHEDULER_WRAPPER = r'''
param(
    [Parameter(Mandatory)][string]$Bridge,
    [Parameter(Mandatory)][string]$Operation,
    [string]$RequestId,
    [string]$Interpreter
)
Import-Module Microsoft.PowerShell.Management -ErrorAction Stop
Import-Module Microsoft.PowerShell.Utility -ErrorAction Stop
$PSModuleAutoLoadingPreference = 'None'
$ErrorActionPreference = 'Stop'
$logFile = Join-Path $env:TEST_SCHED_LOG_DIR 'scheduler-calls.jsonl'

function Write-Call([string]$Kind, $Data) {
    $obj = [ordered]@{ kind = $Kind; data = $Data }
    $line = ($obj | ConvertTo-Json -Depth 8 -Compress) + "`n"
    [IO.File]::AppendAllText($logFile, $line, [Text.UTF8Encoding]::new($false))
}

function New-ScheduledTaskPrincipal {
    param([string]$UserId, $LogonType, $RunLevel)
    Write-Call 'principal' ([ordered]@{ user = $UserId; logon = [string]$LogonType; level = [string]$RunLevel })
    return [pscustomobject]@{ UserId = $UserId; LogonType = $LogonType; RunLevel = $RunLevel }
}
function New-ScheduledTaskSettingsSet {
    param(
        [switch]$AllowStartIfOnBatteries, [switch]$DontStopIfGoingOnBatteries, [switch]$DontStopOnIdleEnd,
        $MultipleInstances, [TimeSpan]$ExecutionTimeLimit
    )
    Write-Call 'settings' ([ordered]@{
        multiple = [string]$MultipleInstances; limit_ticks = $ExecutionTimeLimit.Ticks
    })
    return [pscustomobject]@{ MultipleInstances = $MultipleInstances; ExecutionTimeLimit = $ExecutionTimeLimit }
}
function New-ScheduledTaskAction {
    param([string]$Execute, [string]$Argument, [string]$WorkingDirectory)
    Write-Call 'action' ([ordered]@{ execute = $Execute; argument = $Argument; cwd = $WorkingDirectory })
    return [pscustomobject]@{ Execute = $Execute; Arguments = $Argument; WorkingDirectory = $WorkingDirectory }
}
function Register-ScheduledTask {
    param($TaskName, $Action, $Principal, $Settings)
    Write-Call 'register' ([ordered]@{
        name = $TaskName; bound = @($PSBoundParameters.Keys); action = $Action; principal = $Principal
    })
    return [pscustomobject]@{
        TaskName = $TaskName; TaskPath = '\'; Action = $Action; Actions = @($Action); Principal = $Principal
    }
}
function Start-ScheduledTask {
    param($InputObject)
    Write-Call 'start' ([ordered]@{ name = $InputObject.TaskName })
    if ($env:TEST_SCHEDULER_FAIL_START -eq '1') { throw 'Simulated Start-ScheduledTask refusal.' }
}
function Get-ScheduledTask {
    param([string]$TaskPath)
    Write-Call 'get' ([ordered]@{ path = $TaskPath })
    $existingFile = Join-Path $env:TEST_SCHED_LOG_DIR 'existing.json'
    if (Test-Path -LiteralPath $existingFile) {
        $items = @(Get-Content -LiteralPath $existingFile -Raw | ConvertFrom-Json)
        return $items
    }
    return @()
}
function Unregister-ScheduledTask {
    param($InputObject, [switch]$Confirm)
    Write-Call 'unregister' ([ordered]@{ name = $InputObject.TaskName; confirm = [bool]$Confirm })
}

$bound = @{ Operation = $Operation }
if ($RequestId) { $bound['RequestId'] = $RequestId }
if ($Interpreter) { $bound['Interpreter'] = $Interpreter }
try {
    & $Bridge @bound
} catch {
    [IO.File]::WriteAllText((Join-Path $env:TEST_SCHED_LOG_DIR 'error-type.txt'), $_.Exception.GetType().FullName)
    throw
}
'''


def _isolated_env(tmp_path: Path) -> tuple[dict[str, str], Path]:
    profile = tmp_path / "profile"
    local = tmp_path / "local"
    roaming = tmp_path / "roaming"
    empty_modules = tmp_path / "empty-modules"
    for path in (profile, local, roaming, empty_modules):
        path.mkdir(parents=True, exist_ok=True)
    log_dir = tmp_path / "sched-log"
    log_dir.mkdir(exist_ok=True)
    env = {
        "SystemRoot": os.environ.get("SystemRoot", r"C:\Windows"),
        "WINDIR": os.environ.get("WINDIR", r"C:\Windows"),
        "TEMP": str(tmp_path / "temp"), "TMP": str(tmp_path / "temp"),
        "HOME": str(profile), "USERPROFILE": str(profile), "LOCALAPPDATA": str(local), "APPDATA": str(roaming),
        "FREEHAND_HOME": str(tmp_path / "fh-home"),
        "PSModulePath": os.environ.get("PSModulePath", ""),
        "PATH": os.environ.get("PATH", ""), "TEST_SCHED_LOG_DIR": str(log_dir),
        "PATHEXT": ".COM;.EXE;.BAT;.CMD",
    }
    (tmp_path / "temp").mkdir(exist_ok=True)
    return env, log_dir


def _run_bridge(
    tmp_path: Path, operation: str, *, request_id: str | None = None,
    interpreter: Path | None = None, bridge: Path | None = None,
    fail_start: bool = False, existing: dict | None = None, extra_env: dict[str, str] | None = None,
):
    env, log_dir = _isolated_env(tmp_path)
    poison_bin = tmp_path / "poison-bin"
    poison_bin.mkdir(exist_ok=True)
    npm_marker = tmp_path / "npm-called.txt"
    uv_marker = tmp_path / "uv-called.txt"
    (poison_bin / "npm.cmd").write_text(
        f'@echo off\r\necho called > "{npm_marker}"\r\nexit /b 99\r\n', encoding="ascii",
    )
    (poison_bin / "uv.cmd").write_text(f'@echo off\r\necho called > "{uv_marker}"\r\nexit /b 99\r\n', encoding="ascii")
    env["PATH"] = str(poison_bin) + os.pathsep + env["PATH"]
    for extra_name in ("error-type.txt",):
        extra_path = log_dir / extra_name
        if extra_path.exists():
            extra_path.unlink()
    log_file = log_dir / "scheduler-calls.jsonl"
    if log_file.exists():
        log_file.unlink()
    req = request_id or uuid.uuid4().hex
    interp = interpreter or (tmp_path / "runtime" / "pythonw.exe")
    interp.parent.mkdir(parents=True, exist_ok=True)
    interp.touch(exist_ok=True)
    if existing is not None:
        (log_dir / "existing.json").write_text(json.dumps(existing), encoding="utf-8")
    elif (log_dir / "existing.json").exists():
        (log_dir / "existing.json").unlink()
    if fail_start:
        env["TEST_SCHEDULER_FAIL_START"] = "1"
    if extra_env:
        for key, value in extra_env.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
    wrapper = tmp_path / "scheduler_wrapper.ps1"
    wrapper.write_text(_SCHEDULER_WRAPPER, encoding="utf-8")
    cwd = tmp_path / "repo-cwd"
    cwd.mkdir(parents=True, exist_ok=True)
    target = str(bridge or (ROOT / "tools/update_handoff.ps1"))
    cmd = [
        str(PWSH), "-NoProfile", "-NonInteractive", "-File", str(wrapper),
        "-Bridge", target, "-Operation", operation,
    ]
    if request_id is not None or operation in ("register", "remove"):
        cmd += ["-RequestId", req]
    cmd += ["-Interpreter", str(interp)]
    result = subprocess.run(
        cmd, cwd=str(cwd), env=env, capture_output=True, text=True, encoding="utf-8", timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    calls = []
    if log_file.exists():
        calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    context = _current_identity(env, cwd)
    context["npm_marker"] = str(npm_marker)
    context["uv_marker"] = str(uv_marker)
    err_file = log_dir / "error-type.txt"
    context["error_type"] = err_file.read_text(encoding="utf-8") if err_file.exists() else ""
    return result, calls, req, interp, cwd, context


def _current_identity(env: dict[str, str], cwd: Path) -> dict[str, str]:
    script = (
        "$id = [Security.Principal.WindowsIdentity]::GetCurrent(); "
        "[Console]::Out.Write($id.User.Value)"
    )
    out = subprocess.run(
        [str(PWSH), "-NoProfile", "-NonInteractive", "-Command", script],
        cwd=str(cwd), env=env, capture_output=True, text=True, timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return {"sid": out.stdout.strip()}


def _expected_arguments(profile: Path, request_id: str) -> str:
    file = profile / ".freehand-update" / request_id / "tools/update_handoff.py"
    return f'-ISB "{file}" worker --id {request_id}'


def _valid_task(sid: str, req: str, interp: Path, cwd: Path, profile: Path) -> dict:
    return {
        "TaskName": f"Freehand-Update-{req}", "TaskPath": "\\",
        "Actions": [{
            "Execute": str(interp), "Arguments": _expected_arguments(profile, req),
            "WorkingDirectory": str(cwd),
        }],
        "Principal": {"UserId": sid},
    }


def test_scheduler_register_is_interactive_limited_demand_only_and_starts_once(tmp_path):
    env, _ = _isolated_env(tmp_path)
    profile = Path(env["USERPROFILE"])
    result, calls, req, interp, cwd, ctx = _run_bridge(tmp_path, "register")
    assert result.returncode == 0, result.stderr

    kinds = [c["kind"] for c in calls]
    assert kinds.count("register") == 1 and kinds.count("start") == 1 and kinds.count("unregister") == 0
    assert "action" in kinds and "principal" in kinds and "settings" in kinds
    action = next(c["data"] for c in calls if c["kind"] == "action")
    principal = next(c["data"] for c in calls if c["kind"] == "principal")
    settings = next(c["data"] for c in calls if c["kind"] == "settings")
    register = next(c["data"] for c in calls if c["kind"] == "register")

    assert principal == {"user": ctx["sid"], "logon": "Interactive", "level": "Limited"}
    assert action["execute"] == str(interp)
    assert action["argument"] == _expected_arguments(profile, req)
    assert Path(action["cwd"]).resolve() == cwd.resolve()
    assert settings["multiple"] == "IgnoreNew" and settings["limit_ticks"] == 0
    assert "Trigger" not in register["bound"]
    assert register["name"] == f"Freehand-Update-{req}"


def test_scheduler_start_failure_unregisters_task_and_propagates_error(tmp_path):
    result, calls, req, _, _, _ = _run_bridge(tmp_path, "register", fail_start=True)
    assert result.returncode != 0
    kinds = [c["kind"] for c in calls]
    assert kinds.count("register") == 1 and kinds.count("start") == 1 and kinds.count("unregister") == 1
    unregister = next(c["data"] for c in calls if c["kind"] == "unregister")
    assert unregister == {"name": f"Freehand-Update-{req}", "confirm": False}


def test_scheduler_remove_verifies_exact_binding_before_unregistering(tmp_path):
    env, _ = _isolated_env(tmp_path)
    profile = Path(env["USERPROFILE"])
    # Compute expected working directory first from a benign registration run.
    _, _, req, interp, cwd, ctx = _run_bridge(tmp_path, "register")
    valid = _valid_task(ctx["sid"], req, interp, cwd, profile)

    result, calls, *_ = _run_bridge(tmp_path, "remove", request_id=req, interpreter=interp, existing=valid)
    assert result.returncode == 0, result.stderr
    assert sum(1 for c in calls if c["kind"] == "unregister") == 1

    other_sid = ctx["sid"][:-1] + ("0" if ctx["sid"][-1] != "0" else "1")
    variants = {}
    bad_arg = json.loads(json.dumps(valid))
    bad_arg["Actions"][0]["Arguments"] += " --extra"
    variants["wrong_arguments"] = bad_arg
    bad_cwd = json.loads(json.dumps(valid))
    bad_cwd["Actions"][0]["WorkingDirectory"] = str(tmp_path / "other-dir")
    variants["wrong_cwd"] = bad_cwd
    bad_owner = json.loads(json.dumps(valid))
    bad_owner["Principal"]["UserId"] = other_sid
    variants["wrong_owner"] = bad_owner
    bad_exe = json.loads(json.dumps(valid))
    bad_exe["Actions"][0]["Execute"] = str(tmp_path / "other-pythonw.exe")
    variants["wrong_execute"] = bad_exe
    extra_action = json.loads(json.dumps(valid))
    extra_action["Actions"] = [valid["Actions"][0], valid["Actions"][0]]
    variants["two_actions"] = extra_action

    for name, task in variants.items():
        # * Same profile/cwd as `valid`: rejection must come from the single mutated field, not environment drift.
        r, cs, *_ = _run_bridge(tmp_path, "remove", request_id=req, interpreter=interp, existing=task)
        assert r.returncode != 0, name
        assert not [c for c in cs if c["kind"] == "unregister"], name

    # Missing task is already clean: no removal and no error.
    r, cs, *_ = _run_bridge(tmp_path / "absent", "remove", request_id=req, interpreter=interp, existing=None)
    assert r.returncode == 0 and not [c for c in cs if c["kind"] == "unregister"]


def _write_staged_bridge(tmp_path: Path, status: str = "applying", phase: str = "build") -> tuple[Path, dict[str, str]]:
    profile = tmp_path / "profile"
    req = uuid.uuid4().hex
    snapshot = profile / ".freehand-update" / req
    tools = snapshot / "tools"
    tools.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ROOT / "tools/update_handoff.ps1", tools / "update_handoff.ps1")
    shutil.copyfile(ROOT / "build.ps1", snapshot / "build.ps1")
    (snapshot / "state.json").write_text(
        json.dumps({"id": req, "status": status, "phase": phase}), encoding="utf-8",
    )
    return tools / "update_handoff.ps1", {"req": req}


@pytest.mark.parametrize("operation", ["build", "sync", "install", "restart"])
def test_bridge_mutating_operations_refuse_direct_checkout_and_wrong_phase(tmp_path, operation: str):
    # Direct checkout invocation has no staged request directory.
    r, cs, _, _, _, ctx = _run_bridge(tmp_path / "direct", operation)
    assert r.returncode != 0 and ctx["error_type"] == "System.Management.Automation.RuntimeException"
    assert not Path(ctx["npm_marker"]).exists() and not Path(ctx["uv_marker"]).exists()
    assert not [c for c in cs if c["kind"] in ("register", "start")]

    # Staged snapshot without owning this exact applying phase also refuses before any switch body runs.
    bridge, _meta = _write_staged_bridge(tmp_path / "mismatch", status="waiting", phase=operation)
    r2, cs2, _, _, _, ctx2 = _run_bridge(tmp_path / "mismatch", operation, bridge=bridge)
    assert r2.returncode != 0 and ctx2["error_type"] == "System.Management.Automation.RuntimeException"
    assert not Path(ctx2["npm_marker"]).exists() and not Path(ctx2["uv_marker"]).exists()
    assert not [c for c in cs2 if c["kind"] in ("register", "start")]


@pytest.mark.parametrize("env_key", [
    "FREEHAND_HARNESS_INSTALL", "FREEHAND_HARNESS_TASK", "FREEHAND_HARNESS_UNPACKED", "FREEHAND_BIN",
])
def test_bridge_rejects_harness_override_environments_even_in_owning_phase(tmp_path, env_key: str):
    sub = tmp_path / env_key
    bridge, _ = _write_staged_bridge(sub, status="applying", phase="build")
    r, cs, _, _, _, ctx = _run_bridge(sub, "build", bridge=bridge, extra_env={env_key: str(sub / "override")})
    assert r.returncode != 0 and ctx["error_type"] == "System.Management.Automation.RuntimeException"
    assert not Path(ctx["npm_marker"]).exists() and not [c for c in cs if c["kind"] in ("register", "start")]


def _run_runner(
    tmp_path: Path, *args: str, fake_uv: bool = False, py_exit: int = 0,
) -> tuple[subprocess.CompletedProcess, dict]:
    env, _ = _isolated_env(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    uv_called = tmp_path / "uv-called.txt"
    py_args_file = tmp_path / "python-args.txt"
    if fake_uv:
        fake_python = bin_dir / "fake-python.cmd"
        fake_python.write_text(
            f'@echo off\r\n'
            f'> "{py_args_file}" echo %*\r\n'
            f"exit /b {py_exit}\r\n",
            encoding="ascii",
        )
        (bin_dir / "uv.ps1").write_text(
            "param([Parameter(ValueFromRemainingArguments=$true)][string[]]$Rest)\n"
            "if ($Rest.Count -lt 5 -or $Rest[0] -ne 'python' -or $Rest[1] -ne 'find' -or "
            "$Rest[2] -ne '--offline' -or $Rest[3] -ne '--no-project') { exit 2 }\n"
            f"Write-Output '{str(fake_python).replace(chr(39), chr(39) * 2)}'\n"
            "exit 0\n",
            encoding="utf-8",
        )
        env["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
    else:
        # Poison uv shim: flag rejections must happen before uv or Python is invoked at all.
        (bin_dir / "uv.cmd").write_text(
            f'@echo off\r\necho called > "{uv_called}"\r\nexit /b 99\r\n', encoding="ascii",
        )
        env["PATH"] = str(bin_dir) + os.pathsep + os.path.join(env["SystemRoot"], "System32")
    result = subprocess.run(
        [str(PWSH), "-NoProfile", "-NonInteractive", "-File", str(ROOT / "run.ps1"), *args],
        cwd=str(tmp_path), env=env, capture_output=True, text=True, encoding="utf-8", timeout=60,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    info = {
        "uv_called": uv_called.exists(),
        "py_args": py_args_file.read_text(encoding="utf-8") if py_args_file.exists() else "",
    }
    return result, info


@pytest.mark.parametrize(
    "args",
    [
        ["request-update", "-Target", "a" * 40],  # missing -Reviewed
        ["request-update", "-Target", "integration/next", "-Reviewed"],  # moving branch name
        ["request-update", "-Target", "a" * 12, "-Reviewed"],  # short SHA
        ["request-update", "-Target", "a" * 40, "-Reviewed", "-Force"],
        ["request-update", "-Target", "a" * 40, "-Reviewed", "-SkipBuild"],
        ["request-update", "-Target", "a" * 40, "-Reviewed", "-NoRestart"],
        ["request-update", "-Target", "a" * 40, "-Reviewed", "-DryRun"],
        ["cancel-update"],  # missing id
        ["cancel-update", "-Id", "short"],
        ["cancel-update", "-Id", "A" * 32],
        ["update-status", "-Id", "bad/id"],
        ["update-status", "-Reviewed"],
        ["update-status", "-Target", "a" * 40],
        ["status", "-Target", "a" * 40],
        ["update", "-Reviewed"],
    ],
)
def test_run_ps1_rejects_invalid_handoff_flags_before_uv_or_python(tmp_path, args: list[str]):
    result, info = _run_runner(tmp_path, *args)
    assert result.returncode != 0
    assert info["uv_called"] is False, f"uv invoked for rejected flags {args}"


@pytest.mark.parametrize(
    "args,py_exit,expected_fragment",
    [
        (["request-update", "-Target", "b" * 40, "-Reviewed"], 0, "--target"),
        (["update-status"], 7, "update-status"),
        (["update-status", "-Id", "c" * 32], 0, "update-status"),
        (["cancel-update", "-Id", "d" * 32], 0, "cancel-update"),
    ],
)
def test_run_ps1_forwards_handoff_actions_to_standalone_python_and_propagates_exit(
    tmp_path, args: list[str], py_exit: int, expected_fragment: str,
):
    result, info = _run_runner(tmp_path, *args, fake_uv=True, py_exit=py_exit)
    assert result.returncode == py_exit
    # The fake uv only returns a Python path when --offline and --no-project were present.
    parts = info["py_args"].strip().split()
    assert parts[0] == "-ISB" and parts[1].endswith("tools\\update_handoff.py")
    assert expected_fragment in parts
    assert "-Force" not in parts and "-SkipBuild" not in parts and "-DryRun" not in parts


# --- AutoResume switch parsing and forwarding (Group 1) ---


@pytest.mark.parametrize(
    "args",
    [
        ["update", "-AutoResume"],
        ["status", "-AutoResume"],
        ["update-status", "-AutoResume"],
        ["update-status", "-Id", "a" * 32, "-AutoResume"],
        ["cancel-update", "-Id", "a" * 32, "-AutoResume"],
        ["request-update", "-Target", "a" * 40, "-AutoResume"],
        ["request-update", "-Target", "a" * 40, "-Reviewed", "-AutoResume", "-Force"],
        ["request-update", "-Target", "a" * 40, "-Reviewed", "-AutoResume", "-DryRun"],
    ],
)
def test_auto_resume_rejected_without_request_update_or_approval(tmp_path, args: list[str]):
    result, info = _run_runner(tmp_path, *args)
    assert result.returncode != 0
    assert info["uv_called"] is False and not info["py_args"], "flag veto must precede uv and Python"


def test_run_ps1_auto_resume_opt_in_only_adds_auto_resume_argument(tmp_path):
    target = "e" * 40
    result, info = _run_runner(
        tmp_path / "opt-in", "request-update", "-Target", target, "-Reviewed", "-AutoResume", fake_uv=True,
    )
    assert result.returncode == 0, result.stderr
    parts = info["py_args"].split()
    assert parts[0] == "-ISB" and parts[2:4] == ["request-update", "--target"] and target in parts
    assert "--auto-resume" in parts and parts.count("--auto-resume") == 1

    plain, plain_info = _run_runner(
        tmp_path / "plain", "request-update", "-Target", target, "-Reviewed", fake_uv=True,
    )
    assert plain.returncode == 0 and "--auto-resume" not in plain_info["py_args"].split()
    status, status_info = _run_runner(tmp_path / "status", "update-status", fake_uv=True)
    assert status.returncode == 0 and "--auto-resume" not in status_info["py_args"].split()


# --- Staged restart gate and Start-HarnessApp launch attestation (Group 7) ---


_RESTART_WRAPPER = r'''
param(
    [Parameter(Mandatory)][string]$Bridge,
    [Parameter(Mandatory)][string]$Scenario,
    [string]$CallMode = 'bridge',
    [string]$LaunchId,
    [switch]$ProcessOnly
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$logDir = $env:TEST_SCHED_LOG_DIR
$global:RtRuntimePath = Join-Path $logDir 'runtime.json'
$global:RtScenario = Get-Content -LiteralPath $Scenario -Raw | ConvertFrom-Json
$global:RtSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$global:RtSession = [Diagnostics.Process]::GetCurrentProcess().SessionId

function Write-RowObject($row) {
    $props = [ordered]@{
        ProcessId = [int]$row.process_id
        ExecutablePath = $row.path
        CommandLine = $row.command_line
        SessionId = $global:RtSession
    }
    $obj = [pscustomobject]$props
    if ($row.creation_mode -eq 'ticks') {
        $created = [datetime]::new([long]$row.creation_ticks, [DateTimeKind]::Utc)
        $obj | Add-Member -NotePropertyName CreationDate -NotePropertyValue $created
    } elseif ($row.creation_mode -eq 'string') {
        $obj | Add-Member -NotePropertyName CreationDate -NotePropertyValue ([string]$row.creation_ticks)
    }
    return $obj
}
if (-not (Test-Path -LiteralPath $global:RtRuntimePath)) {
    $initial = @($global:RtScenario.initial | ForEach-Object { Write-RowObject $_ })
    ConvertTo-Json -InputObject $initial -Depth 5 | Set-Content -LiteralPath $global:RtRuntimePath -Encoding UTF8
}
function Read-Runtime {
    $raw = Get-Content -LiteralPath $global:RtRuntimePath -Raw
    if ([string]::IsNullOrWhiteSpace($raw)) { return @() }
    return @(ConvertFrom-Json -InputObject $raw)
}
function Write-Call([string]$Kind, $Data) {
    $line = ([ordered]@{ kind = $Kind; data = $Data } | ConvertTo-Json -Depth 8 -Compress) + "`n"
    $logPath = Join-Path $env:TEST_SCHED_LOG_DIR 'restart-calls.jsonl'
    [IO.File]::AppendAllText($logPath, $line, [Text.UTF8Encoding]::new($false))
}
function Start-Sleep { param($Milliseconds, $Seconds) }
function Get-Process {
    param([string]$Name, $ErrorAction)
    foreach ($row in @(Read-Runtime)) {
        if ($row -and $row.ExecutablePath) {
            [pscustomobject]@{ Id = [int]$row.ProcessId; Path = $row.ExecutablePath }
        }
    }
}
function Get-CimInstance {
    param([string]$ClassName, [string]$Filter)
    foreach ($row in @(Read-Runtime)) {
        if (-not $row) { continue }
        if ($Filter -match 'ProcessId = ([0-9]+)') {
            if ([int]$row.ProcessId -eq [int]$Matches[1]) { Write-Output $row }
        } else {
            Write-Output $row
        }
    }
}
function Invoke-CimMethod {
    param($InputObject, [string]$MethodName)
    return [pscustomobject]@{ ReturnValue = 0; Sid = $global:RtSid }
}
function New-ScheduledTaskPrincipal {
    param([string]$UserId, $LogonType, $RunLevel)
    return [pscustomobject]@{ UserId = $UserId; LogonType = $LogonType; RunLevel = $RunLevel }
}
function New-ScheduledTaskSettingsSet {
    param(
        [switch]$AllowStartIfOnBatteries, [switch]$DontStopIfGoingOnBatteries, [switch]$DontStopOnIdleEnd,
        [switch]$MultipleInstances, $ExecutionTimeLimit
    )
    return [pscustomobject]@{ ExecutionTimeLimit = $ExecutionTimeLimit }
}
function New-ScheduledTaskAction {
    param([string]$Execute, [string]$Argument, [string]$WorkingDirectory)
    Write-Call 'action' ([ordered]@{ execute = $Execute; argument = $Argument; cwd = $WorkingDirectory })
    return [pscustomobject]@{ Execute = $Execute; Arguments = $Argument; WorkingDirectory = $WorkingDirectory }
}
function Register-ScheduledTask {
    param($TaskName, $Action, $Principal, $Settings)
    Write-Call 'register' ([ordered]@{ name = $TaskName })
    return [pscustomobject]@{ TaskName = $TaskName; TaskPath = '\'; Action = $Action; Actions = @($Action) }
}
function Start-ScheduledTask {
    param($InputObject)
    Write-Call 'start' ([ordered]@{ name = $InputObject.TaskName })
    $launched = @($global:RtScenario.launched | ForEach-Object { Write-RowObject $_ })
    if ($launched.Count) {
        $all = @((Read-Runtime) + $launched)
        ConvertTo-Json -InputObject $all -Depth 5 | Set-Content -LiteralPath $global:RtRuntimePath -Encoding UTF8
    }
}
function Unregister-ScheduledTask {
    param($InputObject, [switch]$Confirm)
    Write-Call 'unregister' ([ordered]@{ name = $InputObject.TaskName })
}
try {
    if ($CallMode -eq 'start-app') {
        . (Join-Path (Split-Path $Bridge -Parent) '../build.ps1')
        $bound = @{}
        if ($ProcessOnly) { $bound['ProcessOnly'] = $true }
        if ($LaunchId) { $bound['LaunchId'] = $LaunchId }
        $pidValue = Start-HarnessApp @bound
        Write-Field 'RETURN_PID' $pidValue
    } else {
        & $Bridge -Operation restart
    }
} catch {
    $message = $_.Exception.GetType().FullName + ': ' + $_.Exception.Message
    [IO.File]::WriteAllText((Join-Path $logDir 'restart-error.txt'), $message)
    exit 1
}
'''


def _app_ticks() -> int:
    from datetime import date
    days = (date(2026, 6, 1) - date(1, 1, 1)).days
    return days * 86_400 * 10_000_000 + (12 * 3600 + 34 * 60 + 56) * 10_000_000 + 7_890_000


def _run_restart_boundary(
    tmp_path: Path, *, state: dict | None = None, initial: list[dict] | None = None,
    launched: list[dict] | None = None, mode: str = "bridge", launch_id: str | None = None,
    process_only: bool = False, latest_id: str | None = None, hold_worker_lock: bool = True,
    extra_files: dict[str, str] | None = None,
):
    from freehand.runtime import filelock

    profile = tmp_path / "profile"
    local = tmp_path / "local"
    home = tmp_path / "fh-home"
    for path in (profile, local, home):
        path.mkdir(parents=True, exist_ok=True)
    req = (state or {}).get("id") or uuid.uuid4().hex
    snapshot = profile / ".freehand-update" / req
    tools = snapshot / "tools"
    tools.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ROOT / "tools/update_handoff.ps1", tools / "update_handoff.ps1")
    shutil.copyfile(ROOT / "build.ps1", snapshot / "build.ps1")

    install_exe = local / "Programs" / "freehand-desktop" / "Freehand.exe"
    install_exe.parent.mkdir(parents=True, exist_ok=True)
    install_exe.write_bytes(b"synthetic desktop")

    base_state = {
        "id": req, "status": "applying", "phase": "restart", "was_running": True,
        "base": "a" * 40, "head": "a" * 40,
    }
    if state:
        base_state.update(state)
    (snapshot / "state.json").write_text(json.dumps(base_state), encoding="utf-8")
    queue = profile / ".freehand-update"
    (queue / "latest.json").write_text(json.dumps({"id": latest_id or req}), encoding="utf-8")
    (snapshot / "worker.lock").touch(exist_ok=True)
    for flag, target in (
        ("generation.pending", queue / "generation.pending"),
        ("web.json", home / "web.json"),
    ):
        if extra_files and flag in extra_files:
            target.write_text(extra_files[flag], encoding="utf-8")

    log_dir = tmp_path / "sched-log"
    log_dir.mkdir(exist_ok=True)
    for old in ("restart-error.txt", "restart-calls.jsonl"):
        (log_dir / old).unlink(missing_ok=True)
    app_cmd = '"{0}" --freehand-update-restart --freehand-update-id={1}'.format(install_exe, req)
    default_row = {
        "process_id": 777101, "path": str(install_exe), "command_line": app_cmd,
        "creation_mode": "ticks", "creation_ticks": _app_ticks(),
    }
    if launched is None:
        if mode == "bridge":
            arg_tail = (f"--freehand-update-restart --freehand-update-id={req}" if base_state.get("resume")
                        else "--freehand-update-restart")
            default_row["command_line"] = f'"{install_exe}" {arg_tail}'
            scenario_launched = [default_row]
        elif process_only:
            tail = "--freehand-update-restart" + (f" --freehand-update-id={launch_id}" if launch_id else "")
            default_row["command_line"] = f'"{install_exe}" {tail}'
            scenario_launched = [default_row]
        else:
            default_row["command_line"] = f'"{install_exe}"'
            scenario_launched = [default_row]
    else:
        scenario_launched = launched
    scenario = {
        "initial": initial if initial is not None else [],
        "launched": scenario_launched,
    }
    scenario_path = tmp_path / "restart-scenario.json"
    scenario_path.write_text(json.dumps(scenario), encoding="utf-8")

    env, _ = _isolated_env(tmp_path)
    env["LOCALAPPDATA"] = str(local)
    env["FREEHAND_HOME"] = str(home)
    wrapper = tmp_path / "restart_wrapper.ps1"
    wrapper.write_text(_RESTART_WRAPPER, encoding="utf-8")
    cwd = tmp_path / "cwd"
    cwd.mkdir(exist_ok=True)
    cmd = [
        str(PWSH), "-NoProfile", "-NonInteractive", "-File", str(wrapper),
        "-Bridge", str(tools / "update_handoff.ps1"), "-Scenario", str(scenario_path), "-CallMode", mode,
    ]
    if launch_id:
        cmd += ["-LaunchId", launch_id]
    if process_only:
        cmd += ["-ProcessOnly"]

    lock_cm = filelock.hold(snapshot / "worker.lock") if hold_worker_lock else None
    if lock_cm is not None:
        lock_cm.__enter__()
    try:
        proc = subprocess.run(
            cmd, cwd=str(cwd), env=env, capture_output=True, text=True, encoding="utf-8", timeout=60,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    finally:
        if lock_cm is not None:
            lock_cm.__exit__(None, None, None)
    calls_file = log_dir / "restart-calls.jsonl"
    calls = (
        [json.loads(line) for line in calls_file.read_text(encoding="utf-8").splitlines()]
        if calls_file.exists() else []
    )
    error_file = log_dir / "restart-error.txt"
    return {
        "proc": proc, "calls": calls, "fields": _fields_from_text(proc.stdout), "req": req,
        "snapshot": snapshot, "error": error_file.read_text(encoding="utf-8") if error_file.exists() else "",
        "log_dir": log_dir, "queue": queue,
    }


def _fields_from_text(text: str) -> dict[str, str]:
    out = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k] = v
    return out


def _reopening_state(req: str) -> dict:
    return {
        "id": req, "status": "failed", "phase": "pre-ff", "was_running": True,
        "base": "a" * 40, "head": "a" * 40, "resume": {"version": 1}, "resume_status": "reopening",
        "resume_revision": {"state": "b" * 64},
    }


def test_staged_applying_restart_passes_launch_id_and_attests_ticks(tmp_path):
    out = _run_restart_boundary(tmp_path, state={"resume": {"version": 1}})
    assert out["proc"].returncode == 0, out["error"] + out["proc"].stderr
    fields, calls = out["fields"], out["calls"]
    assert int(fields["APP_PID"]) == 777101 and int(fields["STARTED_PID"]) == 777101
    assert int(fields["APP_LAUNCH_STARTED"]) == _app_ticks()
    assert sum(1 for c in calls if c["kind"] == "start") == 1
    assert sum(1 for c in calls if c["kind"] == "unregister") == 1
    action = next(c["data"] for c in calls if c["kind"] == "action")
    assert action["argument"].split() == [
        "--freehand-update-restart", f"--freehand-update-id={out['req']}",
    ]
    assert "reopen.once" not in {p.name for p in out["snapshot"].iterdir()}


def test_staged_restart_without_resume_leaves_ordinary_process_only_launch(tmp_path):
    out = _run_restart_boundary(tmp_path)
    assert out["proc"].returncode == 0, out["error"]
    action = next(c["data"] for c in out["calls"] if c["kind"] == "action")
    assert action["argument"].split() == ["--freehand-update-restart"]
    assert "APP_LAUNCH_STARTED" not in out["fields"]
    assert int(out["fields"]["APP_PID"]) == 777101 and int(out["fields"]["STARTED_PID"]) == 777101
    assert not (out["snapshot"] / "reopen.once").exists()


@pytest.mark.parametrize("phase", ["pre-ff", "ff"])
def test_staged_reopening_restart_launches_once_and_reopen_once_blocks_second(tmp_path, phase: str):
    req = uuid.uuid4().hex
    state = _reopening_state(req)
    state["phase"] = phase
    root = tmp_path / "once"
    first = _run_restart_boundary(root, state=state)
    assert first["proc"].returncode == 0, first["error"] + first["proc"].stderr
    assert (first["snapshot"] / "reopen.once").is_file()
    assert int(first["fields"]["APP_LAUNCH_STARTED"]) == _app_ticks()
    assert int(first["fields"]["APP_PID"]) == 777101
    assert sum(1 for c in first["calls"] if c["kind"] == "start") == 1
    action = next(c["data"] for c in first["calls"] if c["kind"] == "action")
    assert action["argument"].split() == [
        "--freehand-update-restart", f"--freehand-update-id={req}",
    ]

    # * Remove the simulated exited process row so only reopen.once (not process idleness) can refuse run two.
    (root / "sched-log" / "runtime.json").unlink(missing_ok=True)
    second = _run_restart_boundary(root, state=state)
    assert second["proc"].returncode != 0
    assert not [c for c in second["calls"] if c["kind"] in ("register", "start")]
    assert "APP_PID" not in second["fields"] and "APP_LAUNCH_STARTED" not in second["fields"]


@pytest.mark.parametrize(
    "mutation,kwargs",
    [
        ("failed_idle_phase", {"state_over": {"phase": "idle"}}),
        ("not_reopening_state", {"state_over": {"resume_status": "ready"}}),
        ("missing_revision", {"drop": "resume_revision"}),
        ("was_running_false", {"state_over": {"was_running": False}}),
        ("resume_version_2", {"state_over": {"resume": {"version": 2}}}),
        ("head_advanced", {"state_over": {"head": "c" * 40}}),
        ("phase_install", {"state_over": {"phase": "install"}}),
    ],
)
def test_reopening_gate_refuses_wrong_receipt_states_without_launching(tmp_path, mutation, kwargs):
    req = uuid.uuid4().hex
    state = _reopening_state(req)
    for key, value in kwargs.get("state_over", {}).items():
        state[key] = value
    if kwargs.get("drop"):
        state.pop(kwargs["drop"], None)
    out = _run_restart_boundary(tmp_path / mutation, state=state)
    assert out["proc"].returncode != 0
    assert not [c for c in out["calls"] if c["kind"] in ("register", "start")]
    assert not (out["snapshot"] / "reopen.once").exists()


@pytest.mark.parametrize(
    "case,kwargs",
    [
        ("wrong_latest", {"latest_other": True}),
        ("generation_pending", {"extra_files": {"generation.pending": "pending"}}),
        ("web_json_present", {"extra_files": {"web.json": '{"pid": 1}'}}),
        ("owner_gone", {"hold_worker_lock": False}),
        ("process_still_running", {"running_app": True}),
    ],
)
def test_reopening_idle_and_worker_lock_checks_precede_any_launch(tmp_path, case, kwargs):
    req = uuid.uuid4().hex
    initial = None
    local_exe = tmp_path / case / "local" / "Programs" / "freehand-desktop" / "Freehand.exe"
    if kwargs.get("running_app"):
        initial = [{
            "process_id": 777200, "path": str(local_exe),
            "command_line": f'"{local_exe}"', "creation_mode": "ticks", "creation_ticks": _app_ticks(),
        }]
    other_id = uuid.uuid4().hex if kwargs.get("latest_other") else None
    out = _run_restart_boundary(
        tmp_path / case, state=_reopening_state(req), initial=initial, latest_id=other_id,
        hold_worker_lock=kwargs.get("hold_worker_lock", True), extra_files=kwargs.get("extra_files"),
    )
    assert out["proc"].returncode != 0
    assert not [c for c in out["calls"] if c["kind"] in ("register", "start")]
    assert not (out["snapshot"] / "reopen.once").exists()


# --- Start-HarnessApp launch ID and CIM attestation ---


def test_start_harness_app_attests_only_matching_command_and_creation_date(tmp_path):
    launch_id = uuid.uuid4().hex
    good = _run_restart_boundary(
        tmp_path / "good", mode="start-app", launch_id=launch_id, process_only=True,
    )
    assert good["proc"].returncode == 0, good["error"]
    assert int(good["fields"]["APP_LAUNCH_STARTED"]) == _app_ticks()
    assert int(good["fields"]["RETURN_PID"]) == 777101


@pytest.mark.parametrize(
    "kind", ["manual_args", "wrong_launch_id", "trailing_args", "case_mismatch", "string_creation", "no_creation"],
)
def test_start_harness_app_omits_ticks_for_unattested_process(tmp_path, kind: str):
    launch_id = uuid.uuid4().hex
    root = tmp_path / kind
    exe = root / "local" / "Programs" / "freehand-desktop" / "Freehand.exe"
    command = f'"{exe}" --freehand-update-restart --freehand-update-id={launch_id}'
    row = {
        "process_id": 777150, "path": str(exe), "command_line": command,
        "creation_mode": "ticks", "creation_ticks": _app_ticks(),
    }
    if kind == "manual_args":
        row["command_line"] = f'"{exe}"'
    elif kind == "wrong_launch_id":
        row["command_line"] = f'"{exe}" --freehand-update-restart --freehand-update-id={"0" * 32}'
    elif kind == "trailing_args":
        row["command_line"] = command + " --unexpected"
    elif kind == "case_mismatch":
        row["command_line"] = f'"{exe}" --freehand-update-restart --FREEHAND-UPDATE-ID={launch_id}'
    elif kind == "string_creation":
        row.update(creation_mode="string", creation_ticks="2026-06-01T12:34:56Z")
    elif kind == "no_creation":
        row["creation_mode"] = "missing"
    out = _run_restart_boundary(
        root, mode="start-app", launch_id=launch_id, process_only=True, launched=[row],
    )
    assert out["proc"].returncode == 0, out["error"]
    assert "APP_LAUNCH_STARTED" not in out["fields"]
    assert int(out["fields"]["STARTED_PID"]) == 777150 and int(out["fields"]["RETURN_PID"]) == 777150
    assert sum(1 for c in out["calls"] if c["kind"] == "unregister") == 1


def test_start_harness_app_ordinary_and_invalid_launch_id_boundaries(tmp_path):
    ordinary = _run_restart_boundary(
        tmp_path / "ordinary", mode="start-app", process_only=True,
    )
    assert ordinary["proc"].returncode == 0, ordinary["error"]
    assert "APP_LAUNCH_STARTED" not in ordinary["fields"]
    action = next(c["data"] for c in ordinary["calls"] if c["kind"] == "action")
    assert action["argument"] == "--freehand-update-restart"

    no_process_only = _run_restart_boundary(
        tmp_path / "non-process-only", mode="start-app", launch_id=uuid.uuid4().hex, process_only=False,
    )
    assert no_process_only["proc"].returncode != 0
    assert not [c for c in no_process_only["calls"] if c["kind"] in ("register", "start")]

    bad_pattern = _run_restart_boundary(
        tmp_path / "bad-pattern", mode="start-app", launch_id="not-hex", process_only=True,
    )
    assert bad_pattern["proc"].returncode != 0
    assert not [c for c in bad_pattern["calls"] if c["kind"] in ("register", "start")]


# --- Get-InstalledProcesses retry, atomic snapshot and binding boundaries ---


_PROCESSES_WRAPPER = r'''
param(
    [Parameter(Mandatory)][string]$Bridge,
    [Parameter(Mandatory)][string]$Scenario
)
$ErrorActionPreference = 'Stop'
$global:ProcScenario = Get-Content -LiteralPath $Scenario -Raw | ConvertFrom-Json
$global:ProcSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$global:ProcSession = [Diagnostics.Process]::GetCurrentProcess().SessionId
$global:AppExe = Join-Path $env:LOCALAPPDATA 'Programs/freehand-desktop/Freehand.exe'
$global:DaemonExe = Join-Path $env:LOCALAPPDATA 'Programs/freehand-desktop/resources/freehand/freehand.exe'
$global:OutsideExe = Join-Path $env:LOCALAPPDATA 'Elsewhere/Freehand.exe'
$global:ProcCimCalls = 0

function Write-Call([string]$Kind, $Data) {
    $line = ([ordered]@{ kind = $Kind; data = $Data } | ConvertTo-Json -Depth 8 -Compress) + "`n"
    $logPath = Join-Path $env:TEST_PROC_LOG_DIR 'process-calls.jsonl'
    [IO.File]::AppendAllText($logPath, $line, [Text.UTF8Encoding]::new($false))
}

function Resolve-RowPath($row) {
    if ($row.PSObject.Properties['path_override']) { return $row.path_override }
    switch ($row.path_kind) {
        'daemon' { return $global:DaemonExe }
        'outside' { return $global:OutsideExe }
        default { return $global:AppExe }
    }
}

function New-RowObject($row) {
    $props = [ordered]@{}
    if (-not ($row.PSObject.Properties['omit_pid'] -and $row.omit_pid)) {
        $props['ProcessId'] = [int]$row.process_id
    }
    if (-not ($row.PSObject.Properties['omit_executable_path'] -and $row.omit_executable_path)) {
        $props['ExecutablePath'] = Resolve-RowPath $row
    }
    if (-not ($row.PSObject.Properties['omit_command_line'] -and $row.omit_command_line)) {
        $props['CommandLine'] = $row.command_line
    }
    $sessionMode = $row.session_mode
    if ($sessionMode -ne 'missing') {
        $props['SessionId'] = if ($sessionMode -eq 'foreign') { $global:ProcSession + 1 } else { $global:ProcSession }
    }
    switch ($row.creation_mode) {
        'ticks' { $props['CreationDate'] = [datetime]::new([long]$row.creation_ticks, [DateTimeKind]::Utc) }
        'string' { $props['CreationDate'] = [string]$row.creation_value }
        default { }
    }
    $props['_owner'] = ($row.owner | ConvertTo-Json -Compress -Depth 6)
    return [pscustomobject]$props
}

function Get-CimInstance {
    param([string]$ClassName, [string]$Filter)
    $attemptIdx = $global:ProcCimCalls
    $global:ProcCimCalls++
    Write-Call 'cim' ([ordered]@{
        class_name = $ClassName; filter = $Filter; attempt = ($attemptIdx + 1)
    })
    $attempts = $global:ProcScenario.attempts
    $idx = [Math]::Min($attemptIdx, $attempts.Count - 1)
    foreach ($row in @($attempts[$idx].rows)) {
        if ($null -eq $row) { continue }
        Write-Output (New-RowObject $row)
    }
}

function Invoke-CimMethod {
    param($InputObject, [string]$MethodName)
    $procId = if ($InputObject.PSObject.Properties['ProcessId']) { $InputObject.ProcessId } else { $null }
    $owner = $InputObject._owner | ConvertFrom-Json
    Write-Call 'owner' ([ordered]@{ pid = $procId; method = $MethodName; mode = $owner.mode })
    switch ($owner.mode) {
        'throw' { throw 'Simulated GetOwnerSid transport failure.' }
        'return' {
            return [pscustomobject]@{ ReturnValue = [int]$owner.return_value; Sid = $global:ProcSid }
        }
        'foreign_sid' {
            return [pscustomobject]@{ ReturnValue = 0; Sid = ($global:ProcSid + '-other') }
        }
        'omit_sid' {
            return [pscustomobject]@{ ReturnValue = 0 }
        }
        default {
            return [pscustomobject]@{ ReturnValue = 0; Sid = $global:ProcSid }
        }
    }
}

function Start-Sleep {
    param($Milliseconds, $Seconds)
    Write-Call 'sleep' ([ordered]@{ milliseconds = $Milliseconds; seconds = $Seconds })
}

try {
    & $Bridge -Operation processes
    exit 0
} catch {
    [IO.File]::WriteAllText(
        (Join-Path $env:TEST_PROC_LOG_DIR 'process-error.txt'),
        ($_.Exception.Message + "`n" + $_.ScriptStackTrace),
        [Text.UTF8Encoding]::new($false)
    )
    exit 1
}
'''


def _proc_row(pid: int, path_kind: str = "app", **kwargs) -> dict:
    row = {
        "process_id": pid,
        "path_kind": path_kind,
        "command_line": f'"Freehand-{pid}.exe"',
        "creation_mode": "ticks",
        "creation_ticks": _app_ticks() + pid * 10_000_000,
        "session_mode": "current",
        "owner": {"mode": "ok"},
    }
    row.update(kwargs)
    return row


def _expected_proc(pid: int, role: str, creation_ticks: int | None = None) -> dict:
    return {
        "role": role, "pid": pid,
        "started": creation_ticks if creation_ticks is not None else _app_ticks() + pid * 10_000_000,
    }


def _run_processes_boundary(tmp_path: Path, attempts: list[list[dict]]) -> dict:
    local = tmp_path / "local"
    home = tmp_path / "fh-home"
    profile = tmp_path / "profile"
    for path in (local, home, profile):
        path.mkdir(parents=True, exist_ok=True)
    log_dir = tmp_path / "proc-log"
    log_dir.mkdir(exist_ok=True)
    for name in ("process-calls.jsonl", "process-error.txt"):
        (log_dir / name).unlink(missing_ok=True)
    scenario_path = tmp_path / "process-scenario.json"
    scenario_path.write_text(json.dumps({"attempts": [{"rows": rows} for rows in attempts]}), encoding="utf-8")
    wrapper = tmp_path / "processes_wrapper.ps1"
    wrapper.write_text(_PROCESSES_WRAPPER, encoding="utf-8")
    env, _ = _isolated_env(tmp_path)
    env["LOCALAPPDATA"] = str(local)
    env["FREEHAND_HOME"] = str(home)
    env["USERPROFILE"] = str(profile)
    env["TEST_PROC_LOG_DIR"] = str(log_dir)
    cwd = tmp_path / "cwd"
    cwd.mkdir(exist_ok=True)
    start = time.perf_counter()
    proc = subprocess.run(
        [str(PWSH), "-NoProfile", "-NonInteractive", "-File", str(wrapper),
         "-Bridge", str(ROOT / "tools/update_handoff.ps1"), "-Scenario", str(scenario_path)],
        cwd=str(cwd), env=env, check=False, capture_output=True, text=True, encoding="utf-8", timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    elapsed = time.perf_counter() - start
    calls_path = log_dir / "process-calls.jsonl"
    calls = (
        [json.loads(line) for line in calls_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        if calls_path.exists() else []
    )
    error_path = log_dir / "process-error.txt"
    return {
        "proc": proc,
        "elapsed": elapsed,
        "calls": calls,
        "cim": [c["data"] for c in calls if c["kind"] == "cim"],
        "owners": [c["data"] for c in calls if c["kind"] == "owner"],
        "sleeps": [c["data"] for c in calls if c["kind"] == "sleep"],
        "error": error_path.read_text(encoding="utf-8") if error_path.exists() else "",
    }


def _app_row(pid: int) -> dict:
    return _proc_row(pid, "app", command_line='"C:\\Install\\Freehand.exe"')


def _child_row(pid: int) -> dict:
    return _proc_row(pid, "app", command_line='"C:\\Install\\Freehand.exe" --type=renderer')


@pytest.mark.parametrize(
    "failure,final_rows",
    [
        ("missing_executable_path", [_app_row(920101)]),
        ("invalid_executable_path", [_app_row(920102)]),
        ("missing_creation_date", [_app_row(920103)]),
        ("string_creation_date", [_app_row(920104)]),
        ("null_command_line", [_app_row(920105)]),
        ("missing_command_line", [_app_row(920106)]),
        ("missing_process_id", [_app_row(920109)]),
        ("owner_throw_row_gone", []),
        ("owner_return_value", [_app_row(920107), _child_row(920108)]),
    ],
)
def test_processes_retries_transient_row_failures_and_returns_only_complete_snapshot(
    tmp_path, failure, final_rows,
):
    bad = _app_row(920000)
    if failure == "missing_executable_path":
        bad["omit_executable_path"] = True
    elif failure == "invalid_executable_path":
        bad["path_override"] = "C:\\broken\x00Freehand.exe"
    elif failure == "missing_creation_date":
        bad["creation_mode"] = "missing"
    elif failure == "string_creation_date":
        bad.update(creation_mode="string", creation_value="2026-06-01T12:34:56Z")
    elif failure == "null_command_line":
        bad["command_line"] = None
    elif failure == "missing_command_line":
        bad["omit_command_line"] = True
    elif failure == "missing_process_id":
        bad["omit_pid"] = True
    elif failure == "owner_throw_row_gone":
        bad["owner"] = {"mode": "throw"}
    elif failure == "owner_return_value":
        bad["owner"] = {"mode": "return", "return_value": 2}

    stale_row = _app_row(920099)
    attempt1 = [stale_row, bad]
    out = _run_processes_boundary(tmp_path, [attempt1, final_rows])
    proc = out["proc"]
    assert proc.returncode == 0, out["error"] + proc.stderr

    expected = []
    for row in final_rows:
        role = "child" if "--type=" in row["command_line"] else "app"
        expected.append(_expected_proc(row["process_id"], role))
    assert json.loads(proc.stdout) == expected
    assert 920099 not in [row["pid"] for row in json.loads(proc.stdout)]
    assert len(out["sleeps"]) == 1 and out["sleeps"][0]["milliseconds"] == 150
    assert len(out["cim"]) == 2


def _mismatch_row(pid: int, kind: str) -> dict:
    row = _app_row(pid)
    if kind == "foreign_sid":
        row["owner"] = {"mode": "foreign_sid"}
    elif kind == "foreign_session":
        row["session_mode"] = "foreign"
    return row


@pytest.mark.parametrize(
    "case",
    [
        "foreign_sid",
        "foreign_session",
        "mismatch_then_transient",
        "transient_then_mismatch",
        "mismatch_on_second_attempt",
        "missing_sid_obs01",
        "missing_session_obs01",
    ],
)
def test_processes_fails_closed_without_retry_on_confirmed_owner_or_session_mismatch(tmp_path, case):
    transient = _app_row(930001)
    transient["command_line"] = None
    mismatch = _mismatch_row(930002, "foreign_sid")
    if case == "foreign_sid":
        attempts = [[mismatch]]
        expected_cim, expected_sleeps = 1, 0
    elif case == "foreign_session":
        attempts = [[_mismatch_row(930002, "foreign_session")]]
        expected_cim, expected_sleeps = 1, 0
    elif case == "mismatch_then_transient":
        attempts = [[mismatch, transient]]
        expected_cim, expected_sleeps = 1, 0
    elif case == "transient_then_mismatch":
        attempts = [[transient, mismatch]]
        expected_cim, expected_sleeps = 1, 0
    elif case == "mismatch_on_second_attempt":
        attempts = [[transient], [mismatch, _app_row(930003)]]
        expected_cim, expected_sleeps = 2, 1
    elif case == "missing_sid_obs01":
        # * OBS-01 (Risk Accepted): missing Sid with ReturnValue=0 is an immediate closed failure.
        mismatch["owner"] = {"mode": "omit_sid"}
        attempts = [[mismatch]]
        expected_cim, expected_sleeps = 1, 0
    else:
        # * OBS-01 (Risk Accepted): missing SessionId property with ReturnValue=0 fails closed immediately.
        mismatch = _app_row(930002)
        mismatch["session_mode"] = "missing"
        attempts = [[mismatch]]
        expected_cim, expected_sleeps = 1, 0

    out = _run_processes_boundary(tmp_path, attempts)
    error_text = out["error"] + out["proc"].stderr
    assert out["proc"].returncode != 0
    assert out["proc"].stdout.strip() == ""
    assert "Cannot bind" in error_text and "PropertyNotFoundException" not in error_text
    assert len(out["cim"]) == expected_cim and len(out["sleeps"]) == expected_sleeps


def test_processes_stops_after_six_attempts_without_partial_output(tmp_path):
    persistent = _app_row(940001)
    persistent["creation_mode"] = "missing"
    out = _run_processes_boundary(tmp_path, [[_app_row(940099), persistent]])
    assert out["proc"].returncode != 0
    assert out["proc"].stdout.strip() == ""
    assert "{" not in out["proc"].stdout and "[" not in out["proc"].stdout
    assert len(out["cim"]) == 6 and len(out["sleeps"]) == 5
    assert [s["milliseconds"] for s in out["sleeps"]] == [150] * 5
    assert out["elapsed"] < 20, f"process snapshot took too long with mocked sleep: {out['elapsed']}s"


@pytest.mark.parametrize("case", ["empty", "outside_only", "single_app", "roles_and_outside_row"])
def test_processes_preserves_row_shape_roles_and_empty_single_multiple_snapshots(tmp_path, case):
    if case == "empty":
        attempts = [[]]
    elif case == "outside_only":
        attempts = [[
            _proc_row(950006, "outside", command_line='"C:\\Elsewhere\\Freehand.exe"', owner={"mode": "throw"}),
            _proc_row(950007, "outside", command_line='"C:\\Elsewhere\\Freehand.exe" --type=renderer'),
        ]]
    elif case == "single_app":
        attempts = [[_app_row(950001)]]
    else:
        child = _child_row(950002)
        daemon = _proc_row(
            950003, "daemon", command_line='"C:\\Install\\resources\\freehand\\freehand.exe" web --daemon',
        )
        other = _proc_row(
            950004, "daemon", command_line='"C:\\Install\\resources\\freehand\\freehand.exe" status',
        )
        outside = _proc_row(
            950005, "outside", command_line='"C:\\Elsewhere\\Freehand.exe"', owner={"mode": "throw"},
        )
        attempts = [[outside, child, daemon, other, _app_row(950001)]]

    out = _run_processes_boundary(tmp_path, attempts)
    assert out["proc"].returncode == 0, out["error"] + out["proc"].stderr
    raw = json.loads(out["proc"].stdout)
    assert isinstance(raw, list)
    assert len(out["cim"]) == 1 and out["cim"][0]["filter"] == "Name = 'Freehand.exe'"

    if case == "empty":
        assert raw == []
        assert out["owners"] == []
    elif case == "outside_only":
        assert raw == []
        assert out["owners"] == [] and out["sleeps"] == []
    elif case == "single_app":
        assert raw == [_expected_proc(950001, "app")]
        assert len(out["owners"]) == 1
    else:
        expected = [
            _expected_proc(950002, "child"),
            _expected_proc(950003, "daemon"),
            _expected_proc(950004, "other"),
            _expected_proc(950001, "app"),
        ]
        assert raw == expected
        owner_pids = [o["pid"] for o in out["owners"]]
        assert 950005 not in owner_pids
        assert sorted(owner_pids) == [950001, 950002, 950003, 950004]
        assert all(o["method"] == "GetOwnerSid" for o in out["owners"])
