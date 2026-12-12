"""Offline integration coverage for native subagent delegation and its user-facing result pipeline."""
from __future__ import annotations

import copy
import ctypes
import io
import json
import os
import queue
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from markdown_it import MarkdownIt
from rich.console import Console

from fake_providers import FakeAnthropic, FakeChat, text as anthropic_text, tool_use
from fakes import FakeResponses, call, make_session, say, transcript
from repl_driver import wait_until
from test_server import Client
from freehand import cli, control, export, session, ui
from freehand.runtime import providers, shellenv, subagent
from freehand.runtime.agent import Agent, Cancelled


PWSH = shutil.which("pwsh")

# * Use real PowerShell binding at the AgentRelay boundary without launching a provider.
RELAY_STUB = r'''
[CmdletBinding()]
param(
    [Parameter(Position = 0)][string]$Provider,
    [Parameter(Position = 1)][string]$Model,
    [Parameter(Position = 2)][string]$Reasoning,
    [switch]$New,
    [string]$Resume,
    [string]$PromptFile,
    [string]$Cwd,
    [string[]]$ProviderArgs = @(),
    [string]$TimeoutSec = '0',
    [switch]$RequireStatus,
    [switch]$Json,
    [switch]$KeepRun,
    [string]$OutputFile,
    [Parameter(ValueFromRemainingArguments = $true)][string[]]$UnexpectedArguments
)
$ErrorActionPreference = 'Stop'
$utf8 = [Text.UTF8Encoding]::new($false)
$traceDir = [Environment]::GetEnvironmentVariable('FREEHAND_TEST_STUB_TRACE')
$scenario = [Environment]::GetEnvironmentVariable('FREEHAND_TEST_STUB_SCENARIO')
if (-not $traceDir) { throw 'FREEHAND_TEST_STUB_TRACE is required' }
[IO.Directory]::CreateDirectory($traceDir) | Out-Null

function Write-JsonFile {
    param([string]$Path, [object]$Value)
    $json = ConvertTo-Json -InputObject $Value -Depth 20 -Compress
    [IO.File]::WriteAllText($Path, $json, $utf8)
}

function Invoke-TestGit {
    param([string[]]$GitArgs)
    & git -C $Cwd --no-optional-locks @GitArgs
    if ($LASTEXITCODE -ne 0) { throw "fixture Git command failed: $GitArgs" }
}

$remaining = @()
if ($null -ne $UnexpectedArguments) { $remaining = [string[]]$UnexpectedArguments }
$trace = [ordered]@{
    pid = $PID
    provider = $Provider
    model = $Model
    reasoning = $Reasoning
    new = [bool]$New
    resume = $Resume
    prompt_file = $PromptFile
    prompt = [IO.File]::ReadAllText($PromptFile, $utf8)
    cwd = $Cwd
    provider_args = [string[]]@($ProviderArgs)
    unexpected_args = $remaining
    timeout_s = $TimeoutSec
    require_status = [bool]$RequireStatus
    json = [bool]$Json
    keep_run = [bool]$KeepRun
    output_file = $OutputFile
    disable_subagent = $env:FREEHAND_DISABLE_SUBAGENT
    disable_tools = $env:FREEHAND_DISABLE_TOOLS
    depth = $env:FREEHAND_SUBAGENT_DEPTH
    envelope = $env:FREEHAND_SUBAGENT_ENVELOPE
    powershell = $PSVersionTable.PSVersion.ToString()
}
Write-JsonFile (Join-Path $traceDir ("trace-$PID.json")) $trace

$busyCount = 0
$cursorCollision = $scenario -in @('cursor-repeat', 'cursor-partial')
$missingRetryReport = $scenario -eq 'cursor-no-report'
if ($missingRetryReport -or ($scenario -eq 'cursor-wave' -and $trace.prompt -match '(?m)^cursor collision ([0-9]+)$')) {
    if (-not $missingRetryReport) { $busyCount = [int]$Matches[1] }
    $seen = Join-Path $traceDir ('cursor-{0}.started' -f $busyCount)
    $cursorCollision = -not [IO.File]::Exists($seen)
    if ($cursorCollision) {
        [IO.File]::WriteAllText($seen, '', $utf8)
    } elseif ($missingRetryReport) {
        exit 1
    }
}

if ($scenario -in @('legacy', 'legacy-create')) {
    foreach ($flag in @('--no-subagent', '--no-tools')) {
        if ($ProviderArgs -contains $flag) {
            [Console]::Error.WriteLine(
                ('Invoke-Agent: Unsupported or relay-managed Freehand argument: {0}' -f $flag))
            exit 2
        }
    }
}

if ($scenario -eq 'mixed-access') {
    if ($trace.prompt -match '(?m)^writer$') {
        [IO.File]::WriteAllText((Join-Path $Cwd 'created.txt'), 'created', $utf8)
    }
} elseif ($scenario -in @('create', 'legacy-create')) {
    [IO.File]::WriteAllText((Join-Path $Cwd 'created.txt'), 'created', $utf8)
} elseif ($scenario -eq 'modify') {
    $target = Join-Path $Cwd 'existing.txt'
    $mtime = (Get-Item -LiteralPath $target).LastWriteTimeUtc
    $bytes = [IO.File]::ReadAllBytes($target)
    $bytes[0] = [byte](($bytes[0] + 1) % 256)
    [IO.File]::WriteAllBytes($target, $bytes)
    (Get-Item -LiteralPath $target).LastWriteTimeUtc = $mtime
} elseif ($scenario -eq 'delete') {
    Remove-Item -LiteralPath (Join-Path $Cwd 'existing.txt') -Force
} elseif ($scenario -eq 'dirty-same-size') {
    [IO.File]::WriteAllText((Join-Path $Cwd 'dirty.txt'), 'ccccc', $utf8)
} elseif ($scenario -eq 'stage-dirty') {
    Invoke-TestGit -GitArgs @('add', '--', 'dirty.txt')
} elseif ($scenario -eq 'unstage-staged') {
    Invoke-TestGit -GitArgs @('restore', '--staged', '--', 'staged.txt')
} elseif ($scenario -eq 'restage-staged') {
    [IO.File]::WriteAllText((Join-Path $Cwd 'staged.txt'), 'stage-two', $utf8)
    Invoke-TestGit -GitArgs @('add', '--', 'staged.txt')
} elseif ($scenario -eq 'first-commit') {
    Invoke-TestGit -GitArgs @('add', '--', 'committed.txt')
    Invoke-TestGit -GitArgs @('commit', '-m', 'first fixture commit')
} elseif ($scenario -eq 'commit-empty') {
    Invoke-TestGit -GitArgs @('commit', '--allow-empty', '-m', 'empty fixture commit')
} elseif ($scenario -eq 'commit-modify') {
    [IO.File]::WriteAllText((Join-Path $Cwd 'committed.txt'), 'changed', $utf8)
    Invoke-TestGit -GitArgs @('add', '--', 'committed.txt')
    Invoke-TestGit -GitArgs @('commit', '-m', 'modified fixture commit')
} elseif ($scenario -eq 'orphan') {
    Invoke-TestGit -GitArgs @('checkout', '--orphan', 'fixture-orphan')
} elseif ($scenario -eq 'scope-ignored') {
    [IO.File]::WriteAllText((Join-Path $Cwd 'ignored/data.bin'), 'changed', $utf8)
    [IO.File]::WriteAllText((Join-Path $Cwd '../outside.txt'), 'changed', $utf8)
} elseif ($scenario -eq 'scope-special') {
    [IO.File]::WriteAllText((Join-Path $Cwd 'special ''quote'' Ω.txt'), 'created', $utf8)
} elseif ($scenario -in @('long-write', 'mutate-hang')) {
    $name = if ($scenario -eq 'long-write') { 'delegated.txt' } else { 'cancelled.txt' }
    [IO.File]::WriteAllText((Join-Path $Cwd $name), 'written', $utf8)
}

$hold = $scenario -in @('hold', 'mixed-access', 'cursor-wave')
if ($scenario -in @('hang', 'mutate-hang') -or $hold) {
    $grandchildId = 0
    if (-not $hold) {
        $start = [Diagnostics.ProcessStartInfo]::new()
        $start.FileName = $env:FREEHAND_TEST_PYTHON
        $start.UseShellExecute = $false
        $start.CreateNoWindow = $true
        $start.ArgumentList.Add('-c')
        $start.ArgumentList.Add('import threading; threading.Event().wait()')
        $grandchild = [Diagnostics.Process]::Start($start)
        $grandchildId = $grandchild.Id
    }
    $ready = [ordered]@{pid = $PID; grandchild_pid = $grandchildId}
    $client = [Net.Sockets.TcpClient]::new()
    $client.Connect('127.0.0.1', [int]$env:FREEHAND_TEST_READY_PORT)
    $bytes = $utf8.GetBytes((ConvertTo-Json -InputObject $ready -Compress) + "`n")
    $client.GetStream().Write($bytes, 0, $bytes.Length)
    if ($hold) {
        $null = $client.GetStream().ReadByte()
        $client.Dispose()
    } else {
        $client.Dispose()
        $wait = [Threading.ManualResetEvent]::new($false)
        $wait.WaitOne()
    }
}

$sessionId = if ($Resume) { $Resume } else { "relay-$PID" }
$answer = if ($scenario -eq 'long-write') { [string]::new('x', 25000) } else { 'offline answer' }
if ($RequireStatus) { $answer += "`nSTATUS: complete" }
$report = [ordered]@{
    status = 'ok'
    session_id = $sessionId
    provider = $Provider
    model = $Model
    reasoning = $Reasoning
    cwd = $Cwd
    model_used = @($Model)
    model_check = 'match'
    refused_commands = 0
    refusal = ''
    reason = ''
    run_dir = ''
    resume_hint = "-Resume $sessionId"
    answer = $answer
}
if ($scenario -eq 'mismatch-provider') { $report.provider = 'DifferentProvider' }
if ($scenario -eq 'mismatch-model') { $report.model = 'different-model' }
if ($scenario -eq 'mismatch-cwd') { $report.cwd = Join-Path $Cwd 'different' }
if ($scenario -eq 'mismatch-check') { $report.model_check = 'mismatch' }
if ($scenario -eq 'mismatch-session' -and $Resume) { $report.session_id = "different-$Resume" }
if ($scenario -eq 'ephemeral') { $report.resume_hint = '' }
if ($cursorCollision) {
    $root = Join-Path ([IO.Path]::GetDirectoryName($traceDir)) 'agent-runs'
    $runName = (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + [Guid]::NewGuid().ToString('N').Substring(0, 8)
    $runDir = Join-Path $root $runName
    [IO.Directory]::CreateDirectory($runDir) | Out-Null
    $config = 'C:\Users\Example\.cursor\cli-config.json'
    $temporary = '{0}.{1}.01234567-abcd-4000-abcd-123456789abc.tmp' -f $config, $PID
    $rename = "Error: EPERM: operation not permitted, rename '{0}' -> '{1}'" -f $temporary, $config
    $busy = 'The process cannot access the file because it is being used by another process.'
    $lines = @($busy) * $busyCount + @($rename)
    # * AgentRelay skips blank lines, so stdout can be nonempty even when the relay sees no events.
    $rawOutput = if ($scenario -eq 'cursor-partial') { "`n" } else { '' }
    [IO.File]::WriteAllText((Join-Path $runDir 'stdout.txt'), $rawOutput, $utf8)
    [IO.File]::WriteAllText((Join-Path $runDir 'stderr.txt'), ($lines -join "`n") + "`n", $utf8)
    $report.status = 'failed'
    if (-not $Resume) {
        $report.session_id = ''
        $report.resume_hint = ''
    }
    $report.model_used = @()
    $report.model_check = 'unverified'
    $report.reason = 'the provider exited with code 1; Cursor printed no events on stdout'
    $report.run_dir = $runDir
    $report.answer = "DIAGNOSTICS (stderr tail):`r`n" + (($lines | Select-Object -Last 15) -join "`r`n")
    Write-JsonFile $OutputFile $report
    [IO.File]::WriteAllText($OutputFile + '.exit_code', '1', $utf8)
    exit 1
}
Write-JsonFile $OutputFile $report
[IO.File]::WriteAllText($OutputFile + '.exit_code', '0', $utf8)
exit 0
'''


def write_relay_stub(folder: Path) -> Path:
    """Create the offline relay, deliberately under PowerShell wildcard and quote characters."""
    folder.mkdir(parents=True)
    script = folder / "stub-relay's.ps1"
    script.write_text(RELAY_STUB, encoding="utf-8", newline="\n")
    return script


def relay_config(script: Path, models: dict, **overrides) -> dict:
    config = {
        "enabled": True,
        "relay_script": str(script),
        "shell": PWSH,
        "default_timeout_s": 30,
        "max_depth": 2,
        "models": models,
    }
    config.update(overrides)
    return config


@pytest.fixture
def relay(tmp_path, monkeypatch):
    if PWSH is None:
        pytest.skip("PowerShell 7 (pwsh) is not installed")
    traces = tmp_path / "relay-traces"
    traces.mkdir()
    script = write_relay_stub(tmp_path / "relay[1] scripts")
    # * Keep parallel offline shells from sharing first-run telemetry state in the test profile.
    monkeypatch.setenv("POWERSHELL_TELEMETRY_OPTOUT", "1")
    monkeypatch.setenv("FREEHAND_TEST_STUB_TRACE", str(traces))
    monkeypatch.setenv("FREEHAND_TEST_PYTHON", sys.executable)
    monkeypatch.delenv("FREEHAND_TEST_STUB_SCENARIO", raising=False)
    monkeypatch.delenv("FREEHAND_TEST_READY_PORT", raising=False)
    monkeypatch.delenv(shellenv.ENV_DISABLE_TOOLS, raising=False)
    monkeypatch.delenv(shellenv.ENV_DISABLE_SUBAGENT, raising=False)
    monkeypatch.delenv(shellenv.ENV_SUBAGENT_DEPTH, raising=False)
    monkeypatch.delenv(subagent.ENV_RELAY, raising=False)
    return SimpleNamespace(script=script, traces=traces)


@pytest.fixture
def cursor_config(tmp_path, monkeypatch, relay):
    # * Isolate the provider streams from AgentRelay runs outside the test.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    models = {"cursor": {"provider": "Cursor", "model": "grok-4.7-xhigh",
                         "mode_args": {"read_only": ["--mode", "ask"]}}}
    return relay_config(relay.script, models, default_model="cursor")


