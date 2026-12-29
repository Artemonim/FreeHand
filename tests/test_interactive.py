"""Interactive sessions: turns, interruptions, persistence and plain progress output."""
from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fakes import (BASE_TOOL_SETTINGS, FakeResponses, call, default_tool_names, developer_texts, load_runtime,
                   make_session, say, transcript)
from waiting import wait_until
from freehand import control, export, headless, session, textutil
from freehand.runtime import agent as runtime, progress, shellenv


# * Turns
def test_a_reply_without_tools_ends_the_turn_and_the_next_message_continues(tmp_path):
    srv = FakeResponses([[say("Hi! What should I do?")],
                         [call("bash", 2, command="echo hello > hello.txt")], [say("Created hello.txt.")]])
    try:
        h = make_session(tmp_path, srv.url, max_turns=None)
        agent = load_runtime(h).Agent(h)
        agent.start()
        assert agent.submit("hello") == ("replied", "Hi! What should I do?")
        assert agent.submit("create hello.txt") == ("replied", "Created hello.txt.")
    finally:
        srv.close()
    assert (tmp_path / "work" / "hello.txt").read_text() == "hello\n"
    users = [i for i in transcript(h) if i.get("role") == "user"]
    assert [u["content"][0]["text"] for u in users] == ["hello", "create hello.txt"]
    assert not any("no tool was called" in t for t in developer_texts(srv.requests[1]["input"]))
    assert json.loads((h / ".state" / "meta.json").read_text())["status"] == "idle"


def test_a_session_open_in_two_processes_takes_up_the_others_turns_and_counts(tmp_path):
    # * Both clients must see each other's turns without a context-edit warning or stale token counts.
    srv = FakeResponses([[say("Hi.")], [say("noted")], [say("BANANA")], [say("again")]])
    try:
        h = make_session(tmp_path, srv.url, max_turns=None)
        mod = load_runtime(h)
        web, term = mod.Agent(h), mod.Agent(h)
        web.start()
        web.submit("hello")
        term.start()
        term.submit("Remember the word BANANA.")
        assert web.submit("Which word?") == ("replied", "BANANA")
        assert term.submit("And now?") == ("replied", "again")
    finally:
        srv.close()
    sent = json.dumps(srv.requests[2]["input"])
    assert "Remember the word BANANA." in sent and "edited transcript.json" not in sent
    assert '"transcript_edit"' not in (h / "log" / "journal.jsonl").read_text()
    meta = json.loads((h / ".state" / "meta.json").read_text())
    assert meta["model_calls"] == 4
    users = [i["content"][0]["text"] for i in transcript(h) if i.get("role") == "user"]
    assert users == ["hello", "Remember the word BANANA.", "Which word?", "And now?"]


def test_finish_is_not_a_tool_and_a_reply_ends_the_turn(tmp_path):
    srv = FakeResponses([[call("finish", 1, summary="all done")], [say("all done")]])
    try:
        h = make_session(tmp_path, srv.url)
        agent = load_runtime(h).Agent(h)
        agent.start()
        assert agent.submit("go") == ("replied", "all done")
    finally:
        srv.close()
    assert [t["name"] for t in srv.requests[0]["tools"]] == default_tool_names()
    outs = [i["output"] for i in transcript(h) if i.get("type") == "function_call_output"]
    assert outs == ["unknown tool finish"]


def test_an_interrupt_closes_open_tool_calls_and_tells_the_model(tmp_path):
    srv = FakeResponses([[call("bash", 1, command="echo one"), call("bash", 2, command="echo two")], [say("ok")]])

    def ctrl_c_on_second_tool(kind, data):
        if kind == "tool_start" and data["args"].get("command") == "echo two":
            raise KeyboardInterrupt

    try:
        h = make_session(tmp_path, srv.url)
        agent = load_runtime(h).Agent(h)
        agent.start()
        agent.observer = ctrl_c_on_second_tool
        with pytest.raises(KeyboardInterrupt):
            agent.submit("run two commands")      # tidies the stopped turn itself, before the lock is let go
        agent.observer = None
        assert agent.submit("never mind") == ("replied", "ok")
    finally:
        srv.close()
    sent = srv.requests[1]["input"]
    calls = {i["call_id"] for i in sent if i.get("type") == "function_call"}
    outputs = {i["call_id"]: i["output"] for i in sent if i.get("type") == "function_call_output"}
    assert calls == set(outputs) and "interrupted by the user" in outputs["call_bash_2"]
    assert any("interrupted your previous turn" in t for t in developer_texts(sent))


