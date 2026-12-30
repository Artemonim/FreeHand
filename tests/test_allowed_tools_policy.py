"""allowed_tools profile, dispatch fail-closed and background delivery tests."""
from __future__ import annotations

import json
import os
import shlex
import socket
import sys
from pathlib import Path

import pytest

from fakes import FakeResponses, call, default_tool_names, make_session, say, transcript
from waiting import wait_until
from freehand.runtime import (bash_jobs, checkpointtool, checkpoint_store, cliff, filetools, providers,
                              route_policy, shellenv, subagent, timers, tool_dispatch, tools_registry)
from freehand.runtime.agent import Agent
from test_bash_jobs import wait_terminal
import test_route_policy as h
import test_subagent as delegation

relay = h.relay

FULL_TOOLS = {
    "file_tools": {"enabled": True},
    "bash_jobs": {"enabled": True, "auto_background": True},
    "checkpoint_tool": {"enabled": True},
    "todo_tool": {"enabled": True},
    "timer_tool": {"enabled": True},
    "session_history": {"enabled": True},
}
OPENROUTER_ARGS = ["--provider", "openai-chat", "--api-base", "https://openrouter.ai/api/v1",
                   "--model", "anthropic/claude", "--auth", "api_key"]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    h.clear_policy_env(monkeypatch)
    h.set_stub(monkeypatch)


def full_agent(tmp_path, relay, *, name="session", models=None, default_model="route",
               command_shell="bash", url="http://127.0.0.1:1", **config):
    if models is None:
        models = {"route": {"provider": "Freehand", "model": "anthropic/claude",
                            "provider_args": OPENROUTER_ARGS}}
    cfg = h.relay_config(relay.script, models, default_model=default_model)
    options = {**FULL_TOOLS, **config}
    return h.make_agent(tmp_path, cfg, name=name, url=url, command_shell=command_shell, **options)


def tool_names(agent) -> list[str]:
    return [spec["name"] for spec in agent.tools]


def request_tool_outputs(items, call_id):
    return [item["output"] for item in items if item.get("type") == "function_call_output"
            and item.get("call_id") == call_id]


def pending_index(agent):
    path = agent.h / ".state" / "bash-pending.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def journal(agent, kind=None):
    path = agent.h / "log" / "journal.jsonl"
    if not path.exists():
        return []
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return [row for row in rows if kind is None or row.get("kind") == kind]


TOOL_NAMES = {"bash", "powershell", "cmd", "view_image", "bash_jobs", "subagent", "subagent_jobs",
              "read_file", "grep", "glob", "write_file", "edit_file", "checkpoint", "todo",
              "session_history", "timer"}


def tools_header_names(prompt: str) -> set[str]:
    line = next(line for line in prompt.splitlines() if line.startswith("Tools:"))
    body = line[len("Tools:"):].strip().rstrip(".")
    return {item.strip() for item in body.split(",") if item.strip()}


def test_policy_off_keeps_legacy_tools_prompt_and_notes(tmp_path, relay):
    """With all policy env vars absent, two independent agents have identical legacy tools and notes."""
    first = full_agent(tmp_path, relay, name="first")
    second = full_agent(tmp_path, relay, name="second")
    assert first.tools == second.tools
    assert (first.prompt.replace(str(first.h / "transcript.json"), "{transcript}")
            == second.prompt.replace(str(second.h / "transcript.json"), "{transcript}"))
    names = tool_names(first)
    assert "subagent" in names and "subagent_jobs" in names
    assert "checkpoint" in names and "timer" in names
    assert subagent.PROMPT_NOTE in first.prompt
    assert timers.PROMPT_NOTE in first.prompt
    assert checkpointtool.PROMPT_NOTE in first.prompt
    assert filetools.PROMPT_NOTE in first.prompt
    assert bash_jobs.prompt_note(first.cfg["bash_jobs"]["auto_background"]) in first.prompt
    assert "enum" not in subagent.tool_spec(first)["parameters"]["properties"]["model"]
    plain = h.make_agent(tmp_path, name="plain", file_tools={"enabled": True})
    assert tool_names(plain) == default_tool_names(plain.command_tool)