def make_agent(tmp_path: Path, config: dict | None = None, *, url: str = "http://127.0.0.1:1", **extra) -> Agent:
    h = make_session(tmp_path, url, subagent=config, **extra)
    agent = Agent(h)
    agent.log_to_stderr = False
    agent.start()
    return agent


def invoke(agent: Agent, args, call_id: str = "test-call") -> dict:
    return json.loads(subagent.run(agent, args, call_id, Cancelled))


def traces(relay) -> list[dict]:
    return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(relay.traces.glob("trace-*.json"))]


def contains_key(value, key: str) -> bool:
    if isinstance(value, dict):
        return key in value or any(contains_key(item, key) for item in value.values())
    if isinstance(value, list):
        return any(contains_key(item, key) for item in value)
    return False


def route_help_line(text: str, alias: str) -> str:
    matches = [line for line in text.splitlines() if alias in line]
    assert len(matches) == 1
    return matches[0]


def test_default_off_rejects_a_hallucinated_call_without_creating_artifacts(tmp_path):
    """A model-emitted name alone must not enable delegation or create a subagent artifact directory."""
    srv = FakeResponses([
        [call("subagent", 1, description="Inspect", prompt="Do not launch", model="route")],
        [say("finished")],
    ])
    try:
        agent = make_agent(tmp_path, url=srv.url)
        assert "subagent" not in [tool["name"] for tool in agent.tools]
        assert agent.submit("delegate") == ("replied", "finished")
    finally:
        srv.close()
    output = next(item["output"] for item in transcript(agent.h) if item.get("type") == "function_call_output")
    result = json.loads(output)
    assert result["status"] == "error"
    assert not (agent.h / "subagents").exists()
    assert all(tool["name"] != "subagent" for tool in srv.requests[0]["tools"])


@pytest.mark.parametrize("enabled,environment,expected", [
    (False, {}, False),
    (True, {}, True),
    (True, {shellenv.ENV_DISABLE_SUBAGENT: "1"}, False),
    (True, {shellenv.ENV_DISABLE_TOOLS: "1"}, False),
    (True, {shellenv.ENV_SUBAGENT_DEPTH: "1"}, True),
    (True, {shellenv.ENV_SUBAGENT_DEPTH: "2"}, False),
    (True, {shellenv.ENV_SUBAGENT_DEPTH: "3"}, False),
    (True, {shellenv.ENV_SUBAGENT_DEPTH: "abc"}, False),
    (True, {shellenv.ENV_SUBAGENT_DEPTH: "-1"}, False),
])
def test_gating_and_recursion_guards_fail_closed(tmp_path, monkeypatch, enabled, environment, expected):
    """Default-on exposure, ignored disable flags, or malformed depth treated as zero would permit recursion."""
    config = {"enabled": enabled, "max_depth": 2,
              "models": {"route": {"provider": "Pi", "model": "pi/model"}}}
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    agent = make_agent(tmp_path, config)
    names = [tool["name"] for tool in agent.tools]
    assert ("subagent" in names) is expected
    assert subagent.available(agent) is expected
    if not expected:
        result = invoke(agent, {"description": "Blocked", "prompt": "Blocked", "model": "route"})
        assert result["status"] == "error" and not (agent.h / "subagents").exists()


def test_descendant_guards_survive_restrictive_shell_environment_policy():
    """An environment exclusion rule must not strip the very flags that prevent nested tools and delegation."""
    env = {shellenv.ENV_DISABLE_SUBAGENT: "1", shellenv.ENV_DISABLE_TOOLS: "1",
           shellenv.ENV_SUBAGENT_DEPTH: "2", "UNRELATED": "drop"}
    filtered = shellenv.filter_env(env, {"inherit": "none", "exclude": ["*SUBAGENT*", "*TOOLS*"]})
    assert filtered == {key: env[key] for key in
                        (shellenv.ENV_DISABLE_SUBAGENT, shellenv.ENV_DISABLE_TOOLS, shellenv.ENV_SUBAGENT_DEPTH)}


@pytest.mark.parametrize("flag", ["--no-subagent", "--no-tools"])
def test_cli_disable_flags_reach_http_schema_and_restore_environment(tmp_path, isolated_home, monkeypatch, flag):
    """A CLI flag that only changes local state, leaks into the next invocation, or leaves wire tools is ineffective."""
    srv = FakeResponses([[say("done")]])
    config = {"enabled": True, "models": {"route": {"provider": "Pi", "model": "pi/model"}}}
    try:
        session.save_setting("api_base", srv.url)
        session.save_setting("model", "fake")
        session.save_setting("auth", "none")
        session.save_setting("subagent", config)
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv(shellenv.ENV_DISABLE_TOOLS, raising=False)
        monkeypatch.delenv(shellenv.ENV_DISABLE_SUBAGENT, raising=False)
        assert cli.main([flag, "-p", "hello"]) == 0
        assert shellenv.ENV_DISABLE_TOOLS not in os.environ
        assert shellenv.ENV_DISABLE_SUBAGENT not in os.environ
    finally:
        srv.close()
    body = srv.requests[0]
    names = [tool["name"] for tool in body["tools"]]
    assert "subagent" not in names
    headings = {line.strip("# ").casefold() for line in body["instructions"].splitlines() if line.startswith("## ")}
    assert "subagent" not in headings
    if flag == "--no-tools":
        assert body["tools"] == []


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows command-shell discovery")
def test_no_tools_cli_does_not_require_an_unused_git_bash(tmp_path, isolated_home, monkeypatch):
    """A headless no-tools run must not fail Git Bash discovery before contacting the scripted model server."""
    srv = FakeResponses([[say("done")]])
    try:
        session.save_setting("api_base", srv.url)
        session.save_setting("model", "fake")
        session.save_setting("auth", "none")
        session.save_setting("command_shell", "bash")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("FREEHAND_BASH", str(tmp_path / "missing" / "bash.exe"))
        assert cli.main(["--no-tools", "-p", "hello"]) == 0
    finally:
        srv.close()
    assert srv.requests[0]["tools"] == []


def provider_schema_case(kind: str, tmp_path: Path, monkeypatch, config: dict):
    if kind == "responses":
        srv = FakeResponses([[say("ok")]])
        extra = {}
    elif kind == "chat":
        srv = FakeChat([{"content": "ok"}])
        extra = {"provider": providers.CHAT}
    else:
        srv = FakeAnthropic([[anthropic_text("ok")]])
        monkeypatch.setenv("FH_SUBAGENT_TEST_KEY", "test-key")
        extra = {"provider": providers.ANTHROPIC, "api_key_env": "FH_SUBAGENT_TEST_KEY"}
    url = srv.url + "/v1" if kind == "chat" else srv.url
    return srv, make_agent(tmp_path, config, url=url, **extra)


@pytest.mark.parametrize("kind", ["responses", "chat", "anthropic"])
def test_provider_http_schemas_carry_the_same_subagent_contract(tmp_path, monkeypatch, kind):
    """Provider conversion must retain route help without exposing relay arguments or changing field requirements."""
    config = {
        "enabled": True,
        "default_model": "alpha" if kind == "responses" else None,
        "relay_script": "C:/fixture-private/relay.ps1",
        "models": {
            "zeta": {"provider": "Pi", "model": "pi/model", "description": "Investigate a repository",
                     "timeout_s": 42, "provider_args": ["--fh-private-route-flag", "FH_ROUTE_ARGUMENT_VALUE"],
                     "mode_args": {"read_only": ["--fh-read-only-flag"]}, "future_route_option": "kept"},
            "alpha": {"provider": "Cursor", "model": "cursor/model", "description": "Review a change"},
        },
    }
    srv, agent = provider_schema_case(kind, tmp_path, monkeypatch, config)
    try:
        assert agent.run() == 0
    finally:
        srv.close()
    body = srv.requests[0]
    if kind == "anthropic":
        spec = next(tool for tool in body["tools"] if tool["name"] == "subagent")
        schema = spec["input_schema"]
        assert spec["eager_input_streaming"] is True
    elif kind == "chat":
        wrapper = next(tool for tool in body["tools"] if tool["function"]["name"] == "subagent")
        assert wrapper["type"] == "function"
        spec = wrapper["function"]
        schema = spec["parameters"]
    else:
        spec = next(tool for tool in body["tools"] if tool["name"] == "subagent")
        schema = spec["parameters"]
        assert spec["strict"] is False
    expected_required = ["description", "prompt"] if kind == "responses" else ["description", "prompt", "model"]
    assert schema["required"] == expected_required
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]["mode"]["enum"]) == {"read_only", "read_write", "no_tools"}
    assert schema["properties"]["execution"]["type"] == "string"
    assert schema["properties"]["execution"]["enum"] == ["sequential", "parallel"]
    assert not contains_key(schema, "default")

    route_help = schema["properties"]["model"]["description"]
    alpha_line = route_help_line(route_help, "alpha")
    zeta_line = route_help_line(route_help, "zeta")
    route_lines = route_help.splitlines()
    assert route_lines.index(alpha_line) < route_lines.index(zeta_line)
    assert "Review a change" in alpha_line and "Investigate a repository" in zeta_line
    assert ("default" in alpha_line.casefold()) is (kind == "responses")
    assert "default" not in zeta_line.casefold()
    wire = json.dumps(spec)
    assert "FH_ROUTE_ARGUMENT_VALUE" not in wire and "--fh-private-route-flag" not in wire
    assert "--fh-read-only-flag" not in wire and config["relay_script"] not in wire

    if kind != "responses":
        agent.cfg["subagent"]["default_model"] = "alpha"
        optional = next(tool for tool in agent.tools if tool["name"] == "subagent")
        assert optional["parameters"]["required"] == ["description", "prompt"]
        optional_help = optional["parameters"]["properties"]["model"]["description"]
        assert "default" in route_help_line(optional_help, "alpha").casefold()


def test_copilot_provider_forwards_subagent_to_the_external_sdk_boundary(tmp_path):
    """Copilot must pass the same real Agent tool list to its SDK bridge instead of silently dropping delegation."""
    config = {"enabled": True, "models": {"route": {"provider": "Pi", "model": "pi/model"}}}
    agent = make_agent(tmp_path, config, url=providers.Copilot.api_base, provider=providers.COPILOT)
    requests = []

    class ExternalBridge:
        def request(self, operation, data, **kwargs):
            requests.append(copy.deepcopy(data))
            return {"output": {"role": "assistant", "content": "done"}, "usage": {}, "status": "completed"}

    agent.provider.bridge = ExternalBridge()
    assert agent.submit("hello") == ("replied", "done")
    assert len(requests) == 1
    spec = next(tool for tool in requests[0]["tools"] if tool["name"] == "subagent")
    assert spec["parameters"]["required"] == ["description", "prompt", "model"]


@pytest.mark.parametrize("kind", ["chat", "anthropic"])
def test_no_tools_http_payloads_cannot_reintroduce_invalid_tool_fields(tmp_path, monkeypatch, kind):
    """Strict providers reject tools=[] or tool_choice without tools, including fields reintroduced by request_extra."""
    config = {"enabled": True, "models": {"route": {"provider": "Pi", "model": "pi/model"}}}
    if kind == "chat":
        srv = FakeChat([{"content": "ok"}])
        agent = make_agent(tmp_path, config, url=srv.url + "/v1", provider=providers.CHAT,
                           request_extra={"tools": [{"type": "function"}], "tool_choice": "auto",
                                          "functions": [{"name": "legacy"}], "function_call": "auto"})
    else:
        srv = FakeAnthropic([[anthropic_text("ok")]])
        monkeypatch.setenv("FH_SUBAGENT_TEST_KEY", "test-key")
        agent = make_agent(tmp_path, config, url=srv.url, provider=providers.ANTHROPIC,
                           api_key_env="FH_SUBAGENT_TEST_KEY", parallel_tool_calls=False)
    monkeypatch.setenv(shellenv.ENV_DISABLE_TOOLS, "1")
    try:
        assert agent.run() == 0
    finally:
        srv.close()
    body = srv.requests[0]
    assert "tools" not in body and "tool_choice" not in body
    if kind == "chat":
        assert "functions" not in body and "function_call" not in body


