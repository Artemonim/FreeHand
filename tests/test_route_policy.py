"""Route policy inheritance, provider classification and fail-closed environment tests."""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from fakes import make_session
from freehand.runtime import providers, route_policy, shellenv, subagent, subagent_config, tools_registry
from freehand.runtime.agent import Agent, Cancelled

PWSH = shutil.which("pwsh")
DEEP_JSON = "[" * 10000 + "]" * 10000

# * Minimal PowerShell 7 relay double for offline child-process tests; it records policy env and arguments.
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
    [string]$IdleTimeoutSec,
    [switch]$RequireStatus,
    [switch]$Json,
    [switch]$KeepRun,
    [string]$OutputFile,
    [Parameter(ValueFromRemainingArguments = $true)][string[]]$UnexpectedArguments
)
$ErrorActionPreference = 'Stop'
$utf8 = [Text.UTF8Encoding]::new($false)
$traceDir = $env:FREEHAND_TEST_STUB_TRACE
if (-not $traceDir) { throw 'FREEHAND_TEST_STUB_TRACE is required' }
[IO.Directory]::CreateDirectory($traceDir) | Out-Null
$prompt = [IO.File]::ReadAllText($PromptFile, $utf8)
$trace = [ordered]@{
    provider = $Provider
    model = $Model
    reasoning = $Reasoning
    new = [bool]$New
    resume = $Resume
    prompt = $prompt
    provider_args = [string[]]@($ProviderArgs)
    unexpected_args = if ($null -ne $UnexpectedArguments) { [string[]]$UnexpectedArguments } else { @() }
    allowed_models = $env:FREEHAND_SUBAGENT_ALLOWED_MODELS
    allowed_tools = $env:FREEHAND_SUBAGENT_ALLOWED_TOOLS
    deny_providers = $env:FREEHAND_SUBAGENT_DENY_PROVIDERS
    depth = $env:FREEHAND_SUBAGENT_DEPTH
    max_depth = $env:FREEHAND_SUBAGENT_MAX_DEPTH
    read_only = $env:FREEHAND_SUBAGENT_READ_ONLY
    disable_subagent = $env:FREEHAND_DISABLE_SUBAGENT
    disable_tools = $env:FREEHAND_DISABLE_TOOLS
    vanilla = $env:FREEHAND_VANILLA
}
$invocationId = [guid]::NewGuid().ToString('N')
[IO.File]::WriteAllText((Join-Path $traceDir ('trace-{0}.json' -f $invocationId)),
    (ConvertTo-Json -InputObject $trace -Depth 12 -Compress), $utf8)