def test_empty_and_corrupt_allowed_tools_hide_every_tool_and_note(tmp_path, relay, monkeypatch):
    """allowed_tools [] or corrupt env yields no tools, all gates false and no prompt notes."""
    agent = full_agent(tmp_path, relay)
    unknown_value = "corrupt"
    agent.load_prompt()
    baseline = agent.prompt
    for raw in ("[]", "", unknown_value):
        monkeypatch.setenv(route_policy.ENV_SUBAGENT_ALLOWED_TOOLS, raw)
        agent.load_prompt()
        assert agent.tools == []
        assert agent.file_tool_names == ()
        assert agent.checkpoint_enabled is False
        assert agent.todo_enabled is False
        assert agent.timer_enabled is False
        assert agent.history_enabled is False
        assert subagent.PROMPT_NOTE not in agent.prompt
        assert timers.PROMPT_NOTE not in agent.prompt
        assert checkpointtool.PROMPT_NOTE not in agent.prompt
        assert filetools.PROMPT_NOTE not in agent.prompt
        assert bash_jobs.prompt_note(agent.cfg["bash_jobs"]["auto_background"]) not in agent.prompt
        assert "Use view_image(" not in agent.prompt
        assert not tools_header_names(agent.prompt) & TOOL_NAMES
        assert agent.prompt != baseline


@pytest.mark.parametrize("shell", ["bash", "powershell", "cmd"])
def test_shell_alias_and_specific_names_match_active_session_shell(tmp_path, relay, monkeypatch, shell):
    """The logical shell alias advertises only the active command tool; specific names stay exact."""
    expected = shell if os.name == "nt" else "bash"
    others = [name for name in ("bash", "powershell", "cmd") if name != expected]
    agent = full_agent(tmp_path, relay, name="alias", command_shell=shell)
    assert agent.command_shell == expected
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_ALLOWED_TOOLS, '["shell"]')
    names = tool_names(agent)
    assert expected in names
    assert not set(others) & set(names)
    for name in (expected, *others):
        monkeypatch.setenv(route_policy.ENV_SUBAGENT_ALLOWED_TOOLS, json.dumps([name]))
        assert (name in tool_names(agent)) is (name == expected)


def test_non_active_shell_dispatch_fails_without_side_effect(tmp_path, relay, monkeypatch):
    """A call to the inactive command tool is refused before any shell side effect even when shell is allowed."""
    srv = FakeResponses([[call("inactive", 1, command="echo denied > non-active-shell-marker.txt",
                               description="Create marker")], [say("done")]])
    try:
        agent = full_agent(tmp_path, relay, name="inactive-shell",
                           command_shell="powershell" if os.name == "nt" else "bash", url=srv.url)
        inactive = "bash" if agent.command_tool != "bash" else "powershell"
        monkeypatch.setenv(route_policy.ENV_SUBAGENT_ALLOWED_TOOLS, '["shell"]')
        work = Path(agent.cfg["workdir"]).resolve()
        marker = "non-active-shell-marker.txt"
        srv.script[0] = [call(inactive, 1, command=f"echo denied > {marker}", description="Create marker")]
        call_item = srv.script[0][0]
        assert agent.submit("try shell") == ("replied", "done")
        assert not (work / marker).exists()
        error = next(row for row in journal(agent, "tool_error") if row.get("call_id") == call_item["call_id"])
        assert error["error_kind"] in {"unknown_tool", "disabled"}
    finally:
        srv.close()


@pytest.mark.parametrize("read_only", [True, False])
def test_allowed_tools_subset_intersects_mode_and_read_only(tmp_path, relay, monkeypatch, read_only):
    """A minimal allowlist never widens read_only/read_write mode or adds tools."""
    if read_only:
        monkeypatch.setenv(shellenv.ENV_SUBAGENT_READ_ONLY, "1")
    agent = full_agent(tmp_path, relay, name="subset")
    allow = ["read_file", "grep", "glob", "view_image"]
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_ALLOWED_TOOLS, json.dumps(allow))
    agent.load_prompt()
    assert set(tool_names(agent)) == set(allow)
    assert set(agent.file_tool_names) == {"read_file", "grep", "glob"}
    assert agent.command_tool not in tool_names(agent)
    assert "write_file" not in tool_names(agent) and "edit_file" not in tool_names(agent)
    assert filetools.PROMPT_NOTE not in agent.prompt