def test_no_tools_anthropic_history_still_disables_new_tool_directives(tmp_path, monkeypatch):
    """A resumed no-tools turn with earlier tool_use/tool_result blocks must not advertise or select another tool."""
    srv = FakeAnthropic([[anthropic_text("continued")]])
    monkeypatch.setenv("FH_SUBAGENT_TEST_KEY", "test-key")
    config = {"enabled": True, "models": {"route": {"provider": "Pi", "model": "pi/model"}}}
    agent = make_agent(tmp_path, config, url=srv.url, provider=providers.ANTHROPIC,
                       api_key_env="FH_SUBAGENT_TEST_KEY", parallel_tool_calls=False)
    agent.items.extend([
        {"role": "assistant", "content": [tool_use("bash", 1, command="echo earlier")]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_bash_1", "content": "earlier"}]},
    ])
    monkeypatch.setenv(shellenv.ENV_DISABLE_TOOLS, "1")
    try:
        assert agent.submit("continue") == ("replied", "continued")
    finally:
        srv.close()
    body = srv.requests[0]
    assert any(block.get("type") == "tool_use" for message in body["messages"]
               if isinstance(message.get("content"), list) for block in message["content"])
    assert "tools" not in body and "tool_choice" not in body


def test_agent_dispatches_one_to_one_routes_and_exact_typed_provider_args(tmp_path, relay, monkeypatch):
    """Alias confusion or flattened PowerShell arrays would dispatch the wrong provider or alter native arguments."""
    models = {
        "pi": {"provider": "Pi", "model": "pi/model", "reasoning": "low",
               "provider_args": ["--flag", "", "two words"],
               "mode_args": {"read_only": ["--tools", "read,grep"]}},
        "freehand": {"provider": "Freehand", "model": "fh/model", "reasoning": "xhigh", "timeout_s": 41,
                     "provider_args": ["--provider", "openai-chat"]},
    }
    srv = FakeResponses([
        [call("subagent", 1, description="Route one", prompt="pi task", model="pi", mode="read_only",
              require_status=True)],
        [say("parent finished")],
    ])
    try:
        agent = make_agent(tmp_path, relay_config(relay.script, models), url=srv.url)
        assert agent.submit("delegate") == ("replied", "parent finished")
    finally:
        srv.close()
    second = invoke(agent, {"description": "Route two", "prompt": "fh task", "model": "freehand"}, "second")
    assert second["status"] == "ok"
    first = next(trace for trace in traces(relay) if "\npi task\n" in trace["prompt"])
    second_trace = next(trace for trace in traces(relay) if trace["prompt"].endswith("fh task\n"))
    assert first["provider"] == "Pi" and first["model"] == "pi/model" and first["reasoning"] == "low"
    assert first["provider_args"] == ["--flag", "", "two words", "--tools", "read,grep"]
    assert first["new"] is True and first["json"] is True and first["keep_run"] is True
    assert first["require_status"] is True and first["unexpected_args"] == []
    assert first["timeout_s"] == "30" and second_trace["timeout_s"] == "41"
    assert first["cwd"] == str(Path(agent.cfg["workdir"]).resolve())
    assert "\npi task\n" in first["prompt"]
    assert second_trace["provider"] == "Freehand" and second_trace["model"] == "fh/model"
    assert second_trace["reasoning"] == "xhigh"
    assert second_trace["provider_args"] == ["--no-subagent", "--provider", "openai-chat"]
    assert second_trace["disable_subagent"] == "1" and second_trace["depth"] == "1"
    assert not second_trace["envelope"]


def test_settings_snapshot_is_stable_within_turn_and_refreshes_on_next_prompt(tmp_path, relay):
    """A mid-turn Settings edit must not change wire bytes or dispatch until the next submitted user prompt."""
    saved = []

    def change_routes(_body):
        operation = {"action": "edit", "alias": "replacement", "previous_alias": "original",
                     "route": {"model": "replacement/model", "description": "Fresh route"}}
        saved.append(web.request("/api/settings/subagent", operation))
        return [call("subagent", 2, description="Second", prompt="second", model="original", mode="read_only")]

    srv = FakeResponses([
        [call("subagent", 1, description="First", prompt="first", model="original", mode="read_only")],
        change_routes,
        [say("first turn finished")],
        [call("subagent", 3, description="Third", prompt="third", mode="read_only")],
        [say("second turn finished")],
        [say("third turn finished")],
    ])
    web = None
    try:
        config = relay_config(relay.script, {"original": {"provider": "Pi", "model": "original/model"}},
                              default_model="original")
        session.save_setting("api_base", srv.url)
        session.save_setting("model", "fake")
        session.save_setting("auth", "none")
        session.save_setting("subagent", config)
        web = Client(tmp_path / "project")
        session.set_trust(web.hub.cwd, True)
        status, made = web.request("/api/sessions", {})
        assert status == 200
        sid, seen = made["id"], []
        web.events(sid, seen)

        def submit(text):
            offset = len(seen)
            assert web.request(f"/api/sessions/{sid}/message", {"text": text}) == (200, {"result": "started"})
            wait_until(lambda: any(e["type"] == "idle" for e in seen[offset:]), what=f"the turn for {text}")

        submit("first user prompt")
        assert len(saved) == 1 and saved[0][0] == 200
        submit("second user prompt")
        submit("unchanged settings prompt")
    finally:
        if web is not None:
            web.close()
        srv.close()

    assert [e["status"] for e in seen if e["type"] == "turn_end"] == ["replied"] * 3
    assert len(srv.requests) == 6

    def wire_tools(index):
        return json.dumps(srv.requests[index]["tools"], ensure_ascii=False, separators=(",", ":")).encode()

    assert wire_tools(0) == wire_tools(1) == wire_tools(2)
    assert wire_tools(3) == wire_tools(4) == wire_tools(5)
    assert wire_tools(0) != wire_tools(3)
    refreshed = next(tool for tool in srv.requests[3]["tools"] if tool["name"] == "subagent")
    refreshed_help = refreshed["parameters"]["properties"]["model"]["description"]
    replacement_line = route_help_line(refreshed_help, "replacement")
    assert "Fresh route" in replacement_line and "default" in replacement_line.casefold()
    assert "original" not in refreshed_help

    attempts = traces(relay)
    assert len(attempts) == 3
    first = next(trace for trace in attempts if trace["prompt"].endswith("first\n"))
    second = next(trace for trace in attempts if trace["prompt"].endswith("second\n"))
    third = next(trace for trace in attempts if trace["prompt"].endswith("third\n"))
    assert first["model"] == second["model"] == "original/model"
    assert third["model"] == "replacement/model"
    assert "git --no-optional-locks" in first["prompt"]


def test_unknown_routes_and_missing_relay_fail_before_process_launch(tmp_path, relay, monkeypatch):
    """Configuration errors must be deterministic JSON errors, not a fallback provider or a delayed process failure."""
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    agent = make_agent(tmp_path, relay_config(relay.script, models))
    unknown = invoke(agent, {"description": "Bad route", "prompt": "stop", "model": "missing"}, "unknown")
    assert unknown["status"] == "error" and "route" in unknown["reason"]

    agent.cfg["subagent"]["relay_script"] = None
    monkeypatch.delenv(subagent.ENV_RELAY, raising=False)
    missing = invoke(agent, {"description": "No relay", "prompt": "stop", "model": "route"}, "missing")
    assert missing["status"] == "error"
    agent.cfg["subagent"]["relay_script"] = str(tmp_path / "does-not-exist.ps1")
    absent = invoke(agent, {"description": "Absent relay", "prompt": "stop", "model": "route"}, "absent")
    assert absent["status"] == "error"
    assert traces(relay) == []


@pytest.mark.skipif(os.name != "nt", reason="requires renamed Windows PowerShell 5.1")
def test_early_powershell_refusal_is_diagnosed_without_a_pipe_error(tmp_path, relay):
    """A renamed PowerShell 5.1 must produce the stable PS7 refusal, not BrokenPipeError or a generic relay failure."""
    system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    legacy = system_root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if not legacy.is_file():
        pytest.skip("Windows PowerShell 5.1 is not installed")
    wrapper = tmp_path / "legacy-shell.exe"
    shutil.copyfile(legacy, wrapper)
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    agent = make_agent(tmp_path, relay_config(relay.script, models, shell=str(wrapper)))
    result = invoke(agent, {"description": "Legacy shell", "prompt": "task", "model": "route"})
    assert result["status"] == "error" and "PowerShell 7" in result["reason"]
    assert result["exit_code"] == 2
    assert traces(relay) == []


def test_invalid_settings_are_rejected_and_agent_keeps_its_previous_config(tmp_path, isolated_home):
    """Invalid route fields must fail validation without replacing a running Agent's last valid configuration."""
    isolated_home.mkdir()
    (isolated_home / "config.json").write_text(json.dumps({"subagent": {"enabled": "yes"}}), encoding="utf-8")
    with pytest.raises(session.SettingsError):
        session.read_settings()

    config = {"enabled": True, "models": {"route": {"provider": "Pi", "model": "pi/model"}},
              "future_option": {"preserved": True}}
    for description in ("Review route", "🤖" * 512, None):
        config["models"]["route"]["description"] = description
        subagent.validate_config(config)
    for description in (42, "", " ", " leading", "trailing ", "two\nlines", "bad\x00text", "x" * 513):
        config["models"]["route"]["description"] = description
        with pytest.raises(ValueError):
            subagent.validate_config(config)
    config["models"]["route"]["description"] = "Review route"
    agent = make_agent(tmp_path, config)
    assert agent.cfg["subagent"]["future_option"] == {"preserved": True}
    previous = copy.deepcopy(agent.cfg)
    data = json.loads((agent.h / "config.json").read_text(encoding="utf-8"))
    data["subagent"]["models"]["route"]["provider"] = "unknown"
    (agent.h / "config.json").write_text(json.dumps(data), encoding="utf-8")
    agent.load_config()
    assert agent.cfg == previous


@pytest.mark.parametrize("empty_home", [False, True], ids=["exact-copy", "empty-home"])
def test_legacy_sessions_keep_explicit_overrides_and_follow_home_after_repeated_writes(tmp_path, empty_home):
    """Legacy copies follow home writes, while explicit null and disabled local sections never inherit enablement."""
    disabled = (False, None, {})
    if empty_home:
        raw_sections = {"null": None, "disabled": {"enabled": False, "models": {}}, "inherited": None}
        expected = {"null": disabled, "disabled": disabled, "inherited": disabled}
        session.write_settings({"future_root": {"keep": True}})
    else:
        baseline = {"enabled": True, "default_model": "baseline",
                    "models": {"baseline": {"provider": "Pi", "model": "baseline/model"}}}
        override = {"enabled": True, "default_model": "local",
                    "models": {"local": {"provider": "Cursor", "model": "local/model"}}}
        independent = subagent.merge_config({"enabled": True, "default_model": "independent",
                                             "models": {"independent": {"provider": "Kimi", "model": "ind/model"}}})
        raw_sections = {"copied": baseline, "override": override, "independent": independent, "null": None}
        expected = {
            "copied": (True, "baseline", {"baseline": "baseline/model"}),
            "override": (True, "local", {"local": "local/model"}),
            "independent": (True, "independent", {"independent": "ind/model"}),
            "null": disabled,
        }
        session.write_settings({"subagent": baseline, "future_root": {"keep": True}})
    directories = {}
    for name, raw in raw_sections.items():
        work = tmp_path / f"{name}-work"
        work.mkdir()
        if name == "inherited":
            directory = session.create(work, interactive=True)
        else:
            directory = session.create(work, interactive=True, overrides={"subagent": copy.deepcopy(raw)})
        path = directory / "config.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config.pop("subagent_source", None)
        if name == "inherited":
            assert "subagent" not in config
        else:
            assert config["subagent"] == raw
        path.write_text(json.dumps(config), encoding="utf-8")
        directories[name] = directory

    def route_state(name):
        agent = Agent(directories[name])
        agent.log_to_stderr = False
        agent.start()
        config = agent.cfg["subagent"]
        return (config["enabled"], config["default_model"],
                {alias: route["model"] for alias, route in config["models"].items()})

    def assert_routes():
        for name, state in expected.items():
            assert route_state(name) == state

    assert_routes()
    if empty_home:
        session.save_subagent_settings({"action": "add", "alias": "fresh",
                                        "route": {"provider": "Pi", "model": "fresh/model"}})
        expected["inherited"] = (False, None, {"fresh": "fresh/model"})
        assert_routes()
        session.save_subagent_settings({"action": "update", "values": {"enabled": True, "default_model": "fresh"}})
        expected["inherited"] = (True, "fresh", {"fresh": "fresh/model"})
        assert_routes()
    else:
        session.save_subagent_settings({"action": "edit", "alias": "fresh", "previous_alias": "baseline",
                                        "route": {"model": "fresh/model"}})
        expected["copied"] = (True, "fresh", {"fresh": "fresh/model"})
        assert_routes()
        session.save_subagent_settings({"action": "edit", "alias": "final", "previous_alias": "fresh",
                                        "route": {"model": "final/model"}})
        expected["copied"] = (True, "final", {"final": "final/model"})
        assert_routes()
    assert session.read_settings()["future_root"] == {"keep": True}


@pytest.mark.parametrize("scenario", ["mismatch-provider", "mismatch-model", "mismatch-cwd", "mismatch-check"])
def test_exit_zero_report_identity_mismatch_is_an_error(tmp_path, relay, monkeypatch, scenario):
    """A forged or misrouted successful report must never be accepted as provenance for the requested delegation."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", scenario)
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    agent = make_agent(tmp_path, relay_config(relay.script, models))
    result = invoke(agent, {"description": "Check identity", "prompt": "task", "model": "route"})
    assert result["status"] == "error" and result["exit_code"] == 0 and result["resume_id"] is None


def test_no_tools_legacy_retry_keeps_guards_and_detects_exit_zero_mutation(tmp_path, relay, monkeypatch):
    """Legacy flag rejection must not drop recursion guards or let an exit-0 file mutation masquerade as success."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "legacy-create")
    models = {"route": {"provider": "Freehand", "model": "fh/model",
                        "provider_args": ["--provider", "openai-chat"]}}
    agent = make_agent(tmp_path, relay_config(relay.script, models))
    result = invoke(agent, {"description": "No tools", "prompt": "task", "model": "route", "mode": "no_tools"})
    created = str((Path(agent.cfg["workdir"]) / "created.txt").resolve())
    assert result["status"] == "violation" and result["underlying_status"] == "ok"
    assert result["integrity"]["status"] == "changed" and created in result["integrity"]["created"]
    assert result["resume_id"] is None
    attempts = traces(relay)
    assert len(attempts) == 2
    rejected = [attempt for attempt in attempts if "--no-subagent" in attempt["provider_args"]]
    retried = [attempt for attempt in attempts if "--no-subagent" not in attempt["provider_args"]]
    assert len(rejected) == len(retried) == 1
    assert "--no-tools" in rejected[0]["provider_args"]
    assert "--no-tools" not in retried[0]["provider_args"]
    for attempt in attempts:
        assert attempt["disable_subagent"] == "1" and attempt["disable_tools"] == "1"
        assert attempt["depth"] == "1" and not attempt["envelope"]
    metadata = json.loads(Path(result["metadata"]).read_text(encoding="utf-8"))
    assert metadata["retried_without_freehand_flags"] is True and len(metadata["logs"]["attempts"]) == 2
    assert metadata["logs"]["stdout"].endswith("stdout-retry.log")
    assert created in metadata["integrity"]["created"]


def test_non_freehand_no_tools_uses_only_its_configured_restrictions(tmp_path, relay, monkeypatch):
    """Freehand-only flags and environment tool bans must not leak into another provider's no-tools route."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "none")
    models = {"route": {"provider": "Pi", "model": "pi/model",
                        "provider_args": ["--base"], "mode_args": {"no_tools": ["--no-tools"]}}}
    agent = make_agent(tmp_path, relay_config(relay.script, models))
    result = invoke(agent, {"description": "Native restriction", "prompt": "task", "model": "route",
                            "mode": "no_tools"})
    assert result["status"] == "ok"
    trace = traces(relay)[0]
    assert trace["provider_args"] == ["--base", "--no-tools"]
    assert "--no-subagent" not in trace["provider_args"]
    assert trace["disable_tools"] is None and trace["disable_subagent"] == "1"
    assert "Mode: no_tools" in trace["prompt"]
    assert "git --no-optional-locks" not in trace["prompt"]


@pytest.mark.parametrize("git_repo", [False, True])
@pytest.mark.parametrize("scenario", ["none", "create", "modify", "delete"])
def test_read_only_before_after_scan_in_git_and_plain_directories(tmp_path, relay, monkeypatch, git_repo, scenario):
    """Before/after scanning must catch creation, same-size modification and deletion even when the child exits zero."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", scenario)
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    agent = make_agent(tmp_path, relay_config(relay.script, models))
    work = Path(agent.cfg["workdir"])
    existing = work / "existing.txt"
    existing.write_bytes(b"original")
    if git_repo:
        subprocess.run(["git", "init", "-q", str(work)], check=True)
        object_file = work / ".git" / "objects" / "ab" / "object"
        object_file.parent.mkdir(parents=True, exist_ok=True)
        object_file.write_bytes(b"object")
    for folder in (".venv", "node_modules"):
        bulky = work / folder / "package"
        bulky.parent.mkdir(exist_ok=True)
        bulky.write_text("content", encoding="utf-8")
    result = invoke(agent, {"description": "Audit", "prompt": "task", "model": "route"})
    target = (work / ("existing.txt" if scenario in ("modify", "delete") else "created.txt")).resolve()
    if scenario == "none":
        assert result["status"] == "ok" and result["integrity"]["status"] == "clean"
        assert result["integrity"]["counts"] == {"created": 0, "modified": 0, "deleted": 0, "unreadable": 0}
        metadata = json.loads(Path(result["metadata"]).read_text(encoding="utf-8"))
        integrity = metadata["integrity"]
        assert integrity["strategy"] == ("git" if git_repo else "metadata")
        assert integrity["hashed"] > 0 if git_repo else integrity["metadata"] > 0
    else:
        key = {"create": "created", "modify": "modified", "delete": "deleted"}[scenario]
        assert result["status"] == "violation" and result["underlying_status"] == "ok"
        assert result["exit_code"] == 0 and result["integrity"]["status"] == "changed"
        assert str(target) in result["integrity"][key]
        metadata = json.loads(Path(result["metadata"]).read_text(encoding="utf-8"))
        assert str(target) in metadata["integrity"][key]