@pytest.mark.posix_only
def test_ctrl_c_during_a_command_kills_its_process_group(tmp_path):
    srv = FakeResponses([[call("bash", 1, command="echo $$ > pid; sleep 30")]])
    try:
        h = make_session(tmp_path, srv.url)
        agent = load_runtime(h).Agent(h)
        agent.start()
        threading.Timer(1.5, lambda: os.kill(os.getpid(), signal.SIGINT)).start()
        with pytest.raises(KeyboardInterrupt):
            agent.submit("sleep")
    finally:
        srv.close()
    pid = int((tmp_path / "work" / "pid").read_text())
    time.sleep(0.2)
    alive = subprocess.run(["ps", "-p", str(pid)], capture_output=True).returncode == 0
    assert not alive


def test_reasoning_items_rejected_after_a_model_switch_are_dropped(tmp_path):
    from http.server import BaseHTTPRequestHandler

    from fakes import send_json
    from test_runtime import serve
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            if any(i.get("type") == "reasoning" for i in body["input"]):
                send_json(self, 400, {"error": {"message": "The encrypted content could not be verified.",
                                                "param": "input", "code": "invalid_encrypted_content"}})
            else:
                send_json(self, 200, {"id": "r", "status": "completed", "output": [say("fine")],
                                      "usage": {"input_tokens": 10, "output_tokens": 1}})

    server, url = serve(Handler)
    try:
        h = make_session(tmp_path, url, stream=False)
        agent = load_runtime(h).Agent(h)
        agent.start()
        agent.items.append({"type": "reasoning", "id": "rs_old", "summary": [],
                            "encrypted_content": "from-another-model"})
        assert agent.submit("hi") == ("replied", "fine")
    finally:
        server.shutdown()
        server.server_close()
    assert len(requests) == 2 and not any(i.get("type") == "reasoning" for i in transcript(h))


def test_bash_tool_names_the_real_account(tmp_path):
    mod = load_runtime(tmp_path / "s")
    assert "as root in the workdir" in mod.TOOLS[0]["description"]
    agent = mod.Agent(tmp_path / "s")
    import getpass
    assert f"as {getpass.getuser()} in the workdir" in agent.tools[0]["description"]


# * Sessions
def test_interactive_session_layout_and_user_settings(tmp_path):
    session.save_setting("model", "gpt-6.1-sol")
    session.save_setting("reasoning_effort", "medium")
    d = session.create(tmp_path, interactive=True)
    cfg = json.loads((d / "config.json").read_text())
    assert cfg["workdir"] == str(tmp_path) and cfg["model"] == "gpt-6.1-sol" and cfg["reasoning_effort"] == "medium"
    assert cfg["max_turns"] is None and cfg["reasoning_summary"] == "auto"
    # * Only Web and Desktop sessions render Markdown images and need the display note.
    assert "## Displaying images" not in session.PROMPT.read_text()
    assert (d / "prompt.md").read_text() == session.PROMPT.read_text() + session.INTERACTIVE_NOTE
    web = session.create(tmp_path, interactive=True, web=True)
    assert (web / "prompt.md").read_text() == (session.PROMPT.read_text() + session.DISPLAY_NOTE
                                               + session.INTERACTIVE_NOTE)
    headless = session.create(tmp_path, interactive=False)
    assert (headless / "prompt.md").read_text() == session.PROMPT.read_text()
    assert "max_turns" not in json.loads((headless / "config.json").read_text())


def test_project_instructions_from_repo_root_down_to_cwd(tmp_path):
    repo = tmp_path / "repo"
    sub = repo / "pkg" / "mod"
    sub.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "AGENTS.md").write_text("root rules")
    (repo / "pkg" / "CLAUDE.md").write_text("pkg rules")
    (sub / "AGENTS.md").write_text("mod rules")
    (sub / "CLAUDE.md").write_text("ignored: AGENTS.md wins in the same directory")
    files = session.project_files(sub)
    assert [f.read_text() for f in files] == ["root rules", "pkg rules", "mod rules"]
    block = session.context_block(sub)
    assert block.startswith("<context>\n<environment>\ncwd: ") and "git repository:" in block
    assert block.index("root rules") < block.index("pkg rules") < block.index("mod rules")
    assert "ignored" not in block


@pytest.mark.parametrize(("offset", "expected_time"), [
    (timedelta(hours=3), "time: 14:05 +03:00"),
    (timedelta(hours=-3, minutes=-30), "time: 14:05 -03:30"),
    (timedelta(hours=5, minutes=45), "time: 14:05 +05:45"),
    (timedelta(0), "time: 14:05 +00:00"),
])
def test_environment_reports_date_local_time_and_utc_offset(tmp_path, monkeypatch, offset, expected_time):
    zone = timezone(offset)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 2, 14, 5, tzinfo=zone)

        def astimezone(self, tz=None):
            return self

    monkeypatch.setattr(session, "datetime", FrozenDateTime)
    repo = tmp_path / "repo"
    sub = repo / "pkg"
    sub.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    lines = session.environment(sub).splitlines()
    assert lines[0] == f"cwd: {sub}"
    assert "date: 2026-01-02" in lines
    assert expected_time in lines
    assert any(line.startswith("git repository:") for line in lines)