@pytest.mark.parametrize("env_name", [shellenv.ENV_DISABLE_TOOLS, shellenv.ENV_VANILLA])
def test_allowed_tools_never_widens_tools_disabled_or_vanilla(tmp_path, relay, monkeypatch, env_name):
    """An allowlist cannot re-enable tools when process tools are disabled or vanilla is active."""
    agent = full_agent(tmp_path, relay, name="disabled")
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_ALLOWED_TOOLS, '["shell", "read_file", "timer"]')
    monkeypatch.setenv(env_name, "1")
    if env_name == shellenv.ENV_VANILLA:
        tools_registry.apply_vanilla(agent.cfg)
    agent.load_prompt()
    if env_name == shellenv.ENV_DISABLE_TOOLS:
        assert agent.tools == []
    else:
        assert tool_names(agent) == [agent.command_tool]
    assert agent.file_tool_names == ()
    assert agent.timer_enabled is False and agent.checkpoint_enabled is False
    assert subagent.PROMPT_NOTE not in agent.prompt


def test_reduced_subagent_note_and_schema_without_jobs(tmp_path, relay, monkeypatch):
    """Allowing subagent without subagent_jobs omits background schema and job instructions."""
    agent = full_agent(tmp_path, relay, name="reduced")
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_ALLOWED_TOOLS, '["subagent", "shell"]')
    agent.load_prompt()
    names = tool_names(agent)
    assert "subagent" in names and "subagent_jobs" not in names
    spec = next(tool for tool in agent.tools if tool["name"] == "subagent")
    assert "background" not in spec["parameters"]["properties"]
    assert subagent.PROMPT_NOTE not in agent.prompt
    assert "subagent_jobs" not in agent.prompt
    assert subagent.prompt_note(allow_jobs=False) in agent.prompt


@pytest.mark.parametrize("allow,exact", [
    (["timer", "shell"], False),
    (["timer"], False),
    (["timer", "bash_jobs", "subagent_jobs", "subagent"], True),
])
def test_timer_note_names_only_allowed_wake_tools(tmp_path, relay, monkeypatch, allow, exact):
    """Timer prompt note drops disallowed wake identifiers and matches the full constant when both exist."""
    agent = full_agent(tmp_path, relay, name="timer")
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_ALLOWED_TOOLS, json.dumps(allow))
    agent.load_prompt()
    assert "timer" in tool_names(agent)
    if exact:
        assert timers.PROMPT_NOTE in agent.prompt
    else:
        assert timers.PROMPT_NOTE not in agent.prompt
        if "bash_jobs" not in allow:
            assert "bash_jobs" not in agent.prompt
        if "subagent_jobs" not in allow:
            assert "subagent_jobs" not in agent.prompt
        assert timers.prompt_note("bash_jobs" in allow, "subagent_jobs" in allow) in agent.prompt


def test_checkpoint_disallowed_suppresses_cliff_but_compact_fallback_works(tmp_path, relay, monkeypatch):
    """Excluding checkpoint suppresses cliff recovery and directives while compaction still recovers."""
    agent = full_agent(tmp_path, relay, name="nocliff")
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_ALLOWED_TOOLS, '["shell"]')
    agent.load_prompt()
    assert agent.checkpoint_enabled is False
    assert "checkpoint" not in tool_names(agent)
    assert checkpointtool.PROMPT_NOTE not in agent.prompt
    assert cliff.DIRECTIVE not in agent.prompt
    before = len(agent.items)
    cliff.notify(agent, 10_000_000, None)
    assert len(agent.items) == before and "context_notice" not in agent.meta

    call_srv = FakeResponses([[call("checkpoint", 1, action="compact", summary="compact now")], [say("done")]])
    try:
        scripted = full_agent(tmp_path, relay, name="cliff-call", url=call_srv.url)
        assert scripted.submit("try checkpoint") == ("replied", "done")
        assert len(call_srv.requests) == 2
        assert checkpoint_store.read(scripted.h).get("blocks", []) == []
        assert journal(scripted, "compaction") == []
        assert "context_notice" not in scripted.meta
        for request in call_srv.requests:
            assert cliff.DIRECTIVE not in json.dumps(request, ensure_ascii=False)
            assert all(spec.get("name") != "checkpoint" for spec in request.get("tools", []))
    finally:
        call_srv.close()

    srv = FakeResponses([[say("summary reply")], [say("after recovery")]])
    try:
        root = make_session(tmp_path / "recovery", srv.url, context_window=8000, compaction={
            "enabled": False, "keep_recent_tokens": 200,
        }, command_shell="bash", **FULL_TOOLS)
        compact_agent = Agent(root)
        compact_agent.log_to_stderr = False
        compact_agent.load_config()
        compact_agent.provider = providers.get(providers.RESPONSES)
        compact_agent.load_prompt()

        def user(text):
            return {"type": "message", "role": "user",
                    "content": [{"type": "input_text", "text": text}]}

        items = [user("old request\n" + "x" * 12000), say("old progress\n" + "y" * 6000),
                 user("recent request\n" + "z" * 1200)]
        compact_agent.items = providers.convert(items, providers.RESPONSES, providers.RESPONSES)
        compact_agent.save_transcript()
        compact_agent.save_meta()
        assert compact_agent.checkpoint_enabled is False
        assert compact_agent.submit("continue after edge") == ("replied", "after recovery")
        assert len(srv.requests) == 2
        assert "summary reply" in json.dumps(compact_agent.items[0])
        assert "context_notice" not in compact_agent.meta
        assert "checkpoint" not in tool_names(compact_agent)
        assert all(spec.get("name") != "checkpoint" for request in srv.requests
                   for spec in request.get("tools", []))
        assert cliff.DIRECTIVE not in json.dumps(srv.requests, ensure_ascii=False)
    finally:
        srv.close()