def test_non_link_reparse_points_are_not_treated_as_symlinks():
    """Cloud placeholder metadata must remain auditable without opening it; only link reparse tags are redirects."""
    cloud = SimpleNamespace(st_mode=stat.S_IFREG, st_reparse_tag=0x9000001A,
                            st_file_attributes=subagent._REPARSE)
    symlink = SimpleNamespace(st_mode=stat.S_IFREG, st_reparse_tag=subagent._SYMLINK_TAG,
                              st_file_attributes=subagent._REPARSE)
    junction = SimpleNamespace(st_mode=stat.S_IFDIR, st_reparse_tag=subagent._MOUNT_POINT_TAG,
                               st_file_attributes=subagent._REPARSE)
    assert not subagent._is_link(cloud) and subagent._metadata_reparse(cloud)
    assert subagent._is_link(symlink) and not subagent._metadata_reparse(symlink)
    assert subagent._is_link(junction) and not subagent._metadata_reparse(junction)


def test_read_write_artifacts_output_budget_and_resume(tmp_path, relay, monkeypatch):
    """Read-write output must stay whole on disk while its summary is bounded and a real -Resume keeps the route."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "long-write")
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    agent = make_agent(tmp_path, relay_config(relay.script, models, default_model="route", max_output_chars=64))
    first = invoke(agent, {"description": "Write", "prompt": "new task", "mode": "read_write"}, "new-call")
    assert first["status"] == "ok" and first["integrity"]["status"] == "skipped"
    assert len(first["summary"]) == 64 and first["resume_id"]
    artifact = Path(first["artifact"])
    assert artifact.read_text(encoding="utf-8") == "x" * 25000
    assert (Path(agent.cfg["workdir"]) / "delegated.txt").is_file()
    for name in ("prompt.md", "stdout.log", "stderr.log", "report.json", "meta.json", "output.txt"):
        assert (artifact.parent / name).is_file(), name
    catalog = json.loads((agent.h / "subagents" / "sessions.json").read_text(encoding="utf-8"))
    binding = catalog[first["resume_id"]]
    assert binding["route"] == "route" and binding["model"] == "pi/model"

    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "none")
    resumed = invoke(agent, {"description": "Continue", "prompt": "continue task", "mode": "read_write",
                             "resume_id": first["resume_id"]}, "resume-call")
    assert resumed["status"] == "ok" and resumed["resume_id"] == first["resume_id"]
    new_trace = next(trace for trace in traces(relay) if trace["prompt"].endswith("new task\n"))
    resume_trace = next(trace for trace in traces(relay) if trace["prompt"].endswith("continue task\n"))
    assert "git --no-optional-locks" not in new_trace["prompt"]
    assert new_trace["new"] is True and not new_trace["resume"]
    assert resume_trace["new"] is False and resume_trace["resume"] == binding["relay_session_id"]
    assert resume_trace["provider"] == binding["provider"] and resume_trace["model"] == binding["model"]


def test_resume_rejects_unknown_mismatched_route_and_cwd_before_launch(tmp_path, relay):
    """Resume identifiers must not cross unknown ids, routes, changed model configuration, or working directories."""
    models = {"route": {"provider": "Pi", "model": "pi/model"},
              "other": {"provider": "Cursor", "model": "cursor/model"}}
    agent = make_agent(tmp_path, relay_config(relay.script, models, default_model="route"))
    first = invoke(agent, {"description": "New", "prompt": "new", "mode": "read_write"}, "first")
    assert first["status"] == "ok" and first["resume_id"]
    other = tmp_path / "other-work"
    other.mkdir()
    cases = [
        {"resume_id": "unknown", "description": "Unknown", "prompt": "stop"},
        {"resume_id": first["resume_id"], "model": "other", "description": "Route", "prompt": "stop"},
        {"resume_id": first["resume_id"], "cwd": str(other), "description": "Directory", "prompt": "stop"},
    ]
    before = len(traces(relay))
    for index, args in enumerate(cases):
        assert invoke(agent, args, f"invalid-{index}")["status"] == "error"
    agent.cfg["subagent"]["models"]["route"]["model"] = "changed/model"
    changed = invoke(agent, {"resume_id": first["resume_id"], "description": "Changed", "prompt": "stop"}, "changed")
    assert changed["status"] == "error"
    assert len(traces(relay)) == before


def test_resume_rejects_a_different_relay_session_id(tmp_path, relay, monkeypatch):
    """A resume report belonging to another relay session must fail identity verification rather than continue it."""
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    agent = make_agent(tmp_path, relay_config(relay.script, models, default_model="route"))
    first = invoke(agent, {"description": "New", "prompt": "new", "mode": "read_write"}, "first")
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "mismatch-session")
    resumed = invoke(agent, {"description": "Wrong session", "prompt": "continue", "mode": "read_write",
                             "resume_id": first["resume_id"]}, "resume")
    assert resumed["status"] == "error" and resumed["exit_code"] == 0 and resumed["resume_id"] is None


def test_ephemeral_relay_session_does_not_issue_an_unusable_resume_id(tmp_path, relay, monkeypatch):
    """An empty resume hint describes an ephemeral provider session and must not create a catalog continuation."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "ephemeral")
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    agent = make_agent(tmp_path, relay_config(relay.script, models))
    result = invoke(agent, {"description": "Ephemeral", "prompt": "task", "model": "route", "mode": "read_write"})
    assert result["status"] == "ok" and result["resume_id"] is None
    assert not (agent.h / "subagents" / "sessions.json").exists()


def test_freehand_resume_reapplies_no_tools_without_leaking_into_read_write(tmp_path, relay, monkeypatch):
    """Resume strips new-only options, reapplies no-tools guards, then permits read-write on the next call."""
    models = {"route": {"provider": "Freehand", "model": "fh/model", "provider_args": [
        "--provider", "openai-chat", "--api-base", "http://127.0.0.1:9", "--api-key-env", "TEST_KEY",
        "--command-shell", "cmd",
    ]}}
    agent = make_agent(tmp_path, relay_config(relay.script, models, default_model="route"))
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "legacy")
    first = invoke(agent, {"description": "New", "prompt": "first", "mode": "read_write"}, "first")
    assert first["status"] == "ok" and first["resume_id"]
    restricted = invoke(agent, {"description": "Restricted", "prompt": "second", "mode": "no_tools",
                                "resume_id": first["resume_id"]}, "restricted")
    assert restricted["status"] == "ok"
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "none")
    writable = invoke(agent, {"description": "Writable", "prompt": "third", "mode": "read_write",
                              "resume_id": first["resume_id"]}, "writable")
    assert writable["status"] == "ok"

    new_only = {"--provider", "--api-base", "--api-key-env", "--command-shell"}
    for trace in traces(relay):
        if trace["resume"]:
            assert not new_only.intersection(trace["provider_args"])
    second = [trace for trace in traces(relay) if trace["prompt"].endswith("second\n")]
    assert len(second) == 2
    assert all(trace["disable_tools"] == "1" and trace["disable_subagent"] == "1" for trace in second)
    primary = next(trace for trace in second if "--no-tools" in trace["provider_args"])
    retried = next(trace for trace in second if "--no-tools" not in trace["provider_args"])
    assert "--no-subagent" in primary["provider_args"] and "--no-subagent" not in retried["provider_args"]
    third = next(trace for trace in traces(relay) if trace["prompt"].endswith("third\n"))
    assert third["disable_tools"] is None and "--no-tools" not in third["provider_args"]


