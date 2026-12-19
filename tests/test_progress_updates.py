"""Optional communication changes neither the default prompt nor the loop's stopping decision."""
from __future__ import annotations

import ast
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from fake_providers import FakeAnthropic, FakeChat, text, tool_use
from fakes import BASE_TOOL_SETTINGS, FakeResponses, call, expected_prompt, load_runtime, make_session, say, transcript
from repl_driver import wait_until
import test_subagent as delegation
from freehand.runtime.agent import Agent
from freehand.runtime import progress, providers

relay = delegation.relay
relay_gate = delegation.relay_gate
job_session = delegation.job_session


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def test_reminders_wait_for_silence_rearm_and_stop_after_three():
    clock = Clock()
    r = progress.Reminder(clock)
    clock.now = 100
    assert r.note() is None                       # no reminder before the first response
    r.observe("Found the cause; checking the fix.")
    clock.now += 59
    r.observe("")
    assert r.note() is None
    clock.now += 1
    assert r.note() == progress.REMINDER          # elapsed time after at least one silent response
    assert r.note() is None
    for n in range(2):
        for _ in range(4):
            r.observe("  ")
            assert r.note() is None
        r.observe("")
        clock.now += 300
        assert r.note() == progress.REMINDER
        assert r.sent == n + 2
    for _ in range(10):
        r.observe("")
        clock.now += 60
        assert r.note() is None
    r.observe("Found the cause; checking the fix.")
    assert r.sent == 3 and r.silent == 0
    clock.now += 60
    r.observe("")
    assert r.note() is None


def fake(provider, steps):
    """One entry per response: None for tool-only, text for text plus a tool; the last entry is final text."""
    script = []
    for i, update in enumerate(steps):
        final = i == len(steps) - 1
        args = {"command": "printf tool-output"}
        if provider == providers.RESPONSES:
            script.append(([say(update)] if update else []) + ([] if final else [call("bash", i, **args)]))
        elif provider == providers.ANTHROPIC:
            script.append(([text(update)] if update else []) + ([] if final else [tool_use("bash", i, **args)]))
        else:
            entry = {"content": update}
            if not final:
                entry["tool_calls"] = [("bash", args)]
            script.append(entry)
    return {providers.RESPONSES: FakeResponses, providers.ANTHROPIC: FakeAnthropic,
            providers.CHAT: FakeChat}[provider](script)


def agent(tmp_path, srv, provider=providers.RESPONSES, **cfg):
    h = make_session(tmp_path, srv.url, provider=provider, status_line=False, **cfg)
    a = load_runtime(h).Agent(h)
    a.log_to_stderr = False
    a.start()
    a.credentials = lambda force_refresh=False: ("test-key", "api_key")
    return a


def runtime_agent(tmp_path, srv, provider=providers.RESPONSES, **cfg):
    h = make_session(tmp_path, srv.url, provider=provider, status_line=False, **cfg)
    a = Agent(h)
    a.log_to_stderr = False
    a.start()
    a.credentials = lambda force_refresh=False: ("test-key", "api_key")
    return a


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT, providers.ANTHROPIC])
@pytest.mark.parametrize("enabled", [False, True])
def test_opt_in_prompt_and_reminder_reach_all_providers_without_extra_calls(tmp_path, provider, enabled):
    srv = fake(provider, [None] * 6 + ["Done."])
    try:
        a = agent(tmp_path, srv, provider, progress_updates=enabled, **BASE_TOOL_SETTINGS)
        original = expected_prompt(a.h, a.provider.image_part)
        assert a.prompt == original + (progress.PROMPT if enabled else "")
        assert a.submit("check it") == ("replied", "Done.")
        assert len(srv.requests) == 7
        assert ("## Progress updates" in json.dumps(srv.requests[0])) is enabled
        for i, request in enumerate(srv.requests):
            assert (progress.REMINDER in json.dumps(request)) is (enabled and i >= 5)
        notes = json.dumps(transcript(a.h))
        assert notes.count(progress.REMINDER) == int(enabled)
        records = [json.loads(line) for line in (a.log_dir / "journal.jsonl").read_text().splitlines()]
        assert len([r for r in records if r["kind"] == "progress_reminder"]) == int(enabled)
    finally:
        srv.close()