def test_disallowed_tools_fail_closed_before_side_effects(tmp_path, relay, monkeypatch):
    """Scripted out-of-band calls to every excluded tool return errors with zero observable side effects."""
    calls = [
        call("bash", 1, command="echo denied > denied-shell.txt", description="Try shell"),
        call("write_file", 2, description="Try write", path="denied-write.txt", content="denied"),
        call("edit_file", 3, description="Try edit", path="denied-edit.txt",
             edits=[{"old_text": "before", "new_text": "after"}]),
        call("checkpoint", 4, action="add", title="Denied", content="denied"),
        call("todo", 5, action="replace", todos=[{"id": "t1", "content": "denied", "status": "pending"}]),
        call("timer", 6, action="set", label="Denied", in_s=600),
        call("view_image", 7, path="missing.png"),
        call("bash_jobs", 8, action="status"),
        call("subagent", 9, description="Try delegate", prompt="ping", model="route"),
        call("subagent_jobs", 10, action="status"),
    ]
    srv = FakeResponses([calls, [say("done")]])
    try:
        agent = full_agent(tmp_path, relay, name="dispatch", url=srv.url)
        work = Path(agent.cfg["workdir"]).resolve()
        (work / "denied-edit.txt").write_text("before\n", encoding="utf-8")
        monkeypatch.setenv(route_policy.ENV_SUBAGENT_ALLOWED_TOOLS, '["read_file"]')
        assert agent.submit("try everything") == ("replied", "done")
        assert not (work / "denied-shell.txt").exists()
        assert not (work / "denied-write.txt").exists()
        assert (work / "denied-edit.txt").read_text(encoding="utf-8") == "before\n"
        assert agent.todo_state()["todos"] == []
        assert checkpoint_store.read(agent.h).get("blocks", []) == []
        timers_path = agent.h / ".state" / "timers.json"
        assert not timers_path.exists() or json.loads(timers_path.read_text())["timers"] == {}
        assert agent.bash_jobs.snapshot() == []
        assert agent.subagent_jobs.snapshot() == []
        assert h.traces(relay) == []
        assert not (agent.h / "subagents").exists()
        outputs = {item["call_id"]: item["output"] for item in transcript(agent.h)
                   if item.get("type") == "function_call_output"}
        assert set(outputs) == {item["call_id"] for item in calls}
        for item in calls:
            output = outputs[item["call_id"]]
            if output.lstrip().startswith("{"):
                payload = json.loads(output)
                assert payload.get("status") == "error" or payload.get("error")
            else:
                assert output.strip()
                row = next(row for row in journal(agent, "tool_error")
                           if row.get("call_id") == item["call_id"])
                assert row["error_kind"] == "disabled"
    finally:
        srv.close()


