"""`--vanilla`, fork-tool defaults and the process-only controls that surround them."""
from __future__ import annotations

import getpass
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request

import pytest

from fakes import FakeResponses, default_tool_names, say
from freehand import cli, session
from freehand.runtime import shellenv, subagent
from freehand.runtime.agent import Agent, tool_specs


@pytest.fixture(autouse=True)
def clean_guard_env(monkeypatch):
    """Keep delegated-session guards out of CLI behavior and defaults deterministic inside subagents."""
    for key in shellenv.GUARD_ENV:
        monkeypatch.delenv(key, raising=False)


def wire_tools(body: dict) -> list[dict]:
    return [spec.get("function", spec) for spec in body["tools"]]


def save_session_settings(url: str) -> None:
    session.save_setting("api_base", url)
    session.save_setting("model", "fake")
    session.save_setting("auth", "none")
    session.save_setting("command_shell", "bash")


def test_vanilla_headless_disables_fork_tools_and_preserves_saved_settings(
        tmp_path, isolated_home, monkeypatch):
    """A vanilla headless run must hide every fork tool without overwriting the person's saved settings."""
    srv = FakeResponses([[say("done")]])
    try:
        save_session_settings(srv.url)
        session.save_setting("file_tools", {"enabled": True})
        session.save_setting("bash_jobs", {"enabled": True, "auto_background": True})
        session.save_setting("checkpoint_tool", {"enabled": True})
        monkeypatch.chdir(tmp_path)
        settings_before = session.settings_path().read_bytes()
        assert shellenv.ENV_VANILLA not in os.environ
        assert cli.main(["--vanilla", "-p", "hello"]) == 0
        assert shellenv.ENV_VANILLA not in os.environ
    finally:
        srv.close()
    assert session.settings_path().read_bytes() == settings_before
    body = srv.requests[0]
    tools = wire_tools(body)
    assert [tool["name"] for tool in tools] == ["bash", "view_image"]
    assert tools[0]["parameters"] == tool_specs(getpass.getuser(), "bash")[0]["parameters"]
    assert "background" not in tools[0]["parameters"]["properties"]
    sessions = [entry for entry in (isolated_home / "sessions").iterdir() if entry.is_dir()]
    assert len(sessions) == 1
    config = json.loads((sessions[0] / "config.json").read_text(encoding="utf-8"))
    assert not {"file_tools", "bash_jobs", "checkpoint_tool", "subagent"} & set(config)
    assert config.get("subagent_source") == "settings"


def test_vanilla_resume_keeps_config_file_and_no_tools_has_priority(tmp_path, isolated_home, monkeypatch):
    """Vanilla resumes must not rewrite explicit session settings, and --no-tools still wins over vanilla."""
    srv = FakeResponses([[say("vanilla")], [say("normal")], [say("none")]])
    try:
        save_session_settings(srv.url)
        monkeypatch.chdir(tmp_path)
        explicit = {"file_tools": {"enabled": True}, "bash_jobs": {"enabled": True, "auto_background": True},
                    "checkpoint_tool": {"enabled": True}}
        d = session.create(tmp_path, interactive=False, overrides=explicit)
        config_path = d / "config.json"
        before = config_path.read_bytes()
        assert cli.main(["--vanilla", "--resume", d.name, "-p", "hello"]) == 0
        assert config_path.read_bytes() == before
        vanilla_tools = wire_tools(srv.requests[0])
        assert [tool["name"] for tool in vanilla_tools] == ["bash", "view_image"]
        assert vanilla_tools[0]["parameters"] == tool_specs(getpass.getuser(), "bash")[0]["parameters"]
        assert cli.main(["--resume", d.name, "-p", "again"]) == 0
        assert config_path.read_bytes() == before
        assert [tool["name"] for tool in wire_tools(srv.requests[1])] == default_tool_names("bash")
        assert cli.main(["--no-tools", "--vanilla", "-p", "none"]) == 0
        assert srv.requests[2]["tools"] == []
    finally:
        srv.close()