def test_prompt_and_literal_paths_preserve_special_characters_without_injection(tmp_path, relay, monkeypatch):
    """Prompt/path metacharacters must remain literal UTF-8 data rather than becoming PowerShell commands."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "none")
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    agent = make_agent(tmp_path, relay_config(relay.script, models))
    work = tmp_path / "work [1] ' $env; & (test)"
    work.mkdir()
    prompt = ("double \" single ' $([IO.File]::WriteAllText('pwned','1')) ` ; | &\r\n"
              "second line\nКириллица 中文\n````markdown\n```\n")
    result = invoke(agent, {"description": "Literal safety", "prompt": prompt, "model": "route",
                            "cwd": str(work), "require_status": True})
    assert result["status"] == "ok"
    trace = traces(relay)[0]
    assert trace["cwd"] == str(work.resolve())
    assert prompt in trace["prompt"]
    assert trace["provider_args"] == []
    assert trace["require_status"] is True
    assert not (work / "pwned").exists()
    report = json.loads(Path(result["report"]).read_text(encoding="utf-8"))
    assert report["answer"].endswith("STATUS: complete")


def test_invalid_cwd_and_arguments_are_rejected_before_launch(tmp_path, relay):
    """Missing/file/NUL paths and malformed tool arguments must never reach the relay process."""
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    agent = make_agent(tmp_path, relay_config(relay.script, models))
    regular_file = tmp_path / "regular-file"
    regular_file.write_text("not a directory", encoding="utf-8")
    cases = [
        {"description": "Missing", "prompt": "stop", "model": "route", "cwd": str(tmp_path / "missing")},
        {"description": "File", "prompt": "stop", "model": "route", "cwd": str(regular_file)},
        {"description": "Empty", "prompt": "stop", "model": "route", "cwd": ""},
        {"description": "NUL", "prompt": "stop", "model": "route", "cwd": "a\x00b"},
        {"description": "", "prompt": "stop", "model": "route"},
        {"description": "Blank", "prompt": " ", "model": "route"},
        {"description": "Mode", "prompt": "stop", "model": "route", "mode": "invalid"},
        {"description": "Execution", "prompt": "stop", "model": "route", "execution": "invalid"},
        {"description": "Timeout", "prompt": "stop", "model": "route", "timeout_s": 0},
        {"description": "Boolean", "prompt": "stop", "model": "route", "timeout_s": True},
        {"description": "Status", "prompt": "stop", "model": "route", "require_status": "yes"},
    ]
    for index, args in enumerate(cases):
        assert invoke(agent, args, f"invalid-{index}")["status"] == "error"
    assert invoke(agent, ["not", "an", "object"], "non-object")["status"] == "error"
    assert traces(relay) == []


def open_process_handles(pids: list[int]):
    if os.name != "nt":
        return []
    import _winapi
    return [_winapi.OpenProcess(0x00100000, False, pid) for pid in pids]


def assert_processes_stopped(pids: list[int], handles: list) -> None:
    if os.name == "nt":
        import _winapi
        for handle in handles:
            assert _winapi.WaitForSingleObject(handle, 5000) == 0
        return
    for pid in pids:
        result = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
        assert result.returncode != 0 or not result.stdout.strip() or result.stdout.lstrip().startswith("Z"), (
            pid, result.stdout, result.stderr)


def ready_message(listener: socket.socket) -> dict:
    connection, _ = listener.accept()
    with connection:
        return json.loads(connection.makefile("rb").readline())


def test_timeout_terminates_the_hung_relay_and_grandchild(tmp_path, relay, monkeypatch):
    """A timed-out relay must return exit 124 without leaving its pwsh or grandchild process alive."""
    listener = socket.socket()
    listener.settimeout(20)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    monkeypatch.setenv("FREEHAND_TEST_READY_PORT", str(listener.getsockname()[1]))
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "hang")
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    agent = make_agent(tmp_path, relay_config(relay.script, models))
    handles = []
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(invoke, agent,
                                  {"description": "Timeout", "prompt": "hang", "model": "route", "timeout_s": 3},
                                  "timeout")
            try:
                ready = ready_message(listener)
                pids = [ready["pid"], ready["grandchild_pid"]]
                handles = open_process_handles(pids)
                result = running.result(timeout=20)
            finally:
                if not running.done():
                    agent.cancel()
        assert result["status"] == "timed_out" and result["exit_code"] == 124
        assert_processes_stopped(pids, handles)
        assert Path(result["metadata"]).is_file()
    finally:
        listener.close()
        if os.name == "nt":
            import _winapi
            for handle in handles:
                _winapi.CloseHandle(handle)


@pytest.mark.parametrize("mutates", [False, True])
def test_agent_cancel_records_a_paired_result_and_terminates_the_tree(tmp_path, relay, monkeypatch, mutates):
    """UI cancellation must reap the process tree and journal cancellation with an incomplete audit."""
    listener = socket.socket()
    listener.settimeout(20)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    monkeypatch.setenv("FREEHAND_TEST_READY_PORT", str(listener.getsockname()[1]))
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "mutate-hang" if mutates else "hang")
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    srv = FakeResponses([
        [call("subagent", 1, description="Cancel", prompt="hang", model="route", mode="read_only")],
    ])
    handles = []
    try:
        agent = make_agent(tmp_path, relay_config(relay.script, models), url=srv.url)
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(agent.submit, "delegate")
            try:
                ready = ready_message(listener)
                pids = [ready["pid"], ready["grandchild_pid"]]
                handles = open_process_handles(pids)
                agent.cancel()
                with pytest.raises(Cancelled):
                    running.result(timeout=20)
            finally:
                if not running.done():
                    agent.cancel()
        assert_processes_stopped(pids, handles)
    finally:
        listener.close()
        srv.close()
        if os.name == "nt":
            import _winapi
            for handle in handles:
                _winapi.CloseHandle(handle)
    journal_path = agent.h / "log" / "journal.jsonl"
    journal = [json.loads(line) for line in journal_path.read_text(encoding="utf-8").splitlines()]
    calls = [event for event in journal if event.get("kind") == "tool_call" and event.get("tool") == "subagent"]
    results = [event for event in journal if event.get("kind") == "tool_result" and event.get("tool") == "subagent"]
    assert len(calls) == len(results) == 1
    result = results[0]["result"]
    assert result["status"] == "cancelled"
    assert result["integrity"]["status"] == "incomplete" and result["integrity"]["incomplete"]
    outputs = [json.loads(item["output"]) for item in transcript(agent.h) if item.get("type") == "function_call_output"]
    assert outputs[-1]["status"] == result["status"]


def test_subagent_events_flow_through_control_renderers_and_safe_exports(tmp_path, isolated_home):
    """Violation/timeout/cancel must stay failures across control/UI/export, with ANSI, HTML and fences neutralized."""
    work = tmp_path / "work"
    work.mkdir()
    saved = session.create(work, interactive=True, project=False,
                           overrides={"model": "fake", "api_base": "http://127.0.0.1:1", "auth": "none"})
    agent = Agent(saved)
    agent.log_to_stderr = False
    agent.start()
    attack = "\x1b[31m<script>alert(1)</script> ````"
    base = {"route": "route", "provider": "Pi", "model": "pi/model", "mode": "read_only", "cwd": str(work),
            "duration_s": 0.25, "summary": "summary " + attack, "reason": "reason " + attack,
            "integrity": {"status": "changed", "counts": {"created": 1, "modified": 1, "deleted": 1},
                          "created": ["created " + attack], "modified": ["modified"], "deleted": ["deleted"],
                          "incomplete": False, "truncated": False}}
    payloads = [
        {**base, "status": "ok", "exit_code": 0, "integrity": {"status": "clean", "counts": {}}},
        {**base, "status": "violation", "underlying_status": "ok", "exit_code": 0},
        {**base, "status": "timed_out", "exit_code": 124},
        {**base, "status": "cancelled", "exit_code": None},
    ]
    args = {"description": "description " + attack, "prompt": "prompt " + attack, "model": "route"}
    for payload in payloads:
        agent.journal("tool_call", tool="subagent", args=json.dumps(args))
        agent.journal("tool_result", tool="subagent", result=payload)
    agent.journal("tool_call", tool="subagent", args='{"_truncated":')
    agent.journal("interrupt")
    agent.journal("assistant", text="after the interruption")
    agent.meta["model_calls"] = 1
    agent.save_meta()

    events = []
    controller = control.Controller(saved, work)
    try:
        controller.listeners.append(events.append)
        for payload in payloads:
            controller.observe("tool_start", {"name": "subagent", "args": args})
            assert controller.doing["label"].startswith("description")
            controller.observe("tool_end", {"name": "subagent", "args": args, "result": json.dumps(payload)})
    finally:
        controller.closed = True
        controller.suggestions.cancel()
    ends = [event for event in events if event.get("type") == "tool_end"]
    assert [event["ok"] for event in ends] == [True, False, False, False]
    assert ends[1]["subagent"]["status"] == "violation" and ends[1]["subagent"]["exit_code"] == 0

    history = [event for event in control.history(saved) if event.get("name") == "subagent"]
    assert [event["ok"] for event in history[:4]] == [True, False, False, False]
    assert history[-1]["status"] == "stopped" and history[-1]["done"] is False
    for live in (False, True):
        output = io.StringIO()
        renderer = ui.Renderer(Console(file=output, force_terminal=False, width=120), live=live, draw_spinner=False)
        for payload in payloads:
            renderer("tool_start", {"name": "subagent", "args": args})
            assert "Subagent" in renderer.doing()
            assert renderer.header_parts("subagent", args, 100)
            renderer("tool_end", {"name": "subagent", "args": args, "result": json.dumps(payload)})
            renderer.expand_last()
        for entry in export.timeline(saved):
            renderer.replay(entry)
        assert "\x1b" not in output.getvalue()

    json_output = io.StringIO()
    events_json = ui.JsonEvents(json_output)
    events_json("tool_start", {"name": "subagent", "args": args})
    events_json("tool_end", {"name": "subagent", "args": args, "result": json.dumps(payloads[1])})
    assert [json.loads(line)["type"] for line in json_output.getvalue().splitlines()] == ["tool_start", "tool_end"]

    html = export.export_html(saved)
    assert "<script>alert(1)</script>" not in html and "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "bad violation" in html and "bad timed" in html and "\x1b" not in html
    markdown = session.export_markdown(saved)
    tokens = MarkdownIt().parse(markdown)
    assert any(token.type == "fence" and "````" in token.content for token in tokens)
    assert any(token.type == "inline" and token.content == "after the interruption" for token in tokens)
    assert tokens[-2].type == "inline" and "1" in tokens[-2].content.split()


@pytest.mark.skipif(os.name != "nt", reason="requires the Windows file-attribute boundary")
@pytest.mark.parametrize("git_parent", [False, True], ids=["metadata-root", "git-parent"])
def test_cloud_reparse_directories_remain_auditable(tmp_path, relay, monkeypatch, git_parent):
    """A non-link reparse attribute on a directory must not turn a clean delegation into an audit error."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "none")
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    agent = make_agent(tmp_path, relay_config(relay.script, models))
    work = Path(agent.cfg["workdir"])
    cloud = work
    if git_parent:
        subprocess.run(["git", "init", "-q", str(work)], check=True)
        cloud = work / "cloud"
        cloud.mkdir()
        (cloud / "dirty.txt").write_text("untracked", encoding="utf-8")
    else:
        (work / "ordinary.txt").write_text("ordinary", encoding="utf-8")
    real_attributes = subagent._get_file_attributes
    extended = "\\\\?\\UNC\\" + str(cloud)[2:] if str(cloud).startswith("\\\\") else "\\\\?\\" + str(cloud)

    def cloud_attributes(name, level, data):
        found = real_attributes(name, level, data)
        if found and name in (str(cloud), extended):
            ctypes.cast(data, ctypes.POINTER(subagent._FileAttributes)).contents.flags |= subagent._REPARSE
        return found

    monkeypatch.setattr(subagent, "_get_file_attributes", cloud_attributes)
    result = invoke(agent, {"description": "Cloud directory", "prompt": "clean", "model": "route"})
    assert result["status"] == "ok", result
    assert result["integrity"]["status"] == "clean" and result["integrity"]["incomplete"] is False


@pytest.mark.parametrize("benign", [True, False], ids=["benign-warning", "permission-error"])
def test_git_stderr_does_not_corrupt_stdout_and_unreadable_input_fails_closed(
        tmp_path, relay, monkeypatch, benign):
    """Successful Git stdout must remain parseable across a warning, without hiding permission failures."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "none")
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    agent = make_agent(tmp_path, relay_config(relay.script, models))
    work = Path(agent.cfg["workdir"])
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    (work / "tracked.txt").write_text("content", encoding="utf-8")
    real_popen = subprocess.Popen
    warning = ("warning: fixture benign diagnostic" if benign else
               "warning: unable to access 'tracked.txt': Permission denied")
    trace = tmp_path / "git-wrapper.jsonl"
    monkeypatch.setenv("FREEHAND_TEST_GIT_WRAPPER_TRACE", str(trace))
    wrapper = "\n".join((
        "import json, os, subprocess, sys",
        "sys.stderr.write(sys.argv[1] + '\\n')",
        "rc = subprocess.call(sys.argv[2:])",
        "with open(os.environ['FREEHAND_TEST_GIT_WRAPPER_TRACE'], 'a', encoding='utf-8') as log:",
        "    log.write(json.dumps({'command': sys.argv[2:], 'returncode': rc}) + '\\n')",
        "sys.exit(rc)",
    ))

    def git_with_stderr(command, *args, **kwargs):
        if isinstance(command, list) and Path(command[0]).name.lower() in ("git", "git.exe"):
            command = [sys.executable, "-c", wrapper, warning, *command]
        return real_popen(command, *args, **kwargs)

    monkeypatch.setattr(subagent.subprocess, "Popen", git_with_stderr)
    result = invoke(agent, {"description": "Git streams", "prompt": "clean", "model": "route"})
    if benign:
        assert result["status"] == "ok", result
        assert result["integrity"]["status"] == "clean" and result["integrity"]["incomplete"] is False
    else:
        assert result["status"] == "error" and result["underlying_status"] == "ok"
        assert result["integrity"]["status"] == "incomplete" and result["integrity"]["incomplete"] is True
    records = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    assert any("--show-toplevel" in record["command"] and record["returncode"] == 0 for record in records)
    if benign:
        assert any("status" in record["command"] and record["returncode"] == 0 for record in records)
    for record in records:
        assert Path(record["command"][0]).name.lower() in ("git", "git.exe")
        assert record["returncode"] == (1 if "--verify" in record["command"] else 0)


def test_midturn_history_does_not_revive_a_failed_call(tmp_path):
    """A journaled tool error is complete even when a different call remains active in the same turn."""
    agent = make_agent(tmp_path)
    agent.journal("model_call", model="fake")
    agent.journal("tool_call", tool="bash", args=json.dumps({"command": "true", "timeout_s": "bad"}),
                  call_id="call_bash_invalid")
    agent.journal("tool_error", tool="bash", error="invalid timeout", call_id="call_bash_invalid")
    agent.journal("tool_call", tool="subagent",
                  args=json.dumps({"description": "Still running", "prompt": "wait", "model": "route"}),
                  call_id="call_subagent_running")
    cards = {entry["call_id"]: entry for entry in control.history(agent.h) if entry.get("call_id")}
    assert not cards["call_bash_invalid"].get("active")
    assert cards["call_subagent_running"]["active"] is True
    assert cards["call_subagent_running"]["done"] is False


def test_sibling_binding_does_not_violate_an_enclosing_audit(tmp_path, relay, monkeypatch):
    """Publishing another call's resume binding must not dirty a read-only cwd that contains agent.h."""
    listener = socket.socket()
    listener.settimeout(20)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    monkeypatch.setenv("FREEHAND_TEST_READY_PORT", str(listener.getsockname()[1]))
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "hold")
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    container = tmp_path / "container"
    sibling = container / "sibling"
    srv = FakeResponses([
        [call("subagent", 1, description="Publish", prompt="publish binding", model="route",
              cwd=str(sibling), execution="parallel"),
         call("subagent", 2, description="Audit", prompt="audit sibling", model="route",
              cwd=str(container), execution="parallel")],
        [say("finished")],
    ])
    pool = ThreadPoolExecutor(max_workers=1)
    connections = {}
    try:
        sibling.mkdir(parents=True)
        agent = make_agent(container, relay_config(relay.script, models), url=srv.url)
        running = pool.submit(agent.submit, "delegate")
        try:
            for _ in range(2):
                connection, _ = listener.accept()
                ready = json.loads(connection.makefile("rb").readline())
                connections[ready["pid"]] = connection
            attempts = {trace["pid"]: trace for trace in traces(relay)}
            first = next(pid for pid, trace in attempts.items() if trace["prompt"].endswith("publish binding\n"))
            second = next(pid for pid, trace in attempts.items() if trace["prompt"].endswith("audit sibling\n"))
            connections[first].sendall(b"release\n")
            connections[first].close()
            del connections[first]
            catalog = agent.h / "subagents" / "sessions.json"

            def catalog_ready():
                try:
                    data = json.loads(catalog.read_text(encoding="utf-8"))
                except (FileNotFoundError, PermissionError):
                    return False
                return len(data) == 1

            wait_until(catalog_ready, what="the first sibling's persisted binding")
            connections[second].sendall(b"release\n")
            connections[second].close()
            del connections[second]
            assert running.result(timeout=20) == ("replied", "finished")
        finally:
            for connection in connections.values():
                connection.close()
            if not running.done():
                agent.cancel()
    finally:
        pool.shutdown(wait=True)
        listener.close()
        srv.close()
    outputs = [json.loads(item["output"]) for item in transcript(agent.h)
               if item.get("type") == "function_call_output"]
    assert [item["status"] for item in outputs] == ["ok", "ok"], outputs
    assert outputs[1]["integrity"]["status"] == "clean", outputs[1]


class _HoldGate:
    """Loopback relay boundary that holds each child and measures simultaneous ready children."""

    def __init__(self, monkeypatch):
        self.listener = socket.socket()
        self.listener.settimeout(20)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen()
        monkeypatch.setenv("FREEHAND_TEST_READY_PORT", str(self.listener.getsockname()[1]))
        monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "hold")
        self.ready = queue.Queue()
        self.max_active = 0
        self.active = 0
        self.lock = threading.Lock()
        self.by_pid = {}
        self.connections = set()
        self.closed = False
        self.thread = threading.Thread(target=self._accept, daemon=True)
        self.thread.start()

    def _accept(self):
        while not self.closed:
            try:
                connection, _ = self.listener.accept()
            except (OSError, socket.timeout):
                return
            with self.lock:
                self.connections.add(connection)
            try:
                connection.settimeout(20)
                ready = json.loads(connection.makefile("rb").readline())
                with self.lock:
                    pid = ready["pid"]
                    self.by_pid[pid] = connection
                    self.active += 1
                    self.max_active = max(self.max_active, self.active)
                self.ready.put(ready)
            except (OSError, ValueError, socket.timeout):
                with self.lock:
                    self.connections.discard(connection)
                connection.close()
                return

    def next(self):
        return self.ready.get(timeout=20)

    def release(self, pid):
        with self.lock:
            connection = self.by_pid.pop(pid)
            self.connections.discard(connection)
            self.active -= 1
        connection.sendall(b"release\n")
        connection.close()

    def close(self):
        self.closed = True
        with self.lock:
            connections = list(self.connections)
            self.connections.clear()
            self.by_pid.clear()
            self.active = 0
        for connection in connections:
            connection.close()
        self.listener.close()
        self.thread.join(timeout=2)