if ($env:FREEHAND_TEST_STUB_SCENARIO -eq 'legacy') {
    foreach ($flag in @('--no-subagent', '--no-tools')) {
        if ($ProviderArgs -contains $flag) {
            [Console]::Error.WriteLine(('Invoke-Agent: Unsupported or relay-managed Freehand argument: {0}' -f $flag))
            exit 2
        }
    }
}
$sessionId = if ($Resume) { $Resume } elseif ($env:FREEHAND_TEST_STUB_SESSION_ID) {
    $env:FREEHAND_TEST_STUB_SESSION_ID
} else { 'relay-' + $invocationId }
$answer = if ($env:FREEHAND_TEST_STUB_ANSWER) { $env:FREEHAND_TEST_STUB_ANSWER } else { 'offline answer' }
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
if ($env:FREEHAND_TEST_STUB_REPORT_JSON) {
    $overrides = ConvertFrom-Json -InputObject $env:FREEHAND_TEST_STUB_REPORT_JSON -AsHashtable
    foreach ($key in $overrides.Keys) { $report[$key] = $overrides[$key] }
}
$exitCode = if ($env:FREEHAND_TEST_STUB_REPORT_EXIT) { [int]$env:FREEHAND_TEST_STUB_REPORT_EXIT } else { 0 }
[IO.File]::WriteAllText($OutputFile, (ConvertTo-Json -InputObject $report -Depth 20 -Compress), $utf8)
[IO.File]::WriteAllText($OutputFile + '.exit_code', [string]$exitCode, $utf8)
exit $exitCode
'''

_STUB_KEYS = ("SCENARIO", "SESSION_ID", "REPORT_JSON", "REPORT_EXIT", "ANSWER")


def write_relay_stub(folder: Path) -> Path:
    """Create the offline relay script under a directory with wildcard and quote characters."""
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


def clear_policy_env(monkeypatch) -> None:
    """Remove inherited guard and shell policy variables for an isolated test process."""
    for key in (*shellenv.GUARD_ENV, "FREEHAND_SUBAGENT_ENVELOPE"):
        monkeypatch.delenv(key, raising=False)


def set_stub(monkeypatch, **values) -> None:
    """Set only this test's relay stub controls."""
    for key in _STUB_KEYS:
        monkeypatch.delenv("FREEHAND_TEST_STUB_" + key, raising=False)
    for key, value in values.items():
        monkeypatch.setenv("FREEHAND_TEST_STUB_" + key, str(value))


@pytest.fixture
def relay(tmp_path, monkeypatch):
    if PWSH is None:
        pytest.skip("PowerShell 7 (pwsh) is not installed")
    clear_policy_env(monkeypatch)
    set_stub(monkeypatch)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    traces_dir = tmp_path / "relay-traces"
    traces_dir.mkdir()
    script = write_relay_stub(tmp_path / "relay[1] scripts")
    monkeypatch.setenv("POWERSHELL_TELEMETRY_OPTOUT", "1")
    monkeypatch.setenv("FREEHAND_TEST_STUB_TRACE", str(traces_dir))
    monkeypatch.setenv("FREEHAND_TEST_PYTHON", sys.executable)
    monkeypatch.delenv(subagent.ENV_RELAY, raising=False)
    return SimpleNamespace(script=script, traces=traces_dir)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    clear_policy_env(monkeypatch)
    set_stub(monkeypatch)


def make_agent(tmp_path: Path, config: dict | None = None, *, name: str = "session",
               url: str = "http://127.0.0.1:1", start: bool = True, **extra) -> Agent:
    h = make_session(tmp_path / name, url, subagent=config, **extra)
    agent = Agent(h)
    agent.log_to_stderr = False
    if start:
        agent.start()
    return agent


def invoke(agent: Agent, args, call_id: str = "test-call") -> dict:
    return json.loads(subagent.run(agent, args, call_id, Cancelled))


def traces(relay) -> list[dict]:
    return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(relay.traces.glob("trace-*.json"))]


def write_child_session_tree(home: Path, sid: str, cwd: Path, model: str = "deepseek-chat", *,
                             config: dict | None = None) -> Path:
    """Create a verified Freehand child session tree under FREEHAND_HOME/sessions/<sid>."""
    directory = home / "sessions" / sid
    directory.mkdir(parents=True, exist_ok=True)
    cfg = config if config is not None else {
        "provider": "openai-responses",
        "api_base": "https://api.deepseek.com/v1",
        "model": model,
        "workdir": str(cwd),
        "auth": "api_key",
    }
    (directory / "session.json").write_text(json.dumps({"id": sid, "cwd": str(cwd)}), encoding="utf-8")
    (directory / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    (directory / ".state").mkdir(exist_ok=True)
    (directory / ".state" / "meta.json").write_text(
        json.dumps({"session_id": sid, "model": model}), encoding="utf-8")
    (directory / "transcript.json").write_text(json.dumps({
        "items": [{"type": "message", "role": "user",
                   "content": [{"type": "input_text", "text": "child task"}]}],
    }), encoding="utf-8")
    return directory


@pytest.mark.parametrize("raw", [
    "", "   ", "null", "{}", "not json", '[""]', '[" "]', "[1]", '["a\\u0000b"]', '["a\\nb"]',
    '["a\\rb"]',
])
def test_corrupt_policy_env_values_fail_closed(raw):
    """Malformed guard variables must resolve to zero allowlists and deny-all, never neutral."""
    env = {
        route_policy.ENV_SUBAGENT_ALLOWED_MODELS: raw,
        route_policy.ENV_SUBAGENT_ALLOWED_TOOLS: raw,
        route_policy.ENV_SUBAGENT_DENY_PROVIDERS: raw,
    }
    for key in env:
        assert route_policy.env_list_policy(env, key) is route_policy.CORRUPT
    assert route_policy.resolve_env_policies(env) == {
        "allowed_models": [], "allowed_tools": [], "deny_providers": ["*"],
    }
    assert route_policy.env_allowed_tools({route_policy.ENV_SUBAGENT_ALLOWED_TOOLS: raw}) == []


def test_absent_and_valid_policy_env_values_parse_without_widening(monkeypatch):
    """Absent keys stay neutral, explicit [] stays zero, and duplicates are collapsed."""
    assert route_policy.env_list_policy({}, route_policy.ENV_SUBAGENT_ALLOWED_TOOLS) is None
    assert route_policy.env_allowed_tools({}) is None
    env = {
        route_policy.ENV_SUBAGENT_ALLOWED_MODELS: '["A", "B", "A"]',
        route_policy.ENV_SUBAGENT_ALLOWED_TOOLS: '["shell", "read_file"]',
        route_policy.ENV_SUBAGENT_DENY_PROVIDERS: "[]",
    }
    assert route_policy.resolve_env_policies(env) == {
        "allowed_models": ["A", "B"], "allowed_tools": ["shell", "read_file"], "deny_providers": [],
    }
    assert route_policy.env_allowed_tools(env) == ["shell", "read_file"]
    assert route_policy.tool_allowed(["shell"], "powershell", ("bash", "powershell", "cmd")) is True
    assert route_policy.tool_allowed(["bash"], "powershell", ("bash", "powershell", "cmd")) is False
    assert route_policy.tool_allowed([], "read_file") is False


def test_deeply_nested_policy_env_json_fails_closed(monkeypatch):
    """Recursion-limit JSON in a policy variable must fail closed rather than escape as RecursionError."""
    nested = DEEP_JSON
    env = {
        route_policy.ENV_SUBAGENT_ALLOWED_MODELS: nested,
        route_policy.ENV_SUBAGENT_ALLOWED_TOOLS: nested,
        route_policy.ENV_SUBAGENT_DENY_PROVIDERS: nested,
    }
    for key in env:
        assert route_policy.env_list_policy(env, key) is route_policy.CORRUPT
    resolved = route_policy.resolve_env_policies(env)
    assert resolved == {"allowed_models": [], "allowed_tools": [], "deny_providers": ["*"]}
    assert route_policy.env_allowed_tools(env) == []
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, nested)
    cfg = {"provider": "openai-chat", "api_base": "http://127.0.0.1:9/v1", "model": "local", "auth": "none"}
    with pytest.raises(providers.HTTPStatusError) as caught:
        providers.child_policy_guard(cfg)
    assert caught.value.status == 403
    assert json.loads(caught.value.body)["error"]["code"] == "permission_error"


def test_deeply_nested_allowed_tools_env_hides_agent_tools(monkeypatch, tmp_path):
    """A child with recursion-limit allowed_tools env must expose zero tools instead of crashing."""
    nested = DEEP_JSON
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_ALLOWED_TOOLS, nested)
    h = make_session(tmp_path / "nested", "http://127.0.0.1:1", file_tools={"enabled": True})
    agent = Agent(h)
    agent.load_config()
    assert agent.tools == []
    assert agent.file_tool_names == ()


@pytest.mark.parametrize("url,token,provider", [
    ("https://api.openai.com./v1", "openai", "openai-responses"),
    ("https://API.OPENAI.COM./v1", "openai", "openai-responses"),
    ("https://openrouter.ai./api/v1", "openrouter", "openai-chat"),
    ("https://api.kimi.ai./coding/v1", "kimi-coding", "openai-chat"),
])
def test_trailing_dot_hosts_are_classified_or_unverified(url, token, provider):
    """A trailing-dot FQDN must not silently evade a deny_providers service tag."""
    cfg = {
        "provider": provider, "api_base": url, "model": "some-model",
        "auth": "api_key", "api_key_env": "TEST_ROUTE_KEY",
    }
    desc = route_policy.classify_config(cfg)
    assert (not desc["known"]) or token in desc["tags"]
    assert route_policy.denied_by(desc, [token]) or not desc["known"]
    assert route_policy.check_child_provider_policy(cfg, deny_set=[token]) is not None
    assert route_policy.check_child_provider_policy(cfg, deny_set=None) is None
    assert route_policy.check_child_provider_policy(cfg, deny_set=[]) is None
    route = {
        "provider": "Freehand", "model": "some-model",
        "provider_args": ["--provider", provider, "--api-base", url, "--model", "some-model",
                          "--auth", "api_key", "--api-key-env", "TEST_ROUTE_KEY"],
    }
    base = {"provider": provider, "api_base": url, "model": "base-model", "auth": "api_key"}
    routed = route_policy.classify_route(route, default_config=base)
    assert (not routed["known"]) or token in routed["tags"]
    assert route_policy.denied_by(routed, [token]) or not routed["known"]


def test_trailing_dot_openai_route_refused_before_launch(tmp_path, relay, monkeypatch):
    """A route targeting api.openai.com. must be omitted and refused before AgentRelay starts."""
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, '["openai"]')
    models = {
        "route": {
            "provider": "Freehand", "model": "some-model",
            "provider_args": ["--provider", "openai-responses", "--api-base", "https://api.openai.com./v1",
                              "--model", "some-model", "--auth", "api_key", "--api-key-env", "TEST_ROUTE_KEY"],
        },
    }
    agent = make_agent(tmp_path, relay_config(relay.script, models, default_model="route"))
    assert subagent.available(agent) is False
    assert "route" not in subagent.tool_spec(agent)["parameters"]["properties"]["model"].get("enum", [])
    result = invoke(agent, {"description": "Inspect", "prompt": "check", "model": "route"})
    assert result["status"] == "error"
    assert traces(relay) == []


def test_child_policy_env_intersections_union_and_corrupt_parent():
    """Child env intersects allowlists, expands shell, unions deny and keeps corrupt fail-closed values."""
    env = {
        route_policy.ENV_SUBAGENT_ALLOWED_MODELS: '["A", "B"]',
        route_policy.ENV_SUBAGENT_ALLOWED_TOOLS: '["shell", "read_file"]',
        route_policy.ENV_SUBAGENT_DENY_PROVIDERS: '["openai"]',
    }
    route = {
        "allowed_models": ["B", "C"], "allowed_tools": ["read_file", "powershell"],
        "deny_providers": ["chatgpt"],
    }
    child = route_policy.child_policy_env(env, route)
    assert json.loads(child[route_policy.ENV_SUBAGENT_ALLOWED_MODELS]) == ["B"]
    assert set(json.loads(child[route_policy.ENV_SUBAGENT_ALLOWED_TOOLS])) == {"read_file", "powershell"}
    assert set(json.loads(child[route_policy.ENV_SUBAGENT_DENY_PROVIDERS])) == {"openai", "chatgpt"}

    corrupt = route_policy.child_policy_env({
        route_policy.ENV_SUBAGENT_ALLOWED_MODELS: "bad",
        route_policy.ENV_SUBAGENT_ALLOWED_TOOLS: "",
        route_policy.ENV_SUBAGENT_DENY_PROVIDERS: "not json",
    }, {})
    assert json.loads(corrupt[route_policy.ENV_SUBAGENT_ALLOWED_MODELS]) == []
    assert json.loads(corrupt[route_policy.ENV_SUBAGENT_ALLOWED_TOOLS]) == []
    assert json.loads(corrupt[route_policy.ENV_SUBAGENT_DENY_PROVIDERS]) == ["*"]


def test_child_policy_env_null_and_empty_distinction():
    """Neutral absent policy removes the env key; explicit [] is serialized and never lost."""
    neutral = route_policy.child_policy_env({}, {})
    for key in (route_policy.ENV_SUBAGENT_ALLOWED_MODELS, route_policy.ENV_SUBAGENT_ALLOWED_TOOLS,
                route_policy.ENV_SUBAGENT_DENY_PROVIDERS):
        assert key not in neutral

    inherited = route_policy.child_policy_env(
        {route_policy.ENV_SUBAGENT_ALLOWED_MODELS: '["A"]'}, {})
    assert json.loads(inherited[route_policy.ENV_SUBAGENT_ALLOWED_MODELS]) == ["A"]

    zero = route_policy.child_policy_env({}, {"allowed_models": [], "allowed_tools": [],
                                              "deny_providers": []})
    assert json.loads(zero[route_policy.ENV_SUBAGENT_ALLOWED_MODELS]) == []
    assert json.loads(zero[route_policy.ENV_SUBAGENT_ALLOWED_TOOLS]) == []
    assert json.loads(zero[route_policy.ENV_SUBAGENT_DENY_PROVIDERS]) == []

    narrowed = route_policy.child_policy_env(
        {route_policy.ENV_SUBAGENT_ALLOWED_MODELS: "[]",
         route_policy.ENV_SUBAGENT_DENY_PROVIDERS: '["openai"]'},
        {"allowed_models": ["A"], "deny_providers": []})
    assert json.loads(narrowed[route_policy.ENV_SUBAGENT_ALLOWED_MODELS]) == []
    assert json.loads(narrowed[route_policy.ENV_SUBAGENT_DENY_PROVIDERS]) == ["openai"]


def test_filter_env_preserves_all_guard_vars_including_empty_policy_values():
    """shell_environment_policy cannot strip route guard vars, even empty strings and explicit excludes."""
    source = {
        shellenv.ENV_DISABLE_SUBAGENT: "1",
        shellenv.ENV_SUBAGENT_DEPTH: "2",
        shellenv.ENV_SUBAGENT_MAX_DEPTH: "",
        shellenv.ENV_SUBAGENT_READ_ONLY: "1",
        shellenv.ENV_DISABLE_TOOLS: "1",
        shellenv.ENV_VANILLA: "1",
        shellenv.ENV_SUBAGENT_ALLOWED_MODELS: "",
        shellenv.ENV_SUBAGENT_DENY_PROVIDERS: "",
        shellenv.ENV_SUBAGENT_ALLOWED_TOOLS: "",
        "UNRELATED_SECRET": "drop-me",
    }
    policy = {
        "inherit": "none", "exclude": ["FREEHAND_*", "*SECRET*"],
        "set": {"FREEHAND_SUBAGENT_ALLOWED_TOOLS": '["read_file"]'},
    }
    out = shellenv.filter_env(source, policy)
    assert "UNRELATED_SECRET" not in out
    for key in shellenv.GUARD_ENV:
        assert key in out
        assert out[key] == source[key]
    assert set(shellenv.GUARD_ENV) == {
        shellenv.ENV_DISABLE_SUBAGENT, shellenv.ENV_SUBAGENT_DEPTH, shellenv.ENV_SUBAGENT_MAX_DEPTH,
        shellenv.ENV_SUBAGENT_READ_ONLY, shellenv.ENV_DISABLE_TOOLS, shellenv.ENV_VANILLA,
        shellenv.ENV_SUBAGENT_ALLOWED_MODELS, shellenv.ENV_SUBAGENT_DENY_PROVIDERS,
        shellenv.ENV_SUBAGENT_ALLOWED_TOOLS,
    }


def test_filter_env_keeps_legacy_empty_guard_drop_behavior():
    """Only the new policy vars and max depth accept empty guard values from the source environment."""
    source = {shellenv.ENV_SUBAGENT_READ_ONLY: "", "KEEP": "yes",
              shellenv.ENV_SUBAGENT_ALLOWED_TOOLS: ""}
    out = shellenv.filter_env(source, {"inherit": "none"})
    assert shellenv.ENV_SUBAGENT_READ_ONLY not in out
    assert out[shellenv.ENV_SUBAGENT_ALLOWED_TOOLS] == ""


def test_config_validation_policy_fields_accept_null_empty_and_lists():
    """Route policy fields accept null and string lists, including explicit empty lists."""
    for value in (None, [], ["A", "B"]):
        subagent_config.validate_config({"models": {
            "route": {"provider": "Pi", "model": "pi/model", "allowed_models": value,
                      "deny_providers": value, "allowed_tools": value},
        }})


@pytest.mark.parametrize("field", ["allowed_models", "deny_providers", "allowed_tools"])
@pytest.mark.parametrize("bad", ["x", {}, [1], [True], [""], [" "], ["a\x00b"], ["a\nb"], ["a\rb"]])
def test_config_validation_rejects_bad_policy_field_shapes(field, bad):
    """Invalid route policy values raise field-specific ValueError naming the alias and field."""
    route = {"provider": "Pi", "model": "pi/model", field: bad}
    with pytest.raises(ValueError) as caught:
        subagent_config.validate_config({"models": {"route": route}})
    assert f"subagent.models.route.{field}" in str(caught.value)


def test_compact_descriptor_and_classifiers_never_expose_secrets(monkeypatch):
    """Descriptors and denial errors contain no URL userinfo, query string or API-key arguments."""
    password = "SUPERSECRET_PASSWORD_123"
    query = "SUPERSECRET_QUERY_456"
    url = f"https://user:{password}@api.openai.com/v1?api_key={query}"
    cfg = {"provider": "openai-responses", "api_base": url, "model": "some-model",
           "auth": "api_key", "api_key_env": "TEST_ROUTE_KEY"}
    desc = route_policy.classify_config(cfg)
    compact = route_policy.compact_descriptor(desc, mode="read_only")
    serialized = json.dumps({"desc": desc, "compact": compact}, sort_keys=True)
    for secret in (password, query, "user:"):
        assert secret not in serialized
    assert "?" not in serialized
    assert set(compact) <= {"known", "provider", "protocol", "host", "connection", "auth", "model", "tags", "mode"}
    route = {
        "provider": "Freehand", "model": "some-model",
        "provider_args": ["--provider", "openai-responses", "--api-base", url, "--model", "some-model",
                          "--auth", "api_key", "--api-key-env", "TEST_ROUTE_KEY"],
    }
    routed = route_policy.classify_route(route, default_config={"provider": "openai-responses",
                                                                "api_base": url, "model": "base",
                                                                "auth": "api_key"})
    routed_compact = route_policy.compact_descriptor(routed, mode="read_only")
    serialized = json.dumps({"desc": routed, "compact": routed_compact}, sort_keys=True)
    for secret in (password, query, "user:"):
        assert secret not in serialized
    assert "?" not in serialized
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, '["openai"]')
    with pytest.raises(providers.HTTPStatusError) as caught:
        providers.child_policy_guard(cfg)
    assert caught.value.status == 403
    for secret in (password, query, "user:"):
        assert secret not in caught.value.body
    assert "?" not in caught.value.body


def test_default_policy_off_keeps_tool_composition_identical():
    """Omitting allowed_tools and passing None produce byte-identical session tool schemas."""
    baseline = tools_registry.compose_session_tools(
        "root", "bash", background_capable=True, subagent_specs=None, file_tools=("read_file",),
        checkpoint_tool=True, todo_tool=True, timer_tool=True, session_history=True,
    )
    explicit = tools_registry.compose_session_tools(
        "root", "bash", background_capable=True, subagent_specs=None, file_tools=("read_file",),
        checkpoint_tool=True, todo_tool=True, timer_tool=True, session_history=True,
        allowed_tools=None,
    )
    assert explicit == baseline
    assert [spec["name"] for spec in baseline] == [
        "bash", "view_image", "bash_jobs", "read_file", "checkpoint", "todo", "session_history", "timer",
    ]