def test_direct_run_tool_bypass_is_blocked_and_paired(tmp_path, relay, monkeypatch):
    """A manually constructed ToolCall outside read_tool_call is refused with one paired result."""
    agent = full_agent(tmp_path, relay, name="direct")
    work = Path(agent.cfg["workdir"]).resolve()
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_ALLOWED_TOOLS, '["read_file"]')
    shell_call = tool_dispatch._ToolCall(
        number=1, provider_id="call_direct_shell", name="bash",
        args={"command": "echo denied > direct-shell.txt", "description": "Direct shell"}, error=None)
    subagent_call = tool_dispatch._ToolCall(
        number=2, provider_id="call_direct_subagent", name="subagent",
        args={"description": "Direct delegate", "prompt": "ping", "model": "route"}, error=None)
    agent._run_tool(shell_call)
    agent._run_tool(subagent_call)
    assert shell_call.error and subagent_call.error
    assert not (work / "direct-shell.txt").exists()
    assert h.traces(relay) == []
    assert not (agent.h / "subagents").exists()
    outputs = [item for item in agent.items if item.get("type") == "function_call_output"]
    assert {item["call_id"] for item in outputs} == {"call_direct_shell", "call_direct_subagent"}
    assert len(outputs) == 2


def test_background_coupling_without_bash_jobs(tmp_path, relay, monkeypatch):
    """Without bash_jobs, background=True is rejected while foreground and auto_background stay foreground."""
    bg_call = call("bash", 1, command="echo denied-bg", background=True, description="Background attempt")
    fg_call = call("bash", 2, command="echo FOREGROUND_OK", description="Foreground")
    srv = FakeResponses([[bg_call, fg_call], [say("done")]])
    try:
        agent = full_agent(tmp_path, relay, name="bg-coupling", url=srv.url,
                           bash_jobs={"enabled": True, "auto_background": True})
        monkeypatch.setenv(route_policy.ENV_SUBAGENT_ALLOWED_TOOLS, '["shell"]')
        names = tool_names(agent)
        assert "bash_jobs" not in names
        shell = next(tool for tool in agent.tools if tool["name"] == agent.command_tool)
        assert "background" not in shell["parameters"]["properties"]
        assert agent.submit("run shells") == ("replied", "done")
        bg_output = request_tool_outputs(srv.requests[1]["input"], bg_call["call_id"])[0]
        fg_output = request_tool_outputs(srv.requests[1]["input"], fg_call["call_id"])[0]
        assert "FOREGROUND_OK" in fg_output
        assert "FOREGROUND_OK" not in bg_output
        assert agent.bash_jobs.snapshot() == []
        assert pending_index(agent) is None or pending_index(agent)["pending"] == {}
        assert not (agent.h / "bash_jobs").exists()
    finally:
        srv.close()


def test_subagent_background_requires_subagent_jobs(tmp_path, relay, monkeypatch):
    """A background subagent call is refused without subagent_jobs while foreground still launches."""
    bg_call = call("subagent", 1, description="Background", prompt="bg", model="route", background=True)
    fg_call = call("subagent", 2, description="Foreground", prompt="fg", model="route")
    srv = FakeResponses([[bg_call, fg_call], [say("done")]])
    try:
        agent = full_agent(tmp_path, relay, name="sub-bg", url=srv.url)
        monkeypatch.setenv(route_policy.ENV_SUBAGENT_ALLOWED_TOOLS, '["subagent"]')
        assert "subagent" in tool_names(agent) and "subagent_jobs" not in tool_names(agent)
        assert agent.submit("delegate") == ("replied", "done")
        bg_output = json.loads(request_tool_outputs(srv.requests[1]["input"], bg_call["call_id"])[0])
        assert bg_output["status"] == "error"
        assert len(h.traces(relay)) == 1
        fg_output = json.loads(request_tool_outputs(srv.requests[1]["input"], fg_call["call_id"])[0])
        assert fg_output["status"] == "ok"
        assert [job for job in agent.subagent_jobs.snapshot() if job.get("background")] == []
        pending_sub = agent.h / ".state" / "subagent-pending.json"
        assert not pending_sub.exists() or not json.loads(pending_sub.read_text())["offsets"]
    finally:
        srv.close()


