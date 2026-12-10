"""Offline integration coverage for native subagent delegation and its user-facing result pipeline."""
from __future__ import annotations

import copy
import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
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

if ($scenario -in @('legacy', 'legacy-create')) {
    foreach ($flag in @('--no-subagent', '--no-tools')) {
        if ($ProviderArgs -contains $flag) {
            [Console]::Error.WriteLine(
                ('Invoke-Agent: Unsupported or relay-managed Freehand argument: {0}' -f $flag))
            exit 2
        }
    }
}

if ($scenario -in @('create', 'legacy-create')) {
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
} elseif ($scenario -in @('long-write', 'mutate-hang')) {
    $name = if ($scenario -eq 'long-write') { 'delegated.txt' } else { 'cancelled.txt' }
    [IO.File]::WriteAllText((Join-Path $Cwd $name), 'written', $utf8)
}

if ($scenario -in @('hang', 'mutate-hang', 'hold')) {
    $grandchildId = 0
    if ($scenario -ne 'hold') {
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
    if ($scenario -eq 'hold') {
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
    monkeypatch.setenv("FREEHAND_TEST_STUB_TRACE", str(traces))
    monkeypatch.setenv("FREEHAND_TEST_PYTHON", sys.executable)
    monkeypatch.delenv("FREEHAND_TEST_STUB_SCENARIO", raising=False)
    monkeypatch.delenv("FREEHAND_TEST_READY_PORT", raising=False)
    monkeypatch.delenv(shellenv.ENV_DISABLE_TOOLS, raising=False)
    monkeypatch.delenv(shellenv.ENV_DISABLE_SUBAGENT, raising=False)
    monkeypatch.delenv(shellenv.ENV_SUBAGENT_DEPTH, raising=False)
    monkeypatch.delenv(subagent.ENV_RELAY, raising=False)
    return SimpleNamespace(script=script, traces=traces)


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
        "freehand": {"provider": "Freehand", "model": "fh/model", "reasoning": "xhigh",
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
        assert metadata["integrity"]["metadata"] > 0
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
    """UI cancellation must reap the process tree and journal cancellation, or a violation if the child changed cwd."""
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
    assert result["status"] == ("violation" if mutates else "cancelled")
    if mutates:
        created = str((Path(agent.cfg["workdir"]) / "cancelled.txt").resolve())
        assert result["underlying_status"] == "cancelled" and created in result["integrity"]["created"]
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