def test_subagent_parallel_and_audit_config_bounds_and_legacy_defaults(isolated_home):
    """The 16-agent ceiling, typed values, and old config defaults must survive the real settings writer."""
    isolated_home.mkdir()
    session.settings_path().write_text(json.dumps({"subagent": {"enabled": False}}), encoding="utf-8")
    normalized = session.subagent_settings(session.read_settings()["subagent"])
    assert normalized["max_parallel"] == 16 and normalized["audit"] == "auto"
    for maximum in (1, 16):
        saved = session.save_subagent_settings({"action": "update", "values": {"max_parallel": maximum}})
        assert saved["max_parallel"] == maximum and type(saved["max_parallel"]) is int
    for audit in ("auto", "git", "off"):
        saved = session.save_subagent_settings({"action": "update", "values": {"audit": audit}})
        assert saved["audit"] == audit
    for key, values in {
        "max_parallel": (0, 17, True, "4", None),
        "audit": ("invalid", None, True),
    }.items():
        for value in values:
            before = session.settings_path().read_bytes()
            with pytest.raises(ValueError):
                session.save_subagent_settings({"action": "update", "values": {key: value}})
            assert session.settings_path().read_bytes() == before


@pytest.mark.parametrize("execution", [None, "sequential", "parallel"], ids=["default", "sequential", "parallel"])
def test_execution_overlap_completion_order_and_transcript_order(tmp_path, relay, monkeypatch, execution):
    """Sequential calls hand off strictly; parallel calls overlap and may finish in inverted order."""
    gate = _HoldGate(monkeypatch)
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    args = {"model": "route", "mode": "read_only"}
    first = {"description": "First", "prompt": "first", **args}
    second = {"description": "Second", "prompt": "second", **args}
    if execution is not None:
        first["execution"] = second["execution"] = execution
    srv = FakeResponses([
        [call("subagent", 1, **first), call("subagent", 2, **second)],
        [say("finished")],
    ])
    pool = ThreadPoolExecutor(max_workers=1)
    running = None
    events = []
    try:
        agent = make_agent(tmp_path, relay_config(relay.script, models, audit="off"), url=srv.url)
        agent.observer = lambda kind, data: events.append((kind, data))
        running = pool.submit(agent.submit, "delegate")
        if execution == "parallel":
            one, two = gate.next(), gate.next()
            attempts = {trace["pid"]: trace for trace in traces(relay)}
            by_prompt = {trace["prompt"].rsplit("\n", 2)[-2]: pid for pid, trace in attempts.items()}
            assert set(by_prompt) == {"first", "second"}
            gate.release(by_prompt["second"])
            wait_until(lambda: any(kind == "tool_end" and data.get("call_id") == "call_subagent_2"
                                   for kind, data in events), what="the second child to finish first")
            assert not any(kind == "tool_end" and data.get("call_id") == "call_subagent_1"
                           for kind, data in events)
            gate.release(by_prompt["first"])
        else:
            one = gate.next()
            trace = next(trace for trace in traces(relay) if trace["pid"] == one["pid"])
            assert trace["prompt"].endswith("first\n")
            gate.release(one["pid"])
            two = gate.next()
            trace = next(trace for trace in traces(relay) if trace["pid"] == two["pid"])
            assert trace["prompt"].endswith("second\n")
            gate.release(two["pid"])
        assert running.result(timeout=20) == ("replied", "finished")
        assert gate.max_active == (2 if execution == "parallel" else 1)
    finally:
        if running is not None and not running.done():
            agent.cancel()
        gate.close()
        pool.shutdown(wait=True)
        srv.close()
    outputs = [(item["call_id"], json.loads(item["output"])) for item in transcript(agent.h)
               if item.get("type") == "function_call_output"]
    assert [call_id for call_id, _ in outputs] == ["call_subagent_1", "call_subagent_2"]
    assert [result["status"] for _, result in outputs] == ["ok", "ok"]
    journal = [json.loads(line) for line in (agent.h / "log" / "journal.jsonl").read_text().splitlines()]
    starts = [event["call_id"] for event in journal if event.get("kind") == "tool_call"]
    assert starts == ["call_subagent_1", "call_subagent_2"]


def test_parallel_cap_queues_work_and_preserves_result_order(tmp_path, relay, monkeypatch):
    """Four ready children with a two-worker cap must never have more than two in the relay at once."""
    gate = _HoldGate(monkeypatch)
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    srv = FakeResponses([
        [call("subagent", number, description=f"Task {number}", prompt=f"task {number}", model="route",
              execution="parallel") for number in range(1, 5)],
        [say("finished")],
    ])
    pool = ThreadPoolExecutor(max_workers=1)
    running = None
    try:
        agent = make_agent(tmp_path, relay_config(relay.script, models, max_parallel=2, audit="off"), url=srv.url)
        running = pool.submit(agent.submit, "delegate")
        first, second = gate.next(), gate.next()
        gate.release(first["pid"])
        third = gate.next()
        gate.release(second["pid"])
        fourth = gate.next()
        gate.release(third["pid"])
        gate.release(fourth["pid"])
        assert running.result(timeout=20) == ("replied", "finished")
        assert gate.max_active == 2
    finally:
        if running is not None and not running.done():
            agent.cancel()
        gate.close()
        pool.shutdown(wait=True)
        srv.close()
    outputs = [item for item in transcript(agent.h) if item.get("type") == "function_call_output"]
    assert [item["call_id"] for item in outputs] == [f"call_subagent_{number}" for number in range(1, 5)]
    assert [json.loads(item["output"])["status"] for item in outputs] == ["ok"] * 4
    assert {trace["prompt"].rsplit("\n", 2)[-2] for trace in traces(relay)} == {
        f"task {number}" for number in range(1, 5)}


def test_cursor_parallel_wave_recovers_only_startup_collisions(tmp_path, relay, cursor_config, monkeypatch):
    """Four pre-event failures recover without replaying the healthy first launch or cross-wiring results."""
    gate = _HoldGate(monkeypatch)
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "cursor-wave")
    tasks = ["cursor success", *(f"cursor collision {busy_count}" for busy_count in (0, 1, 10, 9))]
    calls = [call("subagent", number, description=task, prompt=task, mode="read_only", execution="parallel",
                  require_status=True) for number, task in enumerate(tasks, 1)]
    srv = FakeResponses([calls, [say("finished")]])
    pool = ThreadPoolExecutor(max_workers=1)
    running = None
    try:
        agent = make_agent(tmp_path, cursor_config, url=srv.url)
        running = pool.submit(agent.submit, "delegate")
        first_pids = {gate.next()["pid"] for _ in tasks}
        healthy = next(trace["pid"] for trace in traces(relay) if f"\n{tasks[0]}\n" in trace["prompt"])
        for pid in first_pids - {healthy}:
            gate.release(pid)
        # * Recovery can proceed while the healthy child and other retries are still running.
        retry_pids = {gate.next()["pid"] for _ in tasks[1:]}
        for pid in retry_pids | {healthy}:
            gate.release(pid)
        assert running.result(timeout=20) == ("replied", "finished")
    finally:
        if running is not None and not running.done():
            agent.cancel()
        gate.close()
        pool.shutdown(wait=True)
        srv.close()

    dispatches = {trace["pid"]: trace for trace in traces(relay)}
    assert set(dispatches) == first_pids | retry_pids
    outputs = [item for item in transcript(agent.h) if item.get("type") == "function_call_output"]
    assert [item["call_id"] for item in outputs] == [item["call_id"] for item in calls]
    catalog = json.loads((agent.h / "subagents" / "sessions.json").read_text(encoding="utf-8"))
    bindings = set()
    for index, (task, item) in enumerate(zip(tasks, outputs)):
        result = json.loads(item["output"])
        assert result["status"] == "ok" and result["exit_code"] == 0
        assert result["integrity"]["status"] == "clean"
        metadata = json.loads(Path(result["metadata"]).read_text(encoding="utf-8"))
        attempts = metadata["logs"]["attempts"]
        assert [attempt["exit_code"] for attempt in attempts] == ([1, 0] if index else [0])
        assert metadata["retried_without_freehand_flags"] is False
        first, final = attempts[0], attempts[-1]
        initial_call, final_call = dispatches[first["pid"]], dispatches[final["pid"]]
        assert f"\n{task}\n" in final_call["prompt"]
        if index:
            assert final["pid"] in retry_pids
            for field in ("provider", "model", "reasoning", "cwd", "prompt", "provider_args", "require_status",
                          "new", "resume"):
                assert final_call[field] == initial_call[field]
            assert Path(first["relay_stdout"]).read_bytes() == b""
            assert b"EPERM" in Path(first["relay_stderr"]).read_bytes()
            assert json.loads(Path(first["report"]).read_text(encoding="utf-8"))["status"] == "failed"
            assert Path(result["report"]).name == "report-retry.json"
        else:
            assert final["pid"] == healthy
        assert result["report"] == final["report"]
        final_report = json.loads(Path(result["report"]).read_text(encoding="utf-8"))
        assert Path(result["artifact"]).read_text(encoding="utf-8").splitlines()[-1] == "STATUS: complete"
        bindings.add(result["resume_id"])
        assert catalog[result["resume_id"]]["relay_session_id"] == final_report["session_id"]
    assert len(bindings) == len(tasks) and set(catalog) == bindings


@pytest.mark.parametrize("guard", ["read_write", "resumed", "partial-stdout"])
def test_cursor_collision_does_not_replay_unsafe_calls(tmp_path, relay, cursor_config, monkeypatch, guard):
    """A config rename error must not replay writing, resuming, or ambiguous provider work."""
    agent = make_agent(tmp_path, cursor_config)
    args = {"description": "Check replay guard", "prompt": "review"}
    if guard == "read_write":
        args["mode"] = "read_write"
    if guard == "resumed":
        initial = invoke(agent, args, "initial")
        assert initial["status"] == "ok" and initial["resume_id"]
        args["resume_id"] = initial["resume_id"]
    before = len(traces(relay))
    scenario = "cursor-partial" if guard == "partial-stdout" else "cursor-repeat"
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", scenario)

    result = invoke(agent, args)

    assert result["status"] == "error" and result["exit_code"] == 1 and result["resume_id"] is None
    assert len(traces(relay)) == before + 1