def test_resumed_bash_job_not_delivered_when_bash_jobs_disallowed(tmp_path, monkeypatch):
    """A pending completed bash job must not reach a resumed session whose allowed_tools excludes bash_jobs."""
    marker = "UNIQUE_BG_MARKER_9f3k"
    work = tmp_path / "bg" / "work"
    work.mkdir(parents=True, exist_ok=True)
    lsock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    lsock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    lsock.bind(("127.0.0.1", 0))
    lsock.listen(1)
    port = lsock.getsockname()[1]
    # * Hold the child on a bounded loopback barrier until submit returns, and keep the marker out of
    # * shell arguments so it cannot reach the wire through the recorded command.
    emitter = work / "emit_marker.py"
    emitter.write_text(
        "import socket\n"
        f"with socket.create_connection(('127.0.0.1', {port}), timeout=20) as conn:\n"
        "    conn.recv(1)\n"
        f"print({marker!r})\n", encoding="utf-8")
    command = shlex.join([Path(sys.executable).as_posix(), emitter.as_posix()])
    srv = FakeResponses([
        [call("bash", 1, command=command, background=True, description="Start background")],
        [say("started")], [say("resumed seen")],
    ])
    root = make_session(tmp_path / "bg", srv.url, bash_jobs={"enabled": True, "auto_background": True},
                        command_shell="bash", file_tools={"enabled": True}, auth="none")
    first = Agent(root)
    first.log_to_stderr = False
    first.start()
    reopened = None
    conn = None
    try:
        assert first.submit("launch") == ("replied", "started")
        job_id = json.loads(request_tool_outputs(transcript(first.h), "call_bash_1")[0])["job_id"]
        lsock.settimeout(20.0)
        conn, _ = lsock.accept()
        conn.sendall(b"go")
        conn.close()
        conn = None
        terminal = wait_terminal(first, job_id, timeout=20.0)
        assert terminal["status"] == "ok" and terminal["exit_code"] == 0
        output = first.h / "bash_jobs" / job_id / "output.log"
        assert marker in output.read_text(encoding="utf-8", errors="replace")
        assert job_id in pending_index(first)["pending"]
        first.cancel()
        monkeypatch.setenv(route_policy.ENV_SUBAGENT_ALLOWED_TOOLS, '["read_file", "grep"]')
        reopened = Agent(root)
        reopened.log_to_stderr = False
        assert reopened.start() is True
        assert reopened.submit("after restart") == ("replied", "resumed seen")
        wire = json.dumps(srv.requests[-1], ensure_ascii=False)
        assert marker not in wire
        index = pending_index(reopened)
        assert index is not None and job_id in index["pending"]
    finally:
        if conn is not None:
            conn.close()
        lsock.close()
        if reopened is not None:
            reopened.cancel()
        first.cancel()
        srv.close()


def test_resumed_subagent_job_not_delivered_when_subagent_jobs_disallowed(tmp_path, relay, monkeypatch):
    """A pending background subagent result must not be injected when allowed_tools excludes subagent_jobs."""
    marker = "UNIQUE_SUBJOB_MARKER_7x2p"
    models = {"route": {"provider": "Freehand", "model": "anthropic/claude",
                        "provider_args": OPENROUTER_ARGS}}
    script = delegation.write_relay_stub(tmp_path / "held-relay")
    # * Hold the child relay open until the parent turn is idle so pending delivery cannot happen early.
    h.set_stub(monkeypatch, ANSWER=marker)
    gate = delegation._HoldGate(monkeypatch)
    srv = FakeResponses([
        [call("subagent", 1, description="Background", prompt="bg task", model="route", background=True)],
        [say("started")], [say("resumed seen")],
    ])
    root = make_session(tmp_path / "subjob", srv.url,
                        subagent=delegation.relay_config(script, models, default_model="route",
                                                         auto_background=False),
                        auth="none", status_line=False)
    first = Agent(root)
    first.log_to_stderr = False
    first.start()
    reopened = None
    pending_path = first.h / ".state" / "subagent-pending.json"
    try:
        assert first.submit("launch") == ("replied", "started")
        ready = gate.next()
        gate.release(ready["pid"])
        wait_until(lambda: not first.has_background_jobs(), timeout=20.0,
                   what="pending completed subagent job to settle")
        offsets = json.loads(pending_path.read_text(encoding="utf-8"))["offsets"]
        assert len(offsets) == 1
        job_id, = offsets
        first.cancel()
        h.set_stub(monkeypatch)
        monkeypatch.setenv(route_policy.ENV_SUBAGENT_ALLOWED_TOOLS, '["read_file"]')
        reopened = Agent(root)
        reopened.log_to_stderr = False
        assert reopened.start() is True
        assert reopened.submit("after restart") == ("replied", "resumed seen")
        wire = json.dumps(srv.requests[-1], ensure_ascii=False)
        assert marker not in wire
        assert marker not in json.dumps(transcript(reopened.h), ensure_ascii=False)
        assert job_id in json.loads(pending_path.read_text(encoding="utf-8"))["offsets"]
    finally:
        if reopened is not None:
            reopened.cancel()
        first.cancel()
        gate.close()
        srv.close()