def test_vanilla_keeps_subagent_routes_and_disables_only_auto_background(
        tmp_path, isolated_home, monkeypatch):
    """Vanilla disables automatic handoff but keeps delegation routes, including through a live turn refresh."""
    srv = FakeResponses([[say("first")], [say("second")]])
    try:
        save_session_settings(srv.url)
        route = {"provider": "Freehand", "model": "fh/model"}
        delegation = {"enabled": True, "auto_background": True, "default_model": "r", "models": {"r": route}}
        session.save_setting("subagent", delegation)
        monkeypatch.setenv(shellenv.ENV_VANILLA, "1")
        d = session.create(tmp_path, interactive=False)
        saved = (d / "config.json").read_bytes()
        agent = Agent(d)
        agent.log_to_stderr = False
        agent.start()
        assert agent.cfg["file_tools"] == {"enabled": False}
        assert agent.cfg["bash_jobs"] == {"enabled": False, "auto_background": False}
        assert agent.cfg["checkpoint_tool"] == {"enabled": False}
        assert agent.cfg["subagent"]["enabled"] is True
        assert agent.cfg["subagent"]["models"]["r"] == route
        assert agent.cfg["subagent"]["auto_background"] is False
        assert subagent.available(agent) is True
        names = {tool["name"] for tool in agent.tools}
        assert "subagent" in names
        assert not {"write_file", "edit_file", "bash_jobs", "checkpoint"} & names
        assert (d / "config.json").read_bytes() == saved

        monkeypatch.delenv(shellenv.ENV_VANILLA)
        assert agent.submit("one") == ("replied", "first")
        assert agent.cfg["file_tools"] == {"enabled": True, "read_tools": True}
        assert agent.cfg["bash_jobs"] == {"enabled": True, "auto_background": True}
        assert agent.cfg["checkpoint_tool"] == {"enabled": True}
        assert agent.cfg["subagent"]["enabled"] is True
        assert agent.cfg["subagent"]["models"]["r"] == route
        assert agent.cfg["subagent"]["auto_background"] is True
        assert subagent.available(agent) is True
        assert set(default_tool_names("bash")) <= {tool["name"] for tool in agent.tools}

        monkeypatch.setenv(shellenv.ENV_VANILLA, "1")
        updated = {"enabled": True, "auto_background": True, "default_model": "r2",
                   "models": {"r": route, "r2": {"provider": "Freehand", "model": "fh/model-2"}}}
        session.save_setting("subagent", updated)
        home_saved = session.settings_path().read_bytes()
        assert agent.submit("two") == ("replied", "second")
        assert agent.cfg["subagent"]["enabled"] is True
        assert agent.cfg["subagent"]["default_model"] == "r2"
        assert agent.cfg["subagent"]["models"]["r2"] == {"provider": "Freehand", "model": "fh/model-2"}
        assert agent.cfg["subagent"]["auto_background"] is False
        assert agent.cfg["file_tools"] == {"enabled": False}
        assert agent.cfg["bash_jobs"] == {"enabled": False, "auto_background": False}
        assert agent.cfg["checkpoint_tool"] == {"enabled": False}
        names = {tool["name"] for tool in agent.tools}
        assert "subagent" in names
        assert not {"write_file", "edit_file", "bash_jobs", "checkpoint"} & names
        assert session.settings_path().read_bytes() == home_saved
    finally:
        srv.close()


@pytest.mark.parametrize("args", [["web", "--vanilla", "--json"], ["--vanilla", "web", "--json"]],
                         ids=["after-web", "before-web"])