def test_environment_uses_one_clock_snapshot_for_date_and_time(tmp_path, monkeypatch):
    class CrossingDateTime(datetime):
        calls = 0

        @classmethod
        def now(cls, tz=None):
            cls.calls += 1
            if cls.calls == 1:
                return cls(2026, 1, 2, 23, 59, tzinfo=timezone(timedelta(hours=2)))
            return cls(2026, 1, 3, 0, 0, tzinfo=timezone(timedelta(hours=2)))

        def astimezone(self, tz=None):
            return self

    monkeypatch.setattr(session, "datetime", CrossingDateTime)
    lines = session.environment(tmp_path).splitlines()
    assert "date: 2026-01-02" in lines
    assert "time: 23:59 +02:00" in lines


def test_sessions_are_listed_per_directory_most_recent_first(tmp_path):
    srv = FakeResponses([[say("one")], [say("two")]])
    try:
        session.save_setting("api_base", srv.url)
        first = session.create(tmp_path, interactive=True)
        a = runtime.Agent(first)
        a.start()
        a.submit(session.context_block(tmp_path) + "first task")
        time.sleep(0.05)
        second = session.create(tmp_path, interactive=True)
        b = runtime.Agent(second)
        b.start()
        b.submit("second task")
        session.create(tmp_path, interactive=True)             # never used: not listed
        session.create(tmp_path / "elsewhere", interactive=True)
    finally:
        srv.close()
    found = session.for_cwd(tmp_path)
    assert [s["path"] for s in found] == [second, first]
    assert found[1]["title"] == "first task"


def test_first_message_sends_session_context_and_interactive_instructions(tmp_path):
    with closing(FakeResponses([[say("Hello from the model.")]])) as srv:
        session.save_setting("api_base", srv.url)
        d = session.create(tmp_path, interactive=True, overrides=BASE_TOOL_SETTINGS)
        with closing(control.Controller(d, tmp_path)) as c:
            c.send("hello there")
            wait_until(lambda: not c.busy, what="the first reply")
            view = c.conversation()
            assert view["state"]["model_calls"] == 1
            assert any(e.get("text") == "Hello from the model." for e in view["history"])
    sent = srv.requests[0]
    first = sent["input"][0]["content"][0]["text"]
    assert first.startswith("<context>\n<environment>") and first.endswith("</context>\n\nhello there")
    # * The session file uses native newlines. The runtime appends the progress note in memory.
    assert sent["instructions"].endswith(session.INTERACTIVE_NOTE.replace("\n", os.linesep) + progress.PROMPT)
    assert sent["reasoning"]["summary"] == "auto"


def test_typing_while_the_model_works_is_delivered_at_its_next_step(tmp_path):
    entered, release = threading.Event(), threading.Event()

    def first_step(_request):
        entered.set()
        assert release.wait(10)
        return [call("bash", 1, command="echo slept")]

    with closing(FakeResponses([first_step, [say("Checked both.")]])) as srv:
        session.save_setting("api_base", srv.url)
        with closing(control.Controller(session.create(tmp_path, interactive=True), tmp_path)) as c:
            c.send("check a")
            try:
                assert entered.wait(10)
                assert c.send("also check b") == "queued"
            finally:
                release.set()
            wait_until(lambda: not c.busy, what="the steered turn")
            history = [e.get("text") for e in c.conversation()["history"]]
    assert len(srv.requests) == 2
    second = srv.requests[1]["input"]
    texts = [c.get("text", "") for i in second if i.get("role") == "user" for c in i["content"]]
    assert texts[-1] == "also check b"
    out_at = max(n for n, i in enumerate(second) if i.get("type") == "function_call_output")
    user_at = max(n for n, i in enumerate(second) if i.get("role") == "user")
    assert user_at > out_at and history.index("also check b") < history.index("Checked both.")


def test_interrupt_stops_a_running_command_and_the_session_goes_on(tmp_path):
    script = [[call("bash", 1, command="echo $$ > pid; sleep 30")], [say("Stopped, as you asked.")]]
    with closing(FakeResponses(script)) as srv:
        session.save_setting("api_base", srv.url)
        with closing(control.Controller(session.create(tmp_path, interactive=True), tmp_path)) as c:
            c.send("run the long job")
            pid_file = tmp_path / "pid"
            wait_until(lambda: pid_file.exists() and pid_file.read_text().strip(), what="the command")
            t0 = time.monotonic()
            c.interrupt()
            wait_until(lambda: not c.busy, what="the stop")
            assert time.monotonic() - t0 < 5
            assert any(e["type"] == "interrupt" for e in c.conversation()["history"])
            pid = int(pid_file.read_text())
            ps = "ps"
            if os.name == "nt":
                # * Bash writes an MSYS PID, so query the same distribution's process table.
                bash = Path(shellenv.resolve_windows_bash(os.environ))
                ps = bash.with_name("ps.exe")
                if not ps.is_file():
                    ps = bash.parents[1] / "usr/bin/ps.exe"
            wait_until(lambda: subprocess.run([ps, "-p", str(pid)], capture_output=True).returncode != 0,
                       what="the command's process to exit")
            c.send("ok, what happened?")
            wait_until(lambda: not c.busy, what="the turn after the command stopped")
    sent = srv.requests[1]["input"]
    outputs = [i["output"] for i in sent if i.get("type") == "function_call_output"]
    assert outputs == ["[interrupted by the user before this finished]"]
    assert any("interrupted your previous turn" in t for t in developer_texts(sent))