@pytest.mark.parametrize("retry", ["repeat", "no-report"])
def test_cursor_collision_retry_failure_uses_final_attempt(tmp_path, relay, cursor_config, monkeypatch, retry):
    """A failed retry must stop and must not substitute the initial report for a missing final one."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", f"cursor-{retry}")
    agent = make_agent(tmp_path, cursor_config)
    result = invoke(agent, {"description": "Check recovery failure", "prompt": "review", "mode": "no_tools"})

    assert result["status"] == "error" and result["exit_code"] == 1 and result["resume_id"] is None
    assert len(traces(relay)) == 2
    metadata = json.loads(Path(result["metadata"]).read_text(encoding="utf-8"))
    first, final = metadata["logs"]["attempts"]
    assert Path(first["report"]).is_file()
    if retry == "no-report":
        assert "report" not in result and "report" not in metadata["logs"]
        assert "EPERM" not in result["summary"]
    else:
        assert result["report"] == final["report"] != first["report"]
        assert Path(final["report"]).is_file()


@pytest.mark.parametrize("barrier", ["bash", "sequential", "invalid"])
def test_parallel_waves_respect_strict_tool_barriers(tmp_path, relay, monkeypatch, barrier):
    """A shell command, sequential child, or invalid call must separate independent parallel waves."""
    gate = _HoldGate(monkeypatch)
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    marker = tmp_path / "bash-barrier"
    reports = [tmp_path / "session" / "subagents" / f"call_subagent_{number}" / "report.json"
               for number in (1, 2)]
    common = {"model": "route", "execution": "parallel"}
    calls = [call("subagent", 1, description="Before one", prompt="before one", **common),
             call("subagent", 2, description="Before two", prompt="before two", **common)]
    if barrier == "bash":
        command = " && ".join([f"test -f {shlex.quote(path.as_posix())}" for path in reports]
                              + [f"printf complete > {shlex.quote(marker.as_posix())}"])
        calls.append(call("bash", 3, command=command))
    elif barrier == "sequential":
        calls.append(call("subagent", 3, description="Barrier", prompt="barrier", model="route",
                          execution="sequential"))
    else:
        calls.append(call("subagent", 3, description="Invalid", prompt="invalid", model="route",
                          execution="invalid"))
    calls += [call("subagent", 4, description="After one", prompt="after one", **common),
              call("subagent", 5, description="After two", prompt="after two", **common)]
    srv = FakeResponses([calls, [say("finished")]])
    pool = ThreadPoolExecutor(max_workers=1)
    running = None
    events = []
    try:
        agent = make_agent(tmp_path, relay_config(relay.script, models, audit="off"), url=srv.url)
        agent.observer = lambda kind, data: events.append((kind, data))
        running = pool.submit(agent.submit, "delegate")
        before = [gate.next(), gate.next()]
        for ready in before:
            gate.release(ready["pid"])
        if barrier == "sequential":
            middle = gate.next()
            trace = next(trace for trace in traces(relay) if trace["pid"] == middle["pid"])
            assert trace["prompt"].endswith("barrier\n")
            assert all(path.is_file() for path in reports)
            gate.release(middle["pid"])
        after = [gate.next(), gate.next()]
        if barrier == "bash":
            assert marker.is_file()
        for ready in after:
            gate.release(ready["pid"])
        assert running.result(timeout=20) == ("replied", "finished")
    finally:
        if running is not None and not running.done():
            agent.cancel()
        gate.close()
        pool.shutdown(wait=True)
        srv.close()
    outputs = [item for item in transcript(agent.h) if item.get("type") == "function_call_output"]
    expected_ids = [item["call_id"] for item in calls]
    assert [item["call_id"] for item in outputs] == expected_ids
    if barrier == "invalid":
        assert json.loads(outputs[2]["output"])["status"] == "error"
    assert all(not trace["prompt"].endswith("invalid\n") for trace in traces(relay))
    ends = [data.get("call_id") for kind, data in events if kind == "tool_end"]
    barrier_id = "call_bash_3" if barrier == "bash" else "call_subagent_3"
    assert max(ends.index("call_subagent_1"), ends.index("call_subagent_2")) < ends.index(barrier_id)
    assert ends.index(barrier_id) < min(ends.index("call_subagent_4"), ends.index("call_subagent_5"))


def test_parallel_bindings_both_persist_and_resume(tmp_path, relay, monkeypatch):
    """Two completions must leave two valid catalog bindings that independently resume their relay sessions."""
    gate = _HoldGate(monkeypatch)
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    config = relay_config(relay.script, models, default_model="route", audit="off")
    srv = FakeResponses([
        [call("subagent", 1, description="One", prompt="new one", execution="parallel"),
         call("subagent", 2, description="Two", prompt="new two", execution="parallel")],
        [say("finished")],
    ])
    pool = ThreadPoolExecutor(max_workers=1)
    running = None
    try:
        agent = make_agent(tmp_path, config, url=srv.url)
        running = pool.submit(agent.submit, "delegate")
        for ready in (gate.next(), gate.next()):
            gate.release(ready["pid"])
        assert running.result(timeout=20) == ("replied", "finished")
    finally:
        if running is not None and not running.done():
            agent.cancel()
        gate.close()
        srv.close()
        pool.shutdown(wait=True)
    outputs = [json.loads(item["output"]) for item in transcript(agent.h)
               if item.get("type") == "function_call_output"]
    identifiers = [result["resume_id"] for result in outputs]
    assert len(set(identifiers)) == 2 and all(identifiers)
    catalog = json.loads((agent.h / "subagents" / "sessions.json").read_text(encoding="utf-8"))
    assert set(catalog) == set(identifiers)
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "none")
    for index, resume_id in enumerate(identifiers, 1):
        result = invoke(agent, {"description": f"Resume {index}", "prompt": f"resume {index}",
                                "resume_id": resume_id}, f"resume-{index}")
        assert result["status"] == "ok" and result["resume_id"] == resume_id
        trace = next(trace for trace in traces(relay) if trace["prompt"].endswith(f"resume {index}\n"))
        assert trace["resume"] == catalog[resume_id]["relay_session_id"]


def git_fixture(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


def init_git_repo(cwd: Path) -> None:
    git_fixture(cwd, "init", "-q")
    git_fixture(cwd, "config", "user.name", "Test")
    git_fixture(cwd, "config", "user.email", "test@example.invalid")
    git_fixture(cwd, "config", "commit.gpgsign", "false")


def tool_outputs(agent: Agent) -> list[dict]:
    return [json.loads(item["output"]) for item in transcript(agent.h)
            if item.get("type") == "function_call_output" and item["call_id"].startswith("call_subagent_")]


def test_parallel_cancel_reaps_active_children_and_pairs_queued_work(tmp_path, relay, monkeypatch):
    """Cancelling a capped wave must stop active trees, suppress queued launch, and preserve all result pairs."""
    listener = socket.socket()
    listener.settimeout(20)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    monkeypatch.setenv("FREEHAND_TEST_READY_PORT", str(listener.getsockname()[1]))
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "hang")
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    srv = FakeResponses([[
        call("subagent", number, description=f"Task {number}", prompt=f"task {number}", model="route",
             execution="parallel") for number in range(1, 4)
    ]])
    handles = []
    pids = []
    try:
        config = relay_config(relay.script, models, max_parallel=2)
        agent = make_agent(tmp_path, config, url=srv.url)
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(agent.submit, "delegate")
            try:
                ready = [ready_message(listener), ready_message(listener)]
                pids = [pid for message in ready for pid in (message["pid"], message["grandchild_pid"])]
                handles = open_process_handles(pids)
                agent.cancel()
                with pytest.raises(Cancelled):
                    running.result(timeout=20)
            finally:
                if not running.done():
                    agent.cancel()
        assert_processes_stopped(pids, handles)
    finally:
        listener.close()
        srv.close()
        if os.name == "nt":
            import _winapi
            for handle in handles:
                _winapi.CloseHandle(handle)
    attempts = traces(relay)
    assert len(attempts) == 2 and all(not trace["prompt"].endswith("task 3\n") for trace in attempts)
    journal = [json.loads(line) for line in (agent.h / "log" / "journal.jsonl").read_text().splitlines()]
    calls = [event for event in journal if event.get("kind") == "tool_call"]
    results = [event for event in journal if event.get("kind") == "tool_result"]
    assert [event["call_id"] for event in calls] == [f"call_subagent_{number}" for number in range(1, 4)]
    assert len(results) == 3
    assert all(result["result"]["status"] == "cancelled" for result in results)
    outputs = tool_outputs(agent)
    assert [result["status"] for result in outputs] == ["cancelled"] * 3
    assert all(result["integrity"]["status"] == "incomplete" for result in outputs[:2])
    assert outputs[2]["integrity"]["status"] == "skipped"


def test_same_cwd_wave_uses_one_shared_git_snapshot_pair(tmp_path, relay, monkeypatch):
    """Equivalent cwd spellings in one wave must produce one before/after Git status pair, not two pairs."""
    gate = _HoldGate(monkeypatch)
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    srv = FakeResponses([[call("subagent", 1, description="One", prompt="one", model="route",
                               execution="parallel"),
                          call("subagent", 2, description="Two", prompt="two", model="route",
                               execution="parallel")], [say("finished")]])
    pool = ThreadPoolExecutor(max_workers=1)
    running = None
    commands = []
    try:
        agent = make_agent(tmp_path, relay_config(relay.script, models), url=srv.url)
        work = Path(agent.cfg["workdir"])
        (work / "tracked.txt").write_text("tracked", encoding="utf-8")
        (work / "nested").mkdir()
        init_git_repo(work)
        git_fixture(work, "add", "tracked.txt")
        git_fixture(work, "commit", "-m", "initial")
        for item in srv.script[0]:
            args = json.loads(item["arguments"])
            args["cwd"] = str(work if args["prompt"] == "one" else work / "nested" / "..")
            item["arguments"] = json.dumps(args)
        real_popen = subprocess.Popen

        def observe_git(command, *args, **kwargs):
            if isinstance(command, list) and Path(command[0]).name.lower() in ("git", "git.exe"):
                commands.append(command)
            return real_popen(command, *args, **kwargs)

        monkeypatch.setattr(subagent.subprocess, "Popen", observe_git)
        running = pool.submit(agent.submit, "delegate")
        for ready in (gate.next(), gate.next()):
            gate.release(ready["pid"])
        assert running.result(timeout=20) == ("replied", "finished")
    finally:
        if running is not None and not running.done():
            agent.cancel()
        gate.close()
        pool.shutdown(wait=True)
        srv.close()
    assert [result["status"] for result in tool_outputs(agent)] == ["ok", "ok"]
    status = [command for command in commands if "status" in command]
    roots = [command for command in commands if "--show-toplevel" in command]
    assert len(status) == len(roots) == 2
    assert all("--no-optional-locks" in command for command in commands)


def test_mixed_access_same_cwd_is_observed_not_misattributed(tmp_path, relay, monkeypatch):
    """A parallel read_write mutation must not become a violation for its read_only sibling."""
    gate = _HoldGate(monkeypatch)
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "mixed-access")
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    srv = FakeResponses([
        [call("subagent", 1, description="Restricted", prompt="restricted", model="route", mode="read_only",
              execution="parallel"),
         call("subagent", 2, description="Writer", prompt="writer", model="route", mode="read_write",
              execution="parallel")],
        [say("finished")],
    ])
    pool = ThreadPoolExecutor(max_workers=1)
    running = None
    try:
        agent = make_agent(tmp_path, relay_config(relay.script, models), url=srv.url)
        work = Path(agent.cfg["workdir"])
        init_git_repo(work)
        (work / "tracked.txt").write_text("tracked", encoding="utf-8")
        git_fixture(work, "add", "tracked.txt")
        git_fixture(work, "commit", "-m", "initial")
        running = pool.submit(agent.submit, "delegate")
        children = [gate.next(), gate.next()]
        for child in children:
            gate.release(child["pid"])
        assert running.result(timeout=20) == ("replied", "finished")
    finally:
        if running is not None and not running.done():
            agent.cancel()
        gate.close()
        pool.shutdown(wait=True)
        srv.close()
    assert gate.max_active == 2
    outputs = tool_outputs(agent)
    created = str((work / "created.txt").resolve())
    assert [result["status"] for result in outputs] == ["ok", "ok"]
    for result in outputs:
        assert result["integrity"]["status"] == "observed"
        assert result["integrity"]["concurrent_read_write_in_same_cwd"] is True
        assert created in result["integrity"]["created"]


@pytest.mark.parametrize("scenario,target", [
    ("dirty-same-size", "dirty.txt"),
    ("stage-dirty", "dirty.txt"),
    ("unstage-staged", "staged.txt"),
    ("restage-staged", "staged.txt"),
])
def test_git_audit_detects_dirty_content_and_index_transitions(tmp_path, relay, monkeypatch, scenario, target):
    """Already-dirty content and staged-state transitions must remain visible even when porcelain XY is unchanged."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", scenario)
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    agent = make_agent(tmp_path, relay_config(relay.script, models))
    work = Path(agent.cfg["workdir"])
    init_git_repo(work)
    dirty, staged = work / "dirty.txt", work / "staged.txt"
    dirty.write_text("aaaaa", encoding="utf-8")
    staged.write_text("aaaaa", encoding="utf-8")
    git_fixture(work, "add", "dirty.txt", "staged.txt")
    git_fixture(work, "commit", "-m", "initial")
    if scenario in ("dirty-same-size", "stage-dirty"):
        dirty.write_text("bbbbb", encoding="utf-8")
    else:
        staged.write_text("stage-one", encoding="utf-8")
        git_fixture(work, "add", "staged.txt")
    result = invoke(agent, {"description": "Dirty audit", "prompt": "mutate", "model": "route"})
    assert result["status"] == "violation" and result["underlying_status"] == "ok"
    assert str((work / target).resolve()) in result["integrity"]["modified"]
    full = json.loads(Path(result["metadata"]).read_text(encoding="utf-8"))["integrity"]
    assert full["hashed"] >= 2 and full["strategy"] == "git"


def test_git_dirty_hash_budget_is_separate_and_large_dirty_files_use_metadata(tmp_path, relay, monkeypatch):
    """The non-Git total hash cap must not truncate Git dirty hashing; oversized Git files still avoid content reads."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "dirty-same-size")
    monkeypatch.setattr(subagent, "AUDIT_MAX_HASH_TOTAL_BYTES", 1)
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    agent = make_agent(tmp_path, relay_config(relay.script, models))
    work = Path(agent.cfg["workdir"])
    init_git_repo(work)
    dirty = work / "dirty.txt"
    dirty.write_text("aaaaa", encoding="utf-8")
    git_fixture(work, "add", "dirty.txt")
    git_fixture(work, "commit", "-m", "initial")
    dirty.write_text("bbbbb", encoding="utf-8")
    result = invoke(agent, {"description": "Small cap", "prompt": "edit", "model": "route"})
    assert result["status"] == "violation"
    full = json.loads(Path(result["metadata"]).read_text(encoding="utf-8"))["integrity"]
    assert full["hashed"] == 2

    large = work / "large.bin"
    with large.open("wb") as stream:
        stream.truncate(subagent._GIT_MAX_HASH_FILE_BYTES + 1)
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "none")
    real_open = os.open
    large_opens = []

    def observe_large(file, flags, *args, **kwargs):
        path = Path(os.fsdecode(os.fspath(file)))
        if path == large:
            large_opens.append(path)
        return real_open(file, flags, *args, **kwargs)

    monkeypatch.setattr(subagent.os, "open", observe_large)
    clean = invoke(agent, {"description": "Large dirty", "prompt": "none", "model": "route"})
    assert clean["status"] == "ok" and clean["integrity"]["status"] == "clean"
    assert large_opens == []
    full = json.loads(Path(clean["metadata"]).read_text(encoding="utf-8"))["integrity"]
    assert full["metadata"] >= 2


@pytest.mark.parametrize("scenario", ["first-commit", "commit-empty", "commit-modify", "orphan"])
def test_git_audit_detects_head_transitions(tmp_path, relay, monkeypatch, scenario):
    """First, empty, modifying, and orphan transitions must all expose HEAD changes and their path semantics."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", scenario)
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    agent = make_agent(tmp_path, relay_config(relay.script, models))
    work = Path(agent.cfg["workdir"])
    init_git_repo(work)
    tracked = work / "committed.txt"
    tracked.write_text("original", encoding="utf-8")
    if scenario != "first-commit":
        git_fixture(work, "add", "committed.txt")
        git_fixture(work, "commit", "-m", "initial")
    result = invoke(agent, {"description": "HEAD audit", "prompt": "transition", "model": "route"})
    assert result["status"] == "violation" and result["underlying_status"] == "ok"
    assert result["integrity"]["head_changed"] is True
    path = str(tracked.resolve())
    if scenario == "first-commit":
        assert path in result["integrity"]["created"]
    elif scenario == "commit-modify":
        assert path in result["integrity"]["modified"]
    elif scenario == "orphan":
        assert path in result["integrity"]["deleted"]