def test_web_vanilla_serves_sessions_with_base_tools(tmp_path, isolated_home, args):
    """`freehand web --vanilla` must serve sessions whose provider tools are exactly the upstream base pair."""
    srv = FakeResponses([[say("hello")]])
    proc = None
    try:
        save_session_settings(srv.url)
        session.save_setting("session_titles", "off")
        session.save_setting("next_question", False)
        session.save_setting("file_tools", {"enabled": True})
        session.save_setting("bash_jobs", {"enabled": True, "auto_background": True})
        session.save_setting("checkpoint_tool", {"enabled": True})
        session.set_trust(tmp_path, True)
        env = {**os.environ, "FREEHAND_HOME": str(isolated_home)}
        proc = subprocess.Popen([sys.executable, "-m", "freehand", *args], cwd=str(tmp_path), env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        lines: list[str] = []
        reader = threading.Thread(target=lambda: lines.append(proc.stdout.readline()), daemon=True)
        reader.start()
        reader.join(20)
        assert lines and lines[0], (proc.stderr.read() if proc.poll() is not None else "no address")
        started = json.loads(lines[0])
        parsed = urllib.parse.urlsplit(started["url"])
        token = urllib.parse.parse_qs(parsed.query)["token"][0]
        base = f"http://{parsed.netloc}"

        def request(path: str, body: dict | None = None) -> dict:
            req = urllib.request.Request(
                base + path, data=None if body is None else json.dumps(body).encode(),
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                method="GET" if body is None else "POST")
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read() or b"{}")

        sid = request("/api/sessions", {})["id"]
        assert request(f"/api/sessions/{sid}/message", {"text": "hello"}) == {"result": "started"}
        at = f"/api/sessions/{sid}"
        end = time.time() + 20
        data = request(at)
        while time.time() < end and not (
                not data["state"]["busy"] and any(item.get("type") == "assistant" for item in data["history"])):
            time.sleep(0.05)
            data = request(at)
        assert not data["state"]["busy"], "the web session did not become idle"
        config = json.loads((isolated_home / "sessions" / sid / "config.json").read_text(encoding="utf-8"))
        assert not {"file_tools", "bash_jobs", "checkpoint_tool", "subagent"} & set(config)
        assert config.get("subagent_source") == "settings"
    finally:
        srv.close()
        if proc is not None and proc.poll() is None:
            if os.name == "nt":
                proc.terminate()
            else:
                proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
    assert srv.requests, "the web session never called the scripted model server"
    tools = wire_tools(srv.requests[0])
    assert [tool["name"] for tool in tools] == ["bash", "view_image"]
    assert tools[0]["parameters"] == tool_specs(getpass.getuser(), "bash")[0]["parameters"]
    assert "background" not in tools[0]["parameters"]["properties"]


def test_vanilla_env_reaches_relay_and_restrictive_shell_policy(tmp_path, monkeypatch):
    """A restrictive shell policy keeps FREEHAND_VANILLA in the child env, and the relay trace sees the flag."""
    env = {"PATH": "/usr/bin", shellenv.ENV_VANILLA: "1", "OTHER_SECRET": "drop"}
    filtered = shellenv.filter_env(env, {"inherit": "core", "include_only": ["PATH"]})
    assert filtered.get("PATH") == "/usr/bin"
    assert filtered.get(shellenv.ENV_VANILLA) == "1"
    assert "OTHER_SECRET" not in filtered
    from test_subagent import PWSH, invoke, make_agent, relay_config, write_relay_stub
    if PWSH is None:
        pytest.skip("PowerShell 7 (pwsh) is not installed")
    for key in shellenv.GUARD_ENV:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    trace_dir = tmp_path / "relay-traces"
    trace_dir.mkdir()
    script = write_relay_stub(tmp_path / "relay[1] scripts")
    monkeypatch.setenv("POWERSHELL_TELEMETRY_OPTOUT", "1")
    monkeypatch.setenv("FREEHAND_TEST_STUB_TRACE", str(trace_dir))
    monkeypatch.setenv("FREEHAND_TEST_PYTHON", sys.executable)
    monkeypatch.delenv("FREEHAND_TEST_STUB_SCENARIO", raising=False)
    monkeypatch.delenv("FREEHAND_TEST_STUB_ANSWER", raising=False)
    monkeypatch.delenv("FREEHAND_TEST_READY_PORT", raising=False)
    monkeypatch.delenv(subagent.ENV_RELAY, raising=False)
    models = {"route": {"provider": "Freehand", "model": "fh/model"}}
    agent = make_agent(tmp_path, relay_config(script, models, default_model="route", auto_background=False))
    try:
        plain = invoke(agent, {"description": "Plain", "prompt": "without vanilla", "model": "route"}, "plain")
        assert plain["status"] == "ok"
        monkeypatch.setenv(shellenv.ENV_VANILLA, "1")
        vanilla = invoke(agent, {"description": "Vanilla", "prompt": "with vanilla", "model": "route"}, "vanilla")
        assert vanilla["status"] == "ok"
    finally:
        agent.cancel()
    entries = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(trace_dir.glob("trace-*.json"))]
    plain_trace = next(trace for trace in entries if trace["prompt"].endswith("without vanilla\n"))
    vanilla_trace = next(trace for trace in entries if trace["prompt"].endswith("with vanilla\n"))
    assert plain_trace["vanilla"] is None
    assert vanilla_trace["vanilla"] == "1"