def test_interrupt_cuts_a_model_response_that_is_still_streaming(tmp_path):
    from http.server import BaseHTTPRequestHandler

    from test_runtime import serve
    hold = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b'event: response.created\ndata: {"type": "response.created", "response": {}}\n\n')
            self.wfile.flush()
            hold.wait(30)                              # the model "thinks" until the test ends

    server, url = serve(Handler)
    try:
        session.save_setting("api_base", url)
        with closing(control.Controller(session.create(tmp_path, interactive=True), tmp_path)) as c:
            c.send("think hard")
            wait_until(lambda: c.busy and c.agent._resp is not None, what="the open response")
            t0 = time.monotonic()
            c.interrupt()
            wait_until(lambda: not c.busy, what="the interrupted stream")
            assert time.monotonic() - t0 < 5
            assert any(e["type"] == "interrupt" for e in c.conversation()["history"])
    finally:
        hold.set()
        server.shutdown()
        server.server_close()


def test_replies_render_as_markdown_blocks():
    buf = io.StringIO()
    r = headless.PlainEvents(buf)
    reply = ("# Plan\nSome **bold** text and `code`.\n\n- one\n- two\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n"
             "```python\nx = 1\n\ny = 2\n```\nafter")
    for piece in (reply[i:i + 7] for i in range(0, len(reply), 7)):         # arrives in arbitrary chunks
        r("stream", {"event": "response.output_text.delta", "data": {"delta": piece}})
    r("stream", {"event": "response.output_item.done", "data": {}})
    out = buf.getvalue()
    assert "**" not in out and "`code`" not in out and "Some bold text and code." in out
    assert " │  - one" in out and " │  - two" in out and "Plan" in out and "# Plan" not in out
    assert "│ a │ b │" in out and "├───┼───┤" in out                         # tables in full boxes
    assert "x = 1" in out and "y = 2" in out and "```" not in out           # the blank line stayed inside the block
    assert out.index("x = 1") < out.index("y = 2") < out.index("after")


def test_rewind_restores_the_conversation_and_files_before_a_message(tmp_path):
    script = [[say("one")], [call("bash", 1, command="echo hi > made.txt")], [say("two")]]
    with closing(FakeResponses(script)) as srv:
        session.save_setting("api_base", srv.url)
        work = tmp_path / "work"
        work.mkdir()
        d = session.create(work, interactive=True)
        with closing(control.Controller(d, work)) as c:
            for message in ("first message", "second message"):
                c.send(message)
                wait_until(lambda: not c.busy, what="the turn before rewind")
            assert (work / "made.txt").exists()
            assert c.rewind(1, "both")["text"] == "second message"
            texts = [textutil.user_item_text(i) for i in c.agent.items]
    assert not (work / "made.txt").exists()
    assert any("first message" in t for t in texts) and not any("second message" in t for t in texts)
    users = [e["text"] for e in export.timeline(d) if e["kind"] == "user"]
    assert users == ["first message"]


def test_fork_goes_on_in_a_copy_and_leaves_the_session_as_it_was(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    with closing(FakeResponses([[say("first reply")], [say("second reply")]])) as srv:
        session.save_setting("api_base", srv.url)
        before = session.create(project, interactive=True)
        with closing(control.Controller(before, project)) as c:
            c.send("remember 42")
            wait_until(lambda: not c.busy, what="the first reply")
            items = len(c.agent.items)
            branch = c.branch(0)
        with closing(control.Controller(branch, project)) as c:
            assert branch != before and len(c.agent.items) == items
            c.send("what was it?")
            wait_until(lambda: not c.busy, what="the reply on the branch")
    assert "remember 42" in json.dumps(srv.requests[1]["input"])
    assert len(json.loads((before / "transcript.json").read_text(encoding="utf-8"))["items"]) == items
    assert session.info(branch)["title"].endswith("(branch)")
    copy = session.fork(before)
    assert copy != before and len(json.loads((copy / "transcript.json").read_text(encoding="utf-8"))["items"]) == items