@pytest.mark.parametrize("mutation", ["ignored", "special"])
def test_git_audit_scope_special_paths_and_ignored_io(tmp_path, relay, monkeypatch, mutation):
    """Ignored content and sibling writes stay out of scope, while a quoted Unicode path inside cwd is detected."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", f"scope-{mutation}")
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    agent = make_agent(tmp_path, relay_config(relay.script, models))
    work = Path(agent.cfg["workdir"])
    scope, ignored = work / "scope", work / "scope" / "ignored"
    ignored.mkdir(parents=True)
    (scope / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    (scope / "tracked.txt").write_text("tracked", encoding="utf-8")
    (work / "outside.txt").write_text("original", encoding="utf-8")
    with (ignored / "data.bin").open("wb") as stream:
        stream.truncate(subagent._GIT_MAX_HASH_FILE_BYTES + 1)
    init_git_repo(work)
    git_fixture(work, "add", ".")
    git_fixture(work, "commit", "-m", "initial")
    real_open = os.open
    ignored_opens = []

    def reject_ignored_open(file, flags, *args, **kwargs):
        path = Path(os.fsdecode(os.fspath(file)))
        if path.is_relative_to(ignored):
            ignored_opens.append(path)
            raise OSError("ignored content must not be opened")
        return real_open(file, flags, *args, **kwargs)

    monkeypatch.setattr(subagent.os, "open", reject_ignored_open)
    result = invoke(agent, {"description": "Scoped audit", "prompt": "mutate", "model": "route", "cwd": str(scope)})
    assert ignored_opens == []
    if mutation == "ignored":
        assert result["status"] == "ok" and result["integrity"]["status"] == "clean"
    else:
        special = scope / "special 'quote' Ω.txt"
        assert result["status"] == "violation"
        assert str(special.resolve()) in result["integrity"]["created"]


@pytest.mark.parametrize("audit", ["auto", "git"])
@pytest.mark.parametrize("scenario", ["create", "modify", "delete"])
def test_read_write_git_changes_are_observations_not_violations(tmp_path, relay, monkeypatch, audit, scenario):
    """A writable child must report its real Git changes without changing its successful status."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", scenario)
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    agent = make_agent(tmp_path, relay_config(relay.script, models, audit=audit))
    work = Path(agent.cfg["workdir"])
    init_git_repo(work)
    (work / "existing.txt").write_bytes(b"original")
    git_fixture(work, "add", "existing.txt")
    git_fixture(work, "commit", "-m", "initial")
    result = invoke(agent, {"description": "Writable", "prompt": "mutate", "model": "route", "mode": "read_write"})
    assert result["status"] == "ok" and result["integrity"]["status"] == "observed"
    key = {"create": "created", "modify": "modified", "delete": "deleted"}[scenario]
    target = work / ("created.txt" if scenario == "create" else "existing.txt")
    assert str(target.resolve()) in result["integrity"][key]


def test_audit_off_performs_no_external_workspace_audit_io(tmp_path, relay, monkeypatch):
    """Disabled auditing must permit a mutation without opening, walking, or running Git against the workspace."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "create")
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    agent = make_agent(tmp_path, relay_config(relay.script, models, audit="off"))
    work = Path(agent.cfg["workdir"])
    opened, walked, git_commands = [], [], []
    real_open, real_scandir, real_popen = os.open, os.scandir, subprocess.Popen

    def observe_open(file, flags, *args, **kwargs):
        path = Path(os.fsdecode(os.fspath(file)))
        if path.is_relative_to(work):
            opened.append(path)
        return real_open(file, flags, *args, **kwargs)

    def observe_scandir(path=None):
        if path is not None and Path(path).is_relative_to(work):
            walked.append(Path(path))
        return real_scandir(path)

    def observe_git(command, *args, **kwargs):
        if isinstance(command, list) and Path(command[0]).name.lower() in ("git", "git.exe"):
            git_commands.append(command)
        return real_popen(command, *args, **kwargs)

    monkeypatch.setattr(subagent.os, "open", observe_open)
    monkeypatch.setattr(subagent.os, "scandir", observe_scandir)
    monkeypatch.setattr(subagent.subprocess, "Popen", observe_git)
    result = invoke(agent, {"description": "No audit", "prompt": "create", "model": "route"})
    assert result["status"] == "ok" and result["integrity"]["status"] == "skipped"
    assert result["integrity"]["incomplete"] is False and (work / "created.txt").is_file()
    assert opened == [] and walked == [] and git_commands == []


def test_git_only_and_git_directory_without_worktree_skip_honestly(tmp_path, relay, monkeypatch):
    """No usable worktree means a skipped audit, not a metadata fallback under audit=git or inside .git."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "none")
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    agent = make_agent(tmp_path, relay_config(relay.script, models, audit="git"))
    work = Path(agent.cfg["workdir"])
    commands = []
    real_popen = subprocess.Popen

    def observe_git(command, *args, **kwargs):
        if isinstance(command, list) and Path(command[0]).name.lower() in ("git", "git.exe"):
            commands.append(command)
        return real_popen(command, *args, **kwargs)

    monkeypatch.setattr(subagent.subprocess, "Popen", observe_git)
    plain = invoke(agent, {"description": "No repository", "prompt": "plain", "model": "route"})
    assert plain["status"] == "ok" and plain["integrity"]["status"] == "skipped"
    assert plain["integrity"]["strategy"] == "none" and plain["integrity"]["incomplete"] is False
    assert not any("status" in command for command in commands)

    init_git_repo(work)
    agent.cfg["subagent"]["audit"] = "auto"
    inside = invoke(agent, {"description": "Git internals", "prompt": "inside", "model": "route",
                            "mode": "read_write", "cwd": str(work / ".git")})
    assert inside["status"] == "ok" and inside["integrity"]["status"] == "skipped"
    assert inside["integrity"]["strategy"] == "none"


def test_non_git_hash_budgets_and_bulky_trees_use_metadata(tmp_path, relay, monkeypatch):
    """Oversized, over-budget, and cache files must stay clean without their contents crossing os.open."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "none")
    monkeypatch.setattr(subagent, "AUDIT_MAX_HASH_FILE_BYTES", 16)
    monkeypatch.setattr(subagent, "AUDIT_MAX_HASH_TOTAL_BYTES", 16)
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    agent = make_agent(tmp_path, relay_config(relay.script, models))
    work = Path(agent.cfg["workdir"])
    small = {work / "a.txt", work / "b.txt"}
    for path in small:
        path.write_bytes(b"a" * 16)
    large = work / "large.txt"
    large.write_bytes(b"Z" * 32)
    bulky = []
    for folder in (".pytest_cache", "__pycache__", "target", "dist", "build", ".cache"):
        path = work / folder / "artifact.bin"
        path.parent.mkdir()
        path.write_bytes(b"x" * 16)
        bulky.append(path)
    real_open = os.open
    opened = []

    def observe_open(file, flags, *args, **kwargs):
        path = Path(os.fsdecode(os.fspath(file)))
        if path.is_relative_to(work):
            opened.append(path)
        return real_open(file, flags, *args, **kwargs)

    monkeypatch.setattr(subagent.os, "open", observe_open)
    result = invoke(agent, {"description": "Bounded audit", "prompt": "none", "model": "route"})
    assert result["status"] == "ok" and result["integrity"]["status"] == "clean"
    assert len(set(opened) & small) == 1
    assert large not in opened and not set(opened).intersection(bulky)
    full = json.loads(Path(result["metadata"]).read_text(encoding="utf-8"))["integrity"]
    assert full["hashed"] == 2 and full["metadata"] > 0


def test_non_git_entry_budget_returns_an_honest_incomplete_error(tmp_path, relay, monkeypatch):
    """Exhausting the entry budget must not relabel a partially scanned directory as clean."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "none")
    monkeypatch.setattr(subagent, "AUDIT_MAX_ENTRIES", 1)
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    agent = make_agent(tmp_path, relay_config(relay.script, models))
    work = Path(agent.cfg["workdir"])
    (work / "one.txt").write_text("one", encoding="utf-8")
    (work / "two.txt").write_text("two", encoding="utf-8")
    result = invoke(agent, {"description": "Entry budget", "prompt": "none", "model": "route"})
    assert result["status"] == "error" and result["underlying_status"] == "ok"
    assert result["integrity"]["status"] == "incomplete" and result["integrity"]["incomplete"] is True


@pytest.mark.parametrize("action", ["cancel", "timeout"])
def test_post_scan_stops_while_an_os_read_is_pending(tmp_path, relay, monkeypatch, action):
    """Stop and the time budget must bound only the final audit even though its real OS read remains blocked."""
    gate = _HoldGate(monkeypatch)
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    agent = make_agent(tmp_path, relay_config(relay.script, models))
    work = Path(agent.cfg["workdir"])
    target = work / "existing.txt"
    target.write_text("content", encoding="utf-8")
    identity = (target.stat().st_dev, target.stat().st_ino)
    if action == "timeout":
        monkeypatch.setattr(subagent, "AUDIT_MAX_SECONDS", 0.2)
    block_reads, release_read, read_started, read_finished = (threading.Event() for _ in range(4))
    real_read, real_scandir = os.read, os.scandir
    scans = []

    def blocking_read(descriptor, count):
        info = os.fstat(descriptor)
        if block_reads.is_set() and (info.st_dev, info.st_ino) == identity:
            read_started.set()
            release_read.wait()
            data = real_read(descriptor, count)
            read_finished.set()
            return data
        return real_read(descriptor, count)

    def observe_scandir(path=None):
        if path is not None and Path(path) == work:
            scans.append(Path(path))
        return real_scandir(path)

    monkeypatch.setattr(subagent.os, "read", blocking_read)
    monkeypatch.setattr(subagent.os, "scandir", observe_scandir)
    pool = ThreadPoolExecutor(max_workers=1)
    running = pool.submit(invoke, agent, {"description": "Post-scan", "prompt": "finish", "model": "route"}, "post")
    try:
        ready = gate.next()
        block_reads.set()
        gate.release(ready["pid"])
        assert read_started.wait(10)
        audited_started = time.monotonic()
        if action == "cancel":
            agent.cancel()
            with pytest.raises(subagent.Interrupted) as caught:
                running.result(timeout=5)
            result = json.loads(caught.value.result)
            assert result["status"] == "cancelled"
        else:
            result = running.result(timeout=5)
            assert result["status"] == "error" and result["underlying_status"] == "ok"
        assert time.monotonic() - audited_started < 5
        assert result["integrity"]["status"] == "incomplete" and result["integrity"]["incomplete"] is True
        assert not read_finished.is_set()
        assert len(scans) == 2
    finally:
        if not running.done():
            agent.cancel()
        release_read.set()
        if read_started.is_set():
            assert read_finished.wait(5)
        gate.close()
        pool.shutdown(wait=True)


def test_out_of_order_call_ids_correlate_control_tui_and_both_exports(tmp_path):
    """Completion order must not cross results between cards, terminal blocks, HTML, or Markdown."""
    h = make_session(tmp_path, "http://127.0.0.1:1")
    controller = control.Controller(h, tmp_path / "work")
    events = []
    controller.listeners.append(events.append)
    args = {name: {"description": name, "prompt": f"{name} prompt", "model": "route"} for name in ("First", "Second")}
    payloads = {}
    for name in args:
        payloads[name] = {"status": "ok", "mode": "read_only", "route": "route", "provider": "Pi",
                          "model": "pi/model", "cwd": str(tmp_path / "work"), "exit_code": 0,
                          "duration_s": 0.1, "summary": f"{name.lower()} unique result",
                          "integrity": {"status": "clean", "incomplete": False}}
    try:
        for name, call_id in (("First", "c1"), ("Second", "c2")):
            controller.observe("tool_start", {"name": "subagent", "args": args[name], "call_id": call_id})
            controller.agent.journal("tool_call", tool="subagent", args=json.dumps(args[name]), call_id=call_id)
        controller.observe("tool_end", {"name": "subagent", "args": args["Second"],
                                       "result": json.dumps(payloads["Second"]), "call_id": "c2"})
        controller.agent.journal("tool_result", tool="subagent", result=payloads["Second"], call_id="c2")
        assert controller.doing["kind"] == "tool" and controller.doing["label"] == "First"
        mid = {entry["call_id"]: entry for entry in control.history(h) if entry.get("call_id")}
        assert mid["c1"]["active"] is True and mid["c1"]["done"] is False
        assert mid["c2"]["done"] is True and not mid["c2"].get("active")
        assert mid["c2"]["subagent"]["summary"] == "second unique result"
        controller.observe("tool_end", {"name": "subagent", "args": args["First"],
                                       "result": json.dumps(payloads["First"]), "call_id": "c1"})
        controller.agent.journal("tool_result", tool="subagent", result=payloads["First"], call_id="c1")
        assert controller.doing["kind"] == "thinking"
    finally:
        controller.closed = True
        controller.suggestions.cancel()
    ends = [event for event in events if event.get("type") == "tool_end"]
    assert [event["call_id"] for event in ends] == ["c2", "c1"]
    assert all(event["call_id"] for event in events if event["type"] in ("tool_start", "tool_end"))

    final = [entry for entry in control.history(h) if entry.get("name") == "subagent"]
    assert [entry["subagent"]["summary"] for entry in final] == ["first unique result", "second unique result"]
    assert all(entry["done"] and not entry.get("active") for entry in final)
    timeline = [entry for entry in export.timeline(h) if entry.get("kind") == "subagent"]
    assert [entry["args"]["description"] for entry in timeline] == ["First", "Second"]
    assert [entry["result"]["result"]["summary"] for entry in timeline] == [
        "first unique result", "second unique result"]

    cards = export.export_html(h).split('<details class="tool subagent')[1:]
    assert len(cards) == 2
    for card, name in zip(cards, ("First", "Second")):
        assert f'<span class="arg sub">{name}</span>' in card
        assert f'<pre class="out">{name.lower()} unique result</pre>' in card
    tokens = MarkdownIt().parse(session.export_markdown(h))
    for name in ("First", "Second"):
        start = next(index for index, token in enumerate(tokens)
                     if token.type == "fence" and f"description: {name}" in token.content)
        result = next(token for token in tokens[start + 1:]
                      if token.type == "fence" and token.content.startswith("status: ok"))
        assert f"{name.lower()} unique result" in result.content

    for live in (False, True):
        output = io.StringIO()
        renderer = ui.Renderer(Console(file=output, force_terminal=False, width=120), live=live, draw_spinner=False)
        for name, call_id in (("First", "c1"), ("Second", "c2")):
            renderer("tool_start", {"name": "subagent", "args": args[name], "call_id": call_id})
        renderer("tool_end", {"name": "subagent", "args": args["Second"],
                              "result": json.dumps(payloads["Second"]), "call_id": "c2"})
        assert renderer.phase == "tool"
        renderer("tool_end", {"name": "subagent", "args": args["First"],
                              "result": json.dumps(payloads["First"]), "call_id": "c1"})
        assert "First" in output.getvalue() and "Second" in output.getvalue()