def test_unset_preserves_prompt_and_a_final_reply_does_not_trigger_continuation(tmp_path):
    srv = fake(providers.RESPONSES, ["Done."])
    try:
        a = agent(tmp_path, srv, **BASE_TOOL_SETTINGS)
        assert a.cfg["progress_updates"] is False
        assert a.prompt == expected_prompt(a.h)
        assert a.submit("hi") == ("replied", "Done.")
        assert len(srv.requests) == 1
        assert progress.REMINDER not in json.dumps(transcript(a.h))
    finally:
        srv.close()


def test_updates_and_new_user_turns_reset_silence(tmp_path):
    srv = fake(providers.RESPONSES, [None] * 4 + ["Found it."] + [None] * 4 + ["Done."])
    try:
        a = agent(tmp_path, srv, progress_updates=True)
        assert a.submit("check") == ("replied", "Done.")
        assert progress.REMINDER not in json.dumps(srv.requests)
        assert a.submit("another question") == ("replied", "script exhausted")
        assert progress.REMINDER not in json.dumps(srv.requests[-1])
    finally:
        srv.close()


def test_elapsed_time_excludes_tool_work_and_never_interrupts_it(tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(progress.time, "monotonic", clock)
    srv = fake(providers.RESPONSES, [None, "Done."])
    try:
        a = agent(tmp_path, srv, progress_updates=True)
        completed = []

        def tool(args, n):
            assert progress.REMINDER not in json.dumps(a.items)
            clock.now += 61
            completed.append(True)
            return "the long operation finished"

        a.tool_bash = tool
        assert a.submit("long job") == ("replied", "Done.")
        assert completed == [True] and len(srv.requests) == 2
        assert progress.REMINDER not in json.dumps(srv.requests[1])
        assert "the long operation finished" in json.dumps(srv.requests[1])
    finally:
        srv.close()


def test_prompt_reloads_do_not_duplicate_and_disabling_restores_original(tmp_path):
    srv = fake(providers.RESPONSES, ["Done."])
    try:
        a = agent(tmp_path, srv, progress_updates=True, **BASE_TOOL_SETTINGS)
        a.load_prompt()
        assert a.prompt.count("## Progress updates") == 1
        assert "## Progress updates" not in (a.h / "prompt.md").read_text()
        a.cfg["progress_updates"] = False
        a.load_prompt()
        assert a.prompt == expected_prompt(a.h)
    finally:
        srv.close()


def test_progress_module_parses_on_python_312():
    ast.parse(Path(progress.__file__).read_text(), feature_version=(3, 12))


def test_progress_pause_for_tools_and_background_jobs(tmp_path, monkeypatch, job_session, relay_gate):
    """Tool execution and live background work never count as model silence or defer a reminder onto one step."""
    clock = Clock()
    monkeypatch.setattr(progress, "time", SimpleNamespace(monotonic=clock))
    srv = fake(providers.RESPONSES, [None, "Done."])
    first = tmp_path / "first"
    first.mkdir()
    try:
        a = runtime_agent(first, srv, progress_updates=True)
        completed = []

        def tool(args, n):
            assert progress.REMINDER not in json.dumps(a.items)
            clock.now += 61
            completed.append(True)
            return "the long operation finished"

        a.tool_bash = tool
        assert a.submit("long job") == ("replied", "Done.")
        assert completed == [True] and len(srv.requests) == 2
        records = [json.loads(line) for line in (a.log_dir / "journal.jsonl").read_text().splitlines()]
        assert not [row for row in records if row.get("kind") == "progress_reminder"]
        assert progress.REMINDER not in json.dumps(srv.requests)
    finally:
        srv.close()

    bg_clock = Clock()
    monkeypatch.setattr(progress, "time", SimpleNamespace(monotonic=bg_clock))
    tool_started, allow_tool = threading.Event(), threading.Event()
    script = [[call("subagent", 1, description="Background", prompt="slow background", model="route",
                    background=True)]]
    script += [[call("bash", number, command="tool")] for number in range(2, 7)]
    script += [[say("Done.")]]
    agent_bg, server, pool = job_session(script, settings={"audit": "off"}, progress_updates=True)

    def slow_tool(args, n):
        assert progress.REMINDER not in json.dumps(agent_bg.items)
        tool_started.set()
        assert allow_tool.wait(20)
        return "tool finished"

    agent_bg.tool_bash = slow_tool
    running = pool.submit(agent_bg.submit, "run background work and a tool")
    try:
        child = relay_gate.next()
        assert tool_started.wait(20)
        bg_clock.now += 300
        relay_gate.release(child["pid"])
        wait_until(lambda: not agent_bg.has_background_jobs(), 20.0, "the background child to finish")
        allow_tool.set()
        assert running.result(timeout=20) == ("replied", "Done.")
    finally:
        allow_tool.set()
        if not running.done():
            agent_bg.cancel()
    records = [json.loads(line) for line in (agent_bg.log_dir / "journal.jsonl").read_text().splitlines()]
    reminders = [row for row in records if row.get("kind") == "progress_reminder"]
    assert len(reminders) == 1 and reminders[0]["count"] == 1
    assert progress.REMINDER not in json.dumps(server.requests[:6])
    assert progress.REMINDER in json.dumps(server.requests[6])


def test_progress_cooldown_cap_and_short_updates_per_run(tmp_path, monkeypatch):
    """Cooldown bounds reminders, short updates do not rearm the cap, and each user run receives three."""
    clock = Clock()
    reminder = progress.Reminder(clock)
    clock.now = 10
    reminder.observe("started")
    clock.now = 70
    reminder.observe("")
    assert reminder.note() == progress.REMINDER and reminder.sent == 1
    reminder.observe("")
    clock.now = 70 + 299
    assert reminder.note() is None
    clock.now = 70 + 300
    assert reminder.note() == progress.REMINDER and reminder.sent == 2
    reminder.observe("short status")
    assert reminder.sent == 2 and reminder.silent == 0
    clock.now += 10_000
    reminder.observe("")
    assert reminder.note() == progress.REMINDER and reminder.sent == 3
    for _ in range(5):
        reminder.observe("short status")
        clock.now += 60
        reminder.observe("")
        assert reminder.note() is None
    assert reminder.sent == 3

    turn_clock = Clock()
    monkeypatch.setattr(progress, "time", SimpleNamespace(monotonic=turn_clock))
    srv = FakeResponses([])

    def step(advance, number, short=None):
        def respond(_body):
            turn_clock.now += advance
            items = [say(short)] if short else []
            return items + [call("bash", number, command="noop")]
        return respond

    first_run = [
        step(0, 1), step(60, 2), step(299, 3), step(1, 4), step(300, 5),
        step(0, 6, short="short status"), step(1000, 7), [say("first done")],
    ]
    second_run = [
        step(0, 101), step(60, 102), step(299, 103), step(1, 104), step(300, 105),
        step(1000, 106), [say("second done")],
    ]
    srv.script.extend(first_run + second_run)
    try:
        a = runtime_agent(tmp_path, srv, progress_updates=True)
        a.tool_bash = lambda args, n: "ok"
        assert a.submit("first run") == ("replied", "first done")
        records = [json.loads(line) for line in (a.log_dir / "journal.jsonl").read_text().splitlines()]
        assert len([row for row in records if row.get("kind") == "progress_reminder"]) == 3
        assert a.submit("second run") == ("replied", "second done")
        records = [json.loads(line) for line in (a.log_dir / "journal.jsonl").read_text().splitlines()]
        assert len([row for row in records if row.get("kind") == "progress_reminder"]) == 6
    finally:
        srv.close()
