"""Behavioral contract tests for opt-in background command jobs (TODO.md Track 1.1-1.3)."""
from __future__ import annotations

import base64
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

import pytest

from fake_providers import FakeChat
from fakes import (BASE_TOOL_SETTINGS, FakeResponses, call, default_tool_names, expected_prompt, make_session, say,
                   transcript)
from waiting import wait_until
from freehand import cli, control, session
from freehand.runtime import bash_jobs, providers, shellenv
from freehand.runtime.agent import Agent, Cancelled, SessionBusy, tool_specs
from freehand.runtime.winshell import quote_powershell
from test_server import Client

WINDOWS = os.name == "nt"
SHELL_CHOICES = ["bash"] + (["powershell", "cmd"] if WINDOWS else [])
JOB_ID = re.compile(r"bjob_[0-9a-f]{32}")

WORKER = """import os, subprocess, sys, time
from pathlib import Path
mode, ready, release = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
marker = sys.argv[4] if len(sys.argv) > 4 else ""
if marker:
    print(marker, flush=True)
print("worker-error", file=sys.stderr, flush=True)
pending = ready.with_name(f"{ready.name}.{os.getpid()}.tmp")
if mode == "sleep":
    pending.write_text(str(os.getpid()))
    pending.replace(ready)
    time.sleep(60)
    sys.exit(0)
if mode == "tick":
    out = sys.stdout.buffer
    for _ in range(14):
        out.write(b"tick")
        out.flush()
        time.sleep(0.18)
    out.write(b"\\nfinished\\n")
    out.flush()
    sys.exit(0)
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
pending.write_text(f"{os.getpid()} {child.pid}")
pending.replace(ready)
while not release.exists():
    time.sleep(0.03)
if mode == "hold":
    print("finished", flush=True)
    sys.exit(0)
time.sleep(120)
"""


def bash_usable() -> bool:
    # * Windows resolves Git Bash inside tool_bash without skipping; POSIX checks PATH for bash.
    return WINDOWS or bool(shutil.which("bash"))


def host_shell() -> str:
    return "bash" if not WINDOWS else "powershell"


def clean_shell() -> str:
    """A host shell whose startup adds no progress records to captured output."""
    return "bash" if not WINDOWS else "cmd"


def tool_for(shell: str) -> str:
    return "cmd" if shell == "cmd" else "powershell" if shell in ("powershell", "pwsh") else "bash"


def py_cmd(shell: str, script: str, *args: str) -> str:
    tail = " ".join([script, *args])
    if shell == "bash":
        return f"{shlex.quote(Path(sys.executable).as_posix())} {tail}"
    if shell == "cmd":
        return f'"{sys.executable}" {tail}'
    return f"& {quote_powershell(sys.executable)} {tail}"


def echo_pair(shell: str, out: str, err: str) -> str:
    if shell == "bash":
        return f"echo {out}; printf '{err}\\n' >&2"
    if shell == "cmd":
        return f"echo {out}\necho {err} 1>&2"
    return f"Write-Output '{out}'\n[Console]::Error.WriteLine('{err}')"


def write_worker(work: Path) -> Path:
    work.mkdir(parents=True, exist_ok=True)
    path = work / "worker.py"
    path.write_text(WORKER, encoding="utf-8")
    return path


def emit_worker(work: Path) -> Path:
    work.mkdir(parents=True, exist_ok=True)
    path = work / "emit.py"
    path.write_text(
        "import sys\n"
        "kind = sys.argv[1]\n"
        "out = sys.stdout.buffer\n"
        "if kind == 'lines':\n"
        "    for i in range(1, 61):\n"
        "        out.write(f'line{i:02d}\\n'.encode())\n"
        "elif kind == 'huge':\n"
        "    out.write(('é' * 20000 + '\\n').encode('utf-8'))\n"
        "elif kind == 'long':\n"
        "    out.write(b'z' * 100)\n"
        "out.flush()\n", encoding="utf-8")
    return path


@pytest.fixture(params=SHELL_CHOICES)
def shell(request):
    if request.param == "bash" and not bash_usable():
        pytest.skip("bash is unavailable on this host")
    return request.param


@pytest.fixture
def make_agent(tmp_path):
    with ExitStack() as resources:
        def create(script, *, server=FakeResponses, name="s", start=True, **config):
            srv = server(script)
            resources.callback(srv.close)
            config.setdefault("auth", "none")
            config.setdefault("status_line", False)
            h = make_session(tmp_path / name, srv.url, **config)
            agent = Agent(h)
            agent.log_to_stderr = False
            resources.callback(lambda: agent.cancel())
            if start:
                agent.start()
            return agent, srv

        yield create


def request_output(agent, call_id):
    return next(item["output"] for item in transcript(agent.h)
                if item.get("type") == "function_call_output" and item.get("call_id") == call_id)


def journal(agent, kind=None):
    path = agent.h / "log" / "journal.jsonl"
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return [record for record in records if kind is None or record.get("kind") == kind]


def pending_index(agent):
    path = agent.h / ".state" / "bash-pending.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def note_rows_from_text(text):
    payload = ""
    for line in reversed(text.splitlines()):
        candidate = line.strip()
        if candidate.startswith("[") and candidate.endswith("]"):
            payload = candidate
            break
    if not payload:
        return []
    try:
        rows = json.loads(payload)
    except ValueError:
        return []
    if not isinstance(rows, list) or not rows:
        return []
    if not all(isinstance(row, dict) and isinstance(row.get("job_id"), str)
               and JOB_ID.fullmatch(row["job_id"]) for row in rows):
        return []
    return rows


def _iter_strings(value):
    if isinstance(value, str):
        yield value
        stripped = value.strip()
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(value)
            except ValueError:
                return
            yield from _iter_strings(parsed)
    elif isinstance(value, dict):
        for child in value.values():
            yield from _iter_strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _iter_strings(child)


def request_note_texts(body):
    return [text for text in _iter_strings(body) if note_rows_from_text(text)]


def request_notes(body):
    return [row for text in request_note_texts(body) for row in note_rows_from_text(text)]


def wait_terminal(agent, job_id, timeout=20.0):
    def settled():
        events = [event for event in journal(agent, "bash_job")
                  if event.get("job_id") == job_id and event.get("state") == "terminal"]
        return events[-1] if events else None

    # * The monitor publishes the terminal row before it releases handles and the session lease.
    wait_until(lambda: settled() is not None and not agent.bash_jobs.active() and any(
        job["job_id"] == job_id and job.get("state") == "terminal"
        for job in agent.bash_jobs.snapshot()), timeout, f"terminal event for {job_id}")
    return settled()


def wait_terminal_event(agent, job_id, timeout=20.0):
    """Wait until the terminal journal row exists while other jobs of the agent may still run."""
    def terminal():
        events = [event for event in journal(agent, "bash_job")
                  if event.get("job_id") == job_id and event.get("state") == "terminal"]
        return events[-1] if events else None

    wait_until(lambda: terminal() is not None, timeout, f"terminal event for {job_id}")
    return terminal()


def wait_ready(work: Path, name: str = "ready.txt", timeout=20.0):
    wait_until(lambda: (work / name).is_file(), timeout, f"worker marker {name}")
    return [int(value) for value in (work / name).read_text(encoding="utf-8").split()]


def pid_alive(pid: int) -> bool:
    if WINDOWS:
        result = subprocess.run(["tasklist", "/FI", f"PID eq {int(pid)}", "/NH"], capture_output=True,
                                text=True, timeout=10)
        return str(int(pid)) in result.stdout
    result = subprocess.run(["ps", "-o", "stat=", "-p", str(int(pid))], capture_output=True, text=True, timeout=5)
    return (result.returncode == 0 and bool(result.stdout.strip())
            and not result.stdout.lstrip().startswith("Z"))


@contextmanager
def process_handles(pids):
    with ExitStack() as resources:
        handles = []
        if WINDOWS:
            import _winapi
            for pid in pids:
                handle = _winapi.OpenProcess(0x00100000, False, int(pid))
                resources.callback(_winapi.CloseHandle, handle)
                handles.append(handle)
        yield handles


def assert_processes_alive(pids, handles):
    if WINDOWS:
        import _winapi
        for handle in handles:
            assert _winapi.WaitForSingleObject(handle, 0) == 0x102
        return
    for pid in pids:
        assert pid_alive(pid), pid


def assert_processes_stopped(pids, handles):
    if WINDOWS:
        import _winapi
        for handle in handles:
            assert _winapi.WaitForSingleObject(handle, 5000) == 0
        return
    for pid in pids:
        wait_until(lambda pid=pid: not pid_alive(pid), 5.0, f"process {pid} to exit")


def release_job(work: Path, release: str = "release.txt") -> None:
    (work / release).write_text("go", encoding="utf-8")


class Events:
    def __init__(self, controller):
        self.condition = threading.Condition()
        self.events = []
        controller.listeners.append(self.emit)

    def emit(self, event):
        with self.condition:
            self.events.append(event)
            self.condition.notify_all()

    def mark(self):
        with self.condition:
            return len(self.events)

    def wait(self, predicate, *, after=0, timeout=20.0, what="event"):
        with self.condition:
            found = self.condition.wait_for(
                lambda: next((event for event in self.events[after:] if predicate(event)), None) is not None,
                timeout=timeout)
            assert found, (what, self.events[after:])
            return next(event for event in self.events[after:] if predicate(event))

    def close(self, controller):
        with controller.lock:
            if self.emit in controller.listeners:
                controller.listeners.remove(self.emit)


def configure_web(srv, **settings):
    data = {"api_base": srv.url, "model": "fake", "auth": "none",
            "bash_jobs": {"enabled": True}, "command_shell": host_shell(), "bash_timeout_s": 20}
    data.update(settings)
    for key, value in data.items():
        session.save_setting(key, value)


def start_web_turn(events, client, sid, text):
    before = events.mark()
    status, made = client.request(f"/api/sessions/{sid}/message", {"text": text})
    assert status == 200 and made == {"result": "started"}
    ended = events.wait(lambda event: event.get("type") == "turn_end", after=before, what="turn_end")
    assert ended["status"] == "replied", ended
    events.wait(lambda event: event.get("type") == "idle", after=before, what="idle")
    return ended


def sse_read(base, token, path, *, headers=None, stop=None, timeout=3.0):
    request = urllib.request.Request(base + path, headers={"Authorization": f"Bearer {token}", **(headers or {})})
    events = []
    response = urllib.request.urlopen(request, timeout=timeout)
    try:
        while True:
            try:
                raw = response.readline()
            except (OSError, TimeoutError):
                break
            if not raw:
                break
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))
                if stop is not None and stop(events):
                    break
            elif stop is not None and stop(events):
                break
    finally:
        with suppress(OSError):
            response.close()
    return events


def workbench_get(client, route, sid, **params):
    query = "&".join(f"{key}={urllib.parse.quote(str(value))}" for key, value in {"session": sid, **params}.items())
    return client.request(f"/api/workbench/{route}?{query}")


def workbench_post(client, route, sid, **data):
    return client.request(f"/api/workbench/{route}", {"session": sid, **data})


def run_git(root, *args):
    result = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgsign=false", *args], cwd=root, capture_output=True, text=True)
    assert result.returncode == 0, (args, result.stdout, result.stderr)
    return result.stdout


@pytest.fixture
def web(tmp_path):
    client = Client(tmp_path / "web")
    try:
        yield client
    finally:
        client.close()


# * Defaults, explicit opt-out and tool gating.
def test_default_background_and_disabled_parity_keep_schema_prompt_and_foreground_kill(make_agent, tmp_path):
    """Default handoff is advertised. Opting out retains the base schema, prompt and foreground kill behavior."""
    default, _ = make_agent([], name="defaults")
    assert default.cfg["bash_jobs"] == {"enabled": True, "auto_background": True}
    assert [tool["name"] for tool in default.tools] == default_tool_names()
    assert default.tools[0]["parameters"]["properties"]["background"]["type"] == "boolean"
    assert bash_jobs.prompt_note(True) in default.prompt
    agent, srv = make_agent([[say("hello")]], name="parity", **BASE_TOOL_SETTINGS)
    assert agent.cfg["bash_jobs"] == {"enabled": False, "auto_background": False}
    assert agent.tools == tool_specs(agent.user, agent.command_shell)
    assert [tool["name"] for tool in agent.tools] == ["bash", "view_image"]
    assert "background" not in agent.tools[0]["parameters"]["properties"]
    assert agent.prompt == expected_prompt(agent.h, agent.provider.image_part)
    assert agent.submit("hi") == ("replied", "hello")
    request = srv.requests[0]
    assert request["instructions"] == agent.prompt
    assert [tool.get("function", tool)["name"] for tool in request["tools"]] == ["bash", "view_image"]
    assert request["tools"][0]["strict"] is False
    assert not (agent.h / "bash_jobs").exists()

    shell = host_shell()
    work = Path(tmp_path / "kill-work")
    write_worker(work)
    agent2, srv2 = make_agent(
        [[call(tool_for(shell), 1, command=py_cmd(shell, "worker.py", "sleep", "ready", "release"),
               timeout_s=1, description="Kill a long command")], [say("killed")]],
        bash_jobs={"enabled": False}, command_shell=shell, bash_timeout_s=5,
        workdir=str(work), name="kill")
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(agent2.submit, "run long")
        pids = wait_ready(work, "ready")
        with process_handles(pids) as handles:
            assert_processes_alive(pids, handles)
            assert running.result(timeout=20) == ("replied", "killed")
            assert_processes_stopped(pids, handles)
    timed_out = journal(agent2, "tool_result")[-1]
    assert timed_out["killed"] is True and timed_out["exit_code"] != 0
    assert not (agent2.h / "bash_jobs").exists()
    assert pending_index(agent2) is None


@pytest.mark.parametrize("mode", ["env", "cli"])
@pytest.mark.parametrize("enabled", [False, True])
def test_no_tools_hides_and_rejects_bash_and_bash_jobs(tmp_path, isolated_home, monkeypatch, mode, enabled):
    """--no-tools and FREEHAND_DISABLE_TOOLS=1 hide both tools and reject calls before any launch."""
    shell = host_shell()
    work = tmp_path / "work"
    work.mkdir()
    (work / "marker.py").write_text("from pathlib import Path\nPath('marker.txt').write_text('launched')\n",
                                    encoding="utf-8")
    marker = work / "marker.txt"
    (work / "img.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    script = [[call("bash_jobs", 1, action="status", description="Disabled")],
              [call(tool_for(shell), 2, command=py_cmd(shell, "marker.py"), background=True,
                    description="Disabled")],
              [call("view_image", 3, path="img.png")],
              [say("ok")]]
    srv = FakeResponses(script)
    monkeypatch.delenv(shellenv.ENV_DISABLE_TOOLS, raising=False)
    try:
        session.save_setting("api_base", srv.url)
        session.save_setting("model", "fake")
        session.save_setting("auth", "none")
        session.save_setting("bash_jobs", {"enabled": enabled})
        session.save_setting("command_shell", shell)
        monkeypatch.chdir(work)
        if mode == "env":
            monkeypatch.setenv(shellenv.ENV_DISABLE_TOOLS, "1")
            assert cli.main(["-p", "hello"]) == 0
        else:
            assert cli.main(["--no-tools", "-p", "hello"]) == 0
    finally:
        srv.close()
    assert srv.requests[0]["tools"] == []
    assert not marker.exists()
    sessions = [entry for entry in (isolated_home / "sessions").iterdir() if entry.is_dir()]
    assert len(sessions) == 1
    h = sessions[0]
    assert not (h / "bash_jobs").exists() and not (h / ".state" / "bash-pending.json").exists()
    items = transcript(h)
    assert not [c for item in items if isinstance(item.get("content"), list) for c in item["content"]
                if c.get("type") == "input_image"]
    output = next(item["output"] for item in items if item.get("type") == "function_call_output"
                  and item.get("call_id") == "call_view_image_3")
    assert output.startswith("view_image:")

    monkeypatch.setenv(shellenv.ENV_DISABLE_TOOLS, "1")
    agent = Agent(h)
    agent.log_to_stderr = False
    agent.start()
    try:
        assert agent.tools == []
        started = agent.tool_bash({"command": f"echo launched > {marker}", "background": True,
                                   "description": "Disabled"}, 1)
        assert started and not started.startswith("{") and not marker.exists()
        with pytest.raises(ValueError):
            agent.bash_jobs.tool({"action": "status"})
        assert not (h / "bash_jobs").exists() and not (h / ".state" / "bash-pending.json").exists()
    finally:
        agent.cancel()


def test_settings_validation_and_load_config_fallback(tmp_path, isolated_home, monkeypatch):
    """Invalid bash_jobs values fail validation and never replace valid settings; home settings are inherited."""
    for invalid in ({"enabled": "yes"}, {"unknown": True}, [], {"auto_background": 1}, None):
        with pytest.raises(ValueError):
            bash_jobs.settings(invalid)
    assert bash_jobs.settings({}) == {"enabled": True, "auto_background": True}
    assert bash_jobs.settings({"enabled": False, "auto_background": False}) == {
        "enabled": False, "auto_background": False}
    assert bash_jobs.settings({"enabled": True, "auto_background": True}) == {"enabled": True, "auto_background": True}

    for invalid in ({"enabled": "yes"}, {"enabled": True, "unknown": True}, [], {"auto_background": 1}):
        isolated_home.mkdir(parents=True, exist_ok=True)
        (isolated_home / "config.json").write_text(json.dumps({"bash_jobs": invalid}), encoding="utf-8")
        with pytest.raises(session.SettingsError):
            session.read_settings()
    (isolated_home / "config.json").unlink()

    srv = FakeResponses([[say("ok")], [say("inherited")], [say("still")]])
    try:
        h = make_session(tmp_path / "session", srv.url, auth="none", status_line=False,
                         bash_jobs={"enabled": True, "auto_background": False})
        agent = Agent(h)
        agent.log_to_stderr = False
        agent.start()
        try:
            assert agent.cfg["bash_jobs"] == {"enabled": True, "auto_background": False}
            assert "bash_jobs" in [tool["name"] for tool in agent.tools]
            data = json.loads((h / "config.json").read_text(encoding="utf-8"))
            data["bash_jobs"] = {"enabled": "yes"}
            (h / "config.json").write_text(json.dumps(data), encoding="utf-8")
            agent.load_config()
            assert agent.cfg["bash_jobs"] == {"enabled": True, "auto_background": False}
            assert any("bash_jobs" in note for note in agent.notes)
            assert "bash_jobs" in [tool["name"] for tool in agent.tools]
            assert agent.submit("check") == ("replied", "ok")
        finally:
            agent.cancel()
        assert "bash_jobs" in [tool["name"] for tool in srv.requests[0]["tools"]]

        # * A session without a local bash_jobs block inherits the home settings and refreshes between turns.
        home = {"api_base": srv.url, "model": "fake", "auth": "none", "status_line": False,
                "bash_jobs": {"enabled": True, "auto_background": True}}
        session.write_settings(home)
        work = tmp_path / "inherit"
        work.mkdir()
        directory = session.create(work, interactive=True, overrides={"status_line": False})
        config = json.loads((directory / "config.json").read_text(encoding="utf-8"))
        assert "bash_jobs" not in config
        inherited = Agent(directory)
        inherited.log_to_stderr = False
        inherited.start()
        try:
            assert inherited.cfg["bash_jobs"] == {"enabled": True, "auto_background": True}
            assert "bash_jobs" in [tool["name"] for tool in inherited.tools]
            assert inherited.submit("hello") == ("replied", "inherited")
            request = srv.requests[1]
            assert "bash_jobs" in [tool.get("function", tool)["name"] for tool in request["tools"]]
            schema = next(tool.get("function", tool) for tool in request["tools"] if tool.get("function", tool)
                          ["name"] == tool_for(inherited.command_shell))
            assert schema["parameters"]["properties"]["background"]["type"] == "boolean"
        finally:
            inherited.cancel()
    finally:
        srv.close()


# * ---- background launch, layout, bounded tail --------------------------------------------------------------- #
def test_background_shell_launch_between_turns_and_single_delivery(shell, make_agent, tmp_path):
    """background=true returns a receipt, keeps the job alive across turns, and delivers its result once."""
    tool = tool_for(shell)
    work = tmp_path / "s" / "work"
    write_worker(work)
    hold = py_cmd(shell, "worker.py", "hold", "ready.txt", "release.txt", "bg-start")
    agent, srv = make_agent([[call(tool, 1, command=hold, background=True, timeout_s=1,
                                   description="Background hold")], [say("started")], [say("seen")]],
                            bash_jobs={"enabled": True}, command_shell=shell, bash_timeout_s=10)
    assert agent.submit("start a job") == ("replied", "started")
    receipt = json.loads(request_output(agent, f"call_{tool}_1"))
    assert receipt["status"] == "running_in_background"
    assert receipt["tool"] == tool and JOB_ID.fullmatch(receipt["job_id"])
    job_id = receipt["job_id"]
    directory = agent.h / "bash_jobs" / job_id
    assert Path(receipt["output_log"]) == directory / "output.log"
    assert Path(receipt["output_log"]).is_file()
    assert isinstance(receipt["duration_s"], (int, float)) and receipt["duration_s"] >= 0
    assert isinstance(receipt["tail"], str) and isinstance(receipt["truncated"], bool)
    assert sorted(path.name for path in directory.iterdir()) == ["meta.json", "output.log"]
    assert agent.has_background_jobs()

    pids = wait_ready(work, "ready.txt")
    with process_handles(pids) as handles:
        assert_processes_alive(pids, handles)
        meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
        assert meta["state"] == "running" and meta["pid"] > 0
        assert meta["job_id"] == job_id and meta["session_id"] == agent.meta["session_id"]
        wait_until(lambda: time.time() - meta["started_at"] > 1.15, 5.0, "job to outlive timeout_s")
        assert json.loads((directory / "meta.json").read_text(encoding="utf-8"))["state"] == "running"
        other = Agent(agent.h)
        other.log_to_stderr = False
        other.start()
        try:
            with pytest.raises(SessionBusy):
                other.submit("blocked while the job holds the lease")
        finally:
            other.cancel()
        assert len(srv.requests) == 2
        tail = agent.bash_jobs.tail(job_id)
        assert "bg-start" in tail["tail"] and "worker-error" in tail["tail"]
        assert not tail["tail"].startswith("$ ")
        release_job(work)
        wait_terminal(agent, job_id)
        assert_processes_stopped(pids, handles)

    assert len(srv.requests) == 2, "job completion must not start a model call"
    assert agent.submit("next") == ("replied", "seen")
    assert len(srv.requests) == 3
    note_texts = request_note_texts(srv.requests[2])
    assert len(note_texts) == 1
    rows = request_notes(srv.requests[2])
    assert [row["job_id"] for row in rows] == [job_id]
    assert rows[0]["status"] == "ok" and rows[0]["exit_code"] == 0 and rows[0]["tool"] == tool
    assert "finished" in rows[0]["tail"] and "worker-error" in rows[0]["tail"]
    assert pending_index(agent)["pending"] == {}


def test_tail_is_bounded_utf8_safe_and_does_not_collect(make_agent, tmp_path):
    """tail returns only a validated suffix within line/byte bounds and never acknowledges results."""
    shell = clean_shell()
    work = tmp_path / "s" / "work"
    emit_worker(work)
    agent, _ = make_agent([[say("unused")]], bash_jobs={"enabled": True}, command_shell=shell)
    first = json.loads(agent.tool_bash({"command": py_cmd(shell, "emit.py", "lines"), "background": True,
                                        "description": "Many lines"}, 1))["job_id"]
    second = json.loads(agent.tool_bash({"command": py_cmd(shell, "emit.py", "huge"), "background": True,
                                         "description": "Huge line"}, 2))["job_id"]
    third = json.loads(agent.tool_bash({"command": py_cmd(shell, "emit.py", "long"), "background": True,
                                        "description": "Long line"}, 3))["job_id"]
    for job_id in (first, second, third):
        wait_terminal(agent, job_id)
    pending = pending_index(agent)
    assert {first, second, third} <= set(pending["pending"])

    tail = agent.bash_jobs.tail(first, tail_lines=3)
    assert tail["tail"] == "line58\nline59\nline60\n" and tail["truncated"] is True
    assert tail["bytes_written"] == (agent.h / "bash_jobs" / first / "output.log").stat().st_size
    assert not tail["tail"].startswith("$ ")
    tool_tail = json.loads(agent.bash_jobs.tool({"action": "tail", "job_ids": [first], "tail_lines": 2}))
    assert tool_tail["status"] == "ok" and tool_tail["job_status"] == "ok"
    assert tool_tail["tail"] == "line59\nline60\n" and tool_tail["truncated"] is True

    wide = agent.bash_jobs.tail(second, tail_lines=80, max_bytes=16384)
    encoded = wide["tail"].encode("utf-8")
    assert 0 < len(encoded) <= 16384 and wide["truncated"] is True
    assert encoded.endswith(b"\n") and "\ufffd" not in wide["tail"]
    assert set(wide["tail"].rstrip("\n")) == {"é"} and len(wide["tail"]) > 8000
    tiny = agent.bash_jobs.tail(second, tail_lines=80, max_bytes=64)
    tiny_bytes = tiny["tail"].encode("utf-8")
    assert 0 < len(tiny_bytes) <= 64 and "\ufffd" not in tiny["tail"] and tiny["truncated"] is True
    assert set(tiny["tail"].rstrip("\n")) == {"é"}

    long_tail = agent.bash_jobs.tail(third, tail_lines=80, max_bytes=10)
    assert long_tail["tail"] == "z" * 10 and long_tail["truncated"] is True
    assert {first, second, third} <= set(pending_index(agent)["pending"]), "tail must not collect results"


def test_tail_respects_tool_output_max_chars(make_agent, tmp_path):
    """The configured tool_output_max_chars caps returned tails even when more output exists."""
    shell = clean_shell()
    work = tmp_path / "s" / "work"
    emit_worker(work)
    agent, _ = make_agent([[say("unused")]], bash_jobs={"enabled": True}, command_shell=shell,
                          tool_output_max_chars=120)
    job_id = json.loads(agent.tool_bash({"command": py_cmd(shell, "emit.py", "lines"), "background": True,
                                         "description": "Many lines"}, 1))["job_id"]
    wait_terminal(agent, job_id)
    tail = agent.bash_jobs.tail(job_id)
    assert 0 < len(tail["tail"].encode("utf-8")) <= 120 and tail["truncated"] is True
    assert "\ufffd" not in tail["tail"]
    tool_tail = json.loads(agent.bash_jobs.tool({"action": "tail", "job_ids": [job_id]}))
    assert len(tool_tail["tail"].encode("utf-8")) <= 120 and tool_tail["job_id"] == job_id


@pytest.mark.parametrize(("name", "args", "arg_name"), [
    ("bash_jobs", {}, "action"),
    ("bash_jobs", {"action": "wait", "wait_for": "next"}, "wait_for"),
    ("bash_jobs", {"action": "tail", "job_ids": []}, "job_ids"),
    ("bash_jobs", {"action": "tail", "job_ids": ["bjob_" + "0" * 32, "bjob_" + "1" * 32]}, "tail"),
    ("bash_jobs", {"action": "tail", "job_ids": ["bjob_short"]}, "job_ids"),
    ("bash_jobs", {"action": "status", "timeout_s": 1}, "timeout_s"),
    ("bash_jobs", {"action": "status", "path": "/etc/passwd"}, None),
    ("bash_jobs", {"action": "wait", "timeout_s": True}, "timeout_s"),
    ("bash_jobs", {"action": "wait", "idle_timeout_s": 0}, "idle_timeout_s"),
    ("bash_jobs", {"action": "status", "tail_lines": 501}, "tail_lines"),
    ("command", {"background": "yes"}, "background"),
], ids=["missing-action", "bad-wait-for", "empty-ids", "tail-too-many", "bad-id", "wait-arg-on-status",
        "unexpected-arg", "bool-timeout", "zero-idle", "too-many-lines", "non-bool-background"])
def test_invalid_tool_arguments_fail_before_launch(tmp_path, make_agent, name, args, arg_name):
    """Malformed streamed tool arguments are rejected before any process launch or job artifact."""
    shell = host_shell()
    tool = tool_for(shell)
    work = tmp_path / "s" / "work"
    work.mkdir(parents=True)
    (work / "marker.py").write_text("from pathlib import Path\nPath('marker.txt').write_text('x')\n",
                                    encoding="utf-8")
    if name == "bash_jobs":
        script = [[call("bash_jobs", 1, **args)], [say("ok")]]
        expected_name = "bash_jobs"
    else:
        full_args = {**args, "command": py_cmd(shell, "marker.py"), "description": "Bad arguments"}
        script = [[call(tool, 1, **full_args)], [say("ok")]]
        expected_name = tool
    agent, srv = make_agent(script, bash_jobs={"enabled": True}, command_shell=shell)
    assert agent.submit("try invalid")[0] == "replied"
    output = request_output(agent, f"call_{expected_name}_1")
    assert not (work / "marker.txt").exists()
    assert not (agent.h / "bash_jobs").exists() or not any((agent.h / "bash_jobs").iterdir())
    errors = journal(agent, "tool_error")
    if expected_name == tool:
        assert errors and errors[0]["tool"] == tool and arg_name in errors[0]["error"]
        assert arg_name in output
    else:
        error, = errors
        assert error["tool"] == expected_name and error["call_id"] == f"call_{expected_name}_1"
        assert error["error_kind"] == "invalid_args"
        result = json.loads(output)
        assert result["status"] == "error" and result["reason"].strip()
        if arg_name is not None:
            assert arg_name in result["reason"]


def test_unknown_and_foreign_job_ids_are_rejected(tmp_path, make_agent):
    """Unknown IDs, path-like IDs and another session's job ID are rejected without side effects."""
    shell = host_shell()
    for name in ("first", "second"):
        (tmp_path / name / "work").mkdir(parents=True)
    agent, _ = make_agent([[say("unused")]], bash_jobs={"enabled": True}, command_shell=shell,
                          name="first")
    other, _ = make_agent([[say("unused")]], bash_jobs={"enabled": True}, command_shell=shell,
                          name="second")
    unknown = "bjob_" + "f" * 32
    for args in ({"action": "status", "job_ids": [unknown]}, {"action": "tail", "job_ids": [unknown]},
                 {"action": "wait", "job_ids": [unknown], "timeout_s": 0},
                 {"action": "cancel", "job_ids": [unknown]}):
        with pytest.raises(ValueError):
            agent.bash_jobs.tool(args)
    for bad in ("bjob_short", "../" + unknown, unknown + "/../x", ""):
        with pytest.raises(ValueError):
            agent.bash_jobs.tail(bad)
        with pytest.raises(ValueError):
            agent.bash_jobs.tool({"action": "status", "job_ids": [bad]})

    foreign = json.loads(other.tool_bash({"command": echo_pair(shell, "foreign-marker", "foreign-err"),
                                          "background": True, "description": "Foreign job"}, 1))["job_id"]
    wait_terminal(other, foreign)
    for operation in (lambda: agent.bash_jobs.tail(foreign),
                      lambda: agent.bash_jobs.tool({"action": "status", "job_ids": [foreign]}),
                      lambda: agent.bash_jobs.cancel([foreign])):
        with pytest.raises(ValueError):
            operation()

    model_agent, srv = make_agent([[call("bash_jobs", 1, action="tail", job_ids=[unknown])], [say("ok")]],
                                  bash_jobs={"enabled": True}, command_shell=shell, name="third")
    assert model_agent.submit("try unknown") == ("replied", "ok")
    result = json.loads(request_output(model_agent, "call_bash_jobs_1"))
    assert result["status"] == "error" and isinstance(result["reason"], str) and result["reason"].strip()
    assert not (model_agent.h / "bash_jobs").exists()


def test_status_and_wait_any_all_do_not_redeliver(tmp_path, make_agent):
    """status inspects, wait(any|all) collects, timeouts leave jobs alive, and delivered results never repeat."""
    shell = host_shell()
    tool = tool_for(shell)
    work = tmp_path / "s" / "work"
    write_worker(work)
    first_command = py_cmd(shell, "worker.py", "hold", "ready1.txt", "release1.txt", "one-start")
    second_command = py_cmd(shell, "worker.py", "hold", "ready2.txt", "release2.txt", "two-start")
    agent, srv = make_agent([[call(tool, 1, command=first_command, background=True, description="First"),
                              call(tool, 2, command=second_command, background=True, description="Second")],
                             [say("started")]],
                            bash_jobs={"enabled": True}, command_shell=shell)
    assert agent.submit("launch two") == ("replied", "started")
    first = json.loads(request_output(agent, f"call_{tool}_1"))["job_id"]
    second = json.loads(request_output(agent, f"call_{tool}_2"))["job_id"]
    assert first != second
    wait_ready(work, "ready1.txt")
    wait_ready(work, "ready2.txt")
    index = pending_index(agent)
    assert first in index["active"] and second in index["active"]

    srv.script.extend([
        [call("bash_jobs", 5, action="wait", job_ids=[first, second], wait_for="any", timeout_s=10),
         call("bash_jobs", 6, action="status")],
        [say("any done")],
        [call("bash_jobs", 7, action="status"),
         call("bash_jobs", 8, action="wait", wait_for="all", timeout_s=1)],
        [say("inspected")],
        [call("bash_jobs", 9, action="tail", job_ids=[second], tail_lines=5)],
        [say("tailed")],
        [say("later")],
    ])
    gated = threading.Event()

    def observe(kind, data):
        if kind == "tool_start" and data.get("call_id") == "call_bash_jobs_5":
            gated.set()

    agent.observer = observe
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(agent.submit, "wait any")
        assert gated.wait(15), "the wait tool did not start"
        release_job(work, "release1.txt")
        assert running.result(timeout=20) == ("replied", "any done")
    agent.observer = None
    any_wait = json.loads(request_output(agent, "call_bash_jobs_5"))
    assert any_wait["status"] == "ok"
    entry, = any_wait["completed"]
    assert entry["job_id"] == first and entry["status"] == "ok" and "finished" in entry["tail"]
    assert [row["job_id"] for row in any_wait["running"]] == [second]
    status = json.loads(request_output(agent, "call_bash_jobs_6"))
    assert status["status"] == "ok" and status["completed"] == []
    assert [row["job_id"] for row in status["running"]] == [second]
    mixed = json.loads(agent.bash_jobs.tool({"action": "wait", "job_ids": [first, second],
                                             "wait_for": "any", "timeout_s": 0}))
    assert mixed["status"] == "timed_out" and mixed["completed"] == []
    assert [row["job_id"] for row in mixed["running"]] == [second]
    index = pending_index(agent)
    assert first not in index["pending"] and second in index["active"]
    assert first not in index.get("receipts", {})
    assert request_notes(srv.requests[3]) == [], "wait-collected results must not appear as notes"

    assert agent.submit("inspect") == ("replied", "inspected")
    status = json.loads(request_output(agent, "call_bash_jobs_7"))
    assert status["completed"] == [] and [row["job_id"] for row in status["running"]] == [second]
    waiting = json.loads(request_output(agent, "call_bash_jobs_8"))
    assert waiting["status"] == "timed_out" and waiting["reason"] == "timeout"
    assert waiting["completed"] == [] and [row["job_id"] for row in waiting["running"]] == [second]
    assert second in pending_index(agent)["active"]

    assert agent.submit("tail it") == ("replied", "tailed")
    tail = json.loads(request_output(agent, "call_bash_jobs_9"))
    assert tail["status"] == "ok" and tail["job_status"] == "running"
    assert "two-start" in tail["tail"] and "worker-error" in tail["tail"]
    assert not tail["tail"].startswith("$ ")
    assert second in pending_index(agent)["active"], "tail does not acknowledge results"

    release_job(work, "release2.txt")
    wait_terminal(agent, second)
    waited = json.loads(agent.bash_jobs.tool({"action": "wait", "job_ids": [second], "timeout_s": 10}))
    entry, = waited["completed"]
    assert entry["job_id"] == second and entry["status"] == "ok" and "finished" in entry["tail"]
    assert pending_index(agent)["pending"] == {}

    assert agent.submit("later") == ("replied", "later")
    assert request_note_texts(srv.requests[8]) == [], "collected results must not repeat as notes"


def test_cancel_kills_process_tree_and_cleans_temp_resources(shell, make_agent, tmp_path, monkeypatch):
    """Cancelling through bash_jobs kills leader and child, cleans shell temp scripts, and is not redelivered."""
    tool = tool_for(shell)
    work = tmp_path / "s" / "work"
    write_worker(work)
    temp_root = tmp_path / "shell-temp"
    temp_root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp_root))
    command = py_cmd(shell, "worker.py", "tree", "ready.txt", "release.txt")
    agent, srv = make_agent([[call(tool, 1, command=command, background=True, description="Tree job")],
                             [say("started")]],
                            bash_jobs={"enabled": True}, command_shell=shell)
    assert agent.submit("launch tree") == ("replied", "started")
    job_id = json.loads(request_output(agent, f"call_{tool}_1"))["job_id"]
    pids = wait_ready(work, "ready.txt")
    srv.script.extend([[call("bash_jobs", 2, action="cancel", job_ids=[job_id])], [say("cancelled")],
                       [say("after cancel")]])
    with process_handles(pids) as handles:
        assert_processes_alive(pids, handles)
        assert agent.submit("cancel it") == ("replied", "cancelled")
        assert_processes_stopped(pids, handles)
    result = json.loads(request_output(agent, "call_bash_jobs_2"))
    assert result["status"] == "ok" and result["running"] == [] and result["completed"] == []
    entry, = result["cancelled"]
    assert entry["job_id"] == job_id and entry["status"] == "cancelled" and entry["exit_code"] != 0
    terminal = wait_terminal(agent, job_id)
    assert terminal["status"] == "cancelled" and terminal["reason"] == "cancelled"
    assert pending_index(agent)["pending"] == {} and pending_index(agent)["active"] == {}
    assert not list(temp_root.iterdir()), "shell temp scripts must be removed after cancellation"

    assert agent.submit("after cancel") == ("replied", "after cancel")
    assert request_note_texts(srv.requests[4]) == [], "cancelled results collected by the tool must not repeat"
    again = json.loads(agent.bash_jobs.tool({"action": "cancel", "job_ids": [job_id]}))
    assert again["status"] == "ok" and again["cancelled"] == [] and again["completed"] == []
    assert pending_index(agent)["pending"] == {}


def test_cancel_of_already_exited_job_preserves_natural_result(tmp_path, make_agent):
    """Cancelling a command that already exited normally returns the natural result exactly once."""
    shell = host_shell()
    (tmp_path / "s" / "work").mkdir(parents=True)
    agent, _ = make_agent([[say("unused")]], bash_jobs={"enabled": True}, command_shell=shell)
    command = echo_pair(shell, "natural-exit", "natural-err")
    job_id = json.loads(agent.tool_bash({"command": command, "background": True,
                                         "description": "Short job"}, 1))["job_id"]
    terminal = wait_terminal(agent, job_id)
    assert terminal["status"] == "ok" and terminal["exit_code"] == 0
    status = json.loads(agent.bash_jobs.tool({"action": "status"}))
    assert status["status"] == "ok" and status["running"] == []
    entry, = status["completed"]
    assert entry["job_id"] == job_id and entry["status"] == "ok" and "natural-exit" in entry["tail"]
    assert job_id in pending_index(agent)["pending"], "status must not acknowledge completed results"
    cancelled = json.loads(agent.bash_jobs.tool({"action": "cancel", "job_ids": [job_id]}))
    assert cancelled["status"] == "ok" and cancelled["cancelled"] == []
    entry, = cancelled["completed"]
    assert entry["job_id"] == job_id and entry["status"] == "ok" and "natural-exit" in entry["tail"]
    assert pending_index(agent)["pending"] == {}


def test_wait_timeouts_leave_process_alive_and_idle_resets_on_output(tmp_path, make_agent):
    """Total and idle wait timeouts never kill commands; output bytes reset the idle timer."""
    shell = host_shell()
    work = tmp_path / "s" / "work"
    write_worker(work)
    agent, _ = make_agent([[say("unused")]], bash_jobs={"enabled": True}, command_shell=shell)
    hold = py_cmd(shell, "worker.py", "hold", "ready.txt", "release.txt", "silent-start")
    job_id = json.loads(agent.tool_bash({"command": hold, "background": True,
                                         "description": "Silent job"}, 1))["job_id"]
    pids = wait_ready(work, "ready.txt")
    meta_path = agent.h / "bash_jobs" / job_id / "meta.json"
    with process_handles(pids) as handles:
        poll = json.loads(agent.bash_jobs.tool({"action": "wait", "job_ids": [job_id], "timeout_s": 0}))
        assert poll["status"] == "timed_out" and poll["reason"] == "timeout"
        assert poll["completed"] == [] and [row["job_id"] for row in poll["running"]] == [job_id]

        idle = json.loads(agent.bash_jobs.tool({"action": "wait", "job_ids": [job_id],
                                                "timeout_s": 10, "idle_timeout_s": 1}))
        assert idle["status"] == "timed_out" and idle["reason"] == "idle_timeout"
        assert idle["completed"] == [] and [row["job_id"] for row in idle["running"]] == [job_id]
        assert json.loads(meta_path.read_text(encoding="utf-8"))["state"] == "running"
        assert_processes_alive(pids, handles)

        total = json.loads(agent.bash_jobs.tool({"action": "wait", "job_ids": [job_id], "timeout_s": 1}))
        assert total["status"] == "timed_out" and total["reason"] == "timeout"
        assert [row["job_id"] for row in total["running"]] == [job_id]
        assert json.loads(meta_path.read_text(encoding="utf-8"))["state"] == "running"
        assert_processes_alive(pids, handles)

        release_job(work)
        done = json.loads(agent.bash_jobs.tool({"action": "wait", "job_ids": [job_id], "timeout_s": 10}))
        entry, = done["completed"]
        assert entry["job_id"] == job_id and entry["status"] == "ok" and "finished" in entry["tail"]
        wait_terminal(agent, job_id)
        assert_processes_stopped(pids, handles)

    tick = py_cmd(shell, "worker.py", "tick", "tick-ready.txt", "tick-release.txt")
    tick_id = json.loads(agent.tool_bash({"command": tick, "background": True,
                                          "description": "Ticking job"}, 2))["job_id"]
    started_at = time.monotonic()
    result = json.loads(agent.bash_jobs.tool({"action": "wait", "job_ids": [tick_id],
                                              "timeout_s": 15, "idle_timeout_s": 1}))
    elapsed = time.monotonic() - started_at
    assert result["status"] == "ok", result
    entry, = result["completed"]
    assert entry["job_id"] == tick_id and entry["status"] == "ok"
    assert "tick" in entry["tail"] and "finished" in entry["tail"]
    assert elapsed >= 2.0, ("periodic output must keep a job alive past idle_timeout_s", elapsed)


def test_auto_background_handoff_and_natural_foreground_path(shell, make_agent, tmp_path):
    """auto_background hands a timed-out command to a job; a short foreground command keeps the standard path."""
    tool = tool_for(shell)
    work = tmp_path / "s" / "work"
    write_worker(work)
    hold = py_cmd(shell, "worker.py", "hold", "ready.txt", "release.txt", "handoff")
    agent, srv = make_agent([[call(tool, 1, command=hold, description="Long foreground", timeout_s=1)],
                             [say("handed off")]],
                            bash_jobs={"enabled": True, "auto_background": True},
                            command_shell=shell, bash_timeout_s=10)
    assert agent.submit("run long") == ("replied", "handed off")
    receipt = json.loads(request_output(agent, f"call_{tool}_1"))
    assert receipt["status"] == "running_in_background" and receipt["tool"] == tool
    assert JOB_ID.fullmatch(receipt["job_id"])
    job_id = receipt["job_id"]
    output_log = agent.h / "bash_jobs" / job_id / "output.log"
    assert Path(receipt["output_log"]) == output_log and output_log.is_file()
    assert isinstance(receipt["duration_s"], (int, float)) and receipt["duration_s"] >= 0
    assert isinstance(receipt["tail"], str) and isinstance(receipt["truncated"], bool)
    text = output_log.read_text(encoding="utf-8", errors="replace")
    assert text.startswith(f"$ {hold}\n") and "handoff" in text and "worker-error" in text
    pids = wait_ready(work, "ready.txt")
    with process_handles(pids) as handles:
        assert_processes_alive(pids, handles)
        release_job(work)
        wait_terminal(agent, job_id)
        assert_processes_stopped(pids, handles)
    terminal = json.loads((agent.h / "bash_jobs" / job_id / "meta.json").read_text(encoding="utf-8"))
    assert terminal["state"] == "terminal" and terminal["status"] == "ok" and terminal["exit_code"] == 0
    assert "finished" in terminal["tail"]
    collected = json.loads(agent.bash_jobs.tool({"action": "wait", "job_ids": [job_id], "timeout_s": 10}))
    entry, = collected["completed"]
    assert entry["job_id"] == job_id and entry["status"] == "ok"
    assert pending_index(agent)["pending"] == {}

    short = echo_pair(shell, "natural-out", "natural-err")
    job_dirs_before = {path.name for path in (agent.h / "bash_jobs").glob("bjob_*")}
    srv.script.extend([[call(tool, 2, command=short, description="Short foreground", timeout_s=10)],
                       [say("short done")]])
    assert agent.submit("short command") == ("replied", "short done")
    output = request_output(agent, f"call_{tool}_2")
    assert "natural-out" in output and "natural-err" in output and "[exit 0" in output
    foreground = journal(agent, "tool_result")[-1]
    output_path = Path(foreground["output"])
    assert output_path.parent == agent.out_dir and output_path.is_file()
    assert "natural-out" in output_path.read_text(encoding="utf-8") and "natural-err" in output_path.read_text(
        encoding="utf-8")
    assert {path.name for path in (agent.h / "bash_jobs").glob("bjob_*")} == job_dirs_before
    index = pending_index(agent)
    assert index is None or (index["pending"] == {} and index["active"] == {})
    assert not agent.has_background_jobs()
    assert not agent.session_in_use_elsewhere()

    other = Agent(agent.h)
    other.log_to_stderr = False
    other.start()
    srv.script.append([say("other ok")])
    try:
        assert other.submit("after settle") == ("replied", "other ok")
    finally:
        other.cancel()


def test_auto_background_false_foreground_timeout_kills_tree(tmp_path, make_agent):
    """With enabled but auto_background=false a foreground timeout still kills the whole process tree."""
    shell = host_shell()
    work = tmp_path / "s" / "work"
    write_worker(work)
    command = py_cmd(shell, "worker.py", "tree", "ready.txt", "release.txt")
    agent, _ = make_agent([[call(tool_for(shell), 1, command=command, timeout_s=1,
                                  description="Time out a tree")], [say("killed")]],
                          bash_jobs={"enabled": True, "auto_background": False}, command_shell=shell, bash_timeout_s=10)
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(agent.submit, "run a tree")
        pids = wait_ready(work)
        with process_handles(pids) as handles:
            assert running.result(timeout=20) == ("replied", "killed")
            assert_processes_stopped(pids, handles)
    timed_out = journal(agent, "tool_result")[-1]
    assert timed_out["killed"] is True and timed_out["exit_code"] != 0
    assert not (agent.h / "bash_jobs").exists()
    assert pending_index(agent) is None
    assert agent.meta["bash_calls"] == 1


def test_restart_delivers_completed_uncollected_job_once(tmp_path, make_agent):
    """A completed uncollected job is delivered once on the next model step after restart and never repeats."""
    shell = host_shell()
    tool = tool_for(shell)
    work = tmp_path / "s" / "work"
    write_worker(work)
    hold = py_cmd(shell, "worker.py", "hold", "ready.txt", "release.txt", "restart-marker")
    agent, srv = make_agent([[call(tool, 1, command=hold, background=True, description="Restart job")],
                             [say("started")], [say("resumed seen")], [say("again")]],
                            bash_jobs={"enabled": True}, command_shell=shell)
    assert agent.submit("launch") == ("replied", "started")
    job_id = json.loads(request_output(agent, f"call_{tool}_1"))["job_id"]
    wait_ready(work, "ready.txt")
    release_job(work)
    wait_terminal(agent, job_id)
    assert len(srv.requests) == 2
    assert job_id in pending_index(agent)["pending"]
    agent.cancel()

    reopened = Agent(agent.h)
    reopened.log_to_stderr = False
    assert reopened.start() is True
    try:
        assert reopened.submit("after restart") == ("replied", "resumed seen")
        assert len(srv.requests) == 3
        texts = request_note_texts(srv.requests[2])
        assert len(texts) == 1
        rows = request_notes(srv.requests[2])
        assert [row["job_id"] for row in rows] == [job_id]
        assert rows[0]["status"] == "ok" and rows[0]["exit_code"] == 0
        assert "restart-marker" in rows[0]["tail"] and "finished" in rows[0]["tail"]
        assert pending_index(reopened)["pending"] == {}
        assert reopened.submit("again") == ("replied", "again")
        assert len(request_note_texts(srv.requests[3])) == 1
        assert len([row for row in request_notes(srv.requests[3]) if row["job_id"] == job_id]) == 1
    finally:
        reopened.cancel()


def test_saved_receipt_retired_before_api_conversion(tmp_path, make_agent, monkeypatch):
    """A crash-saved receipt is retired under the lease before API conversion so the result arrives once."""
    key_env = "FH_BASH_JOBS_SWITCH_KEY"
    monkeypatch.setenv(key_env, "fixture-key")
    shell = host_shell()
    tool = tool_for(shell)
    work = tmp_path / "s" / "work"
    write_worker(work)
    hold = py_cmd(shell, "worker.py", "hold", "ready.txt", "release.txt", "switch-marker")
    chat = FakeChat([{"content": "after switch"}, {"content": "later"}])
    try:
        agent, _ = make_agent([[call(tool, 1, command=hold, background=True, description="Crash job")],
                               [say("launched")]],
                              bash_jobs={"enabled": True}, command_shell=shell,
                              provider=providers.RESPONSES)
        assert agent.submit("launch") == ("replied", "launched")
        job_id = json.loads(request_output(agent, f"call_{tool}_1"))["job_id"]
        wait_ready(work, "ready.txt")
        release_job(work)
        wait_terminal(agent, job_id)
        assert job_id in pending_index(agent)["pending"]
        assert pending_index(agent).get("receipts", {}) == {}

        ack_fired = []

        def crashing_ack(self, jobs):
            ack_fired.append(True)
            raise RuntimeError("simulated crash between receipt save and acknowledgement")

        with monkeypatch.context() as patch:
            patch.setattr(bash_jobs.Manager, "_acknowledge", crashing_ack)
            with pytest.raises(RuntimeError, match="simulated crash"):
                agent.submit("collect")
        assert ack_fired == [True], "delivery must reach the receipt acknowledgement boundary"
        index = pending_index(agent)
        assert job_id in index["pending"] and job_id in index.get("receipts", {})
        saved = [row for row in request_notes(transcript(agent.h)) if row["job_id"] == job_id]
        assert len(saved) == 1 and "switch-marker" in saved[0]["tail"]
        agent.cancel()

        reopened = Agent(agent.h)
        reopened.log_to_stderr = False
        assert reopened.start() is True
        try:
            reopened.switch_api("local-chat", providers.CHAT, api_base=chat.url,
                                api_key_env=key_env, auth="api_key")
            assert reopened.provider.name == providers.CHAT
            index = pending_index(reopened)
            assert index["pending"] == {} and not index.get("receipts", {})
            converted = transcript(reopened.h)
            assert len([row for row in request_notes(converted) if row["job_id"] == job_id]) == 1
            assert "switch-marker" in json.dumps(converted, ensure_ascii=False)
            assert reopened.submit("after switch") == ("replied", "after switch")
            assert reopened.submit("later") == ("replied", "later")
            assert len(chat.requests) == 2
            for body in chat.requests:
                rows = [row for row in request_notes(body) if row["job_id"] == job_id]
                assert len(rows) == 1 and rows[0]["status"] == "ok"
                assert "switch-marker" in rows[0]["tail"]
            assert len([row for row in request_notes(transcript(reopened.h)) if row["job_id"] == job_id]) == 1
        finally:
            reopened.cancel()
    finally:
        chat.close()


def test_compaction_retires_saved_receipt_without_duplicate_or_loss(tmp_path, make_agent, monkeypatch):
    """Compaction retires a crash-saved receipt before summarizing; the result stays once in the context."""
    shell = host_shell()
    tool = tool_for(shell)
    work = tmp_path / "s" / "work"
    write_worker(work)
    hold = py_cmd(shell, "worker.py", "hold", "ready.txt", "release.txt", "compaction-marker")
    agent, srv = make_agent([[call(tool, 1, command=hold, background=True, description="Crash job")],
                             [say("launched")]],
                            bash_jobs={"enabled": True}, command_shell=shell)
    assert agent.submit("launch " + "x" * 8000) == ("replied", "launched")
    job_id = json.loads(request_output(agent, f"call_{tool}_1"))["job_id"]
    wait_ready(work, "ready.txt")
    release_job(work)
    wait_terminal(agent, job_id)
    assert job_id in pending_index(agent)["pending"]

    def crashing_ack(self, jobs):
        raise RuntimeError("simulated crash between receipt save and acknowledgement")

    with monkeypatch.context() as patch:
        patch.setattr(bash_jobs.Manager, "_acknowledge", crashing_ack)
        with pytest.raises(RuntimeError, match="simulated crash"):
            agent.submit("collect " + "y" * 2000)
    index = pending_index(agent)
    assert job_id in index["pending"] and job_id in index.get("receipts", {})
    assert len([row for row in request_notes(transcript(agent.h)) if row["job_id"] == job_id]) == 1
    agent.cancel()

    config = json.loads((agent.h / "config.json").read_text(encoding="utf-8"))
    config["compaction"] = {"enabled": True, "threshold_tokens": 1, "keep_recent_tokens": 1}
    (agent.h / "config.json").write_text(json.dumps(config), encoding="utf-8")

    def summarize(body):
        return [say("summary keeps compaction-marker")] if "compaction-marker" in json.dumps(body) else [say("done")]

    srv.script.extend([summarize, [say("after compaction")], [say("later")]])
    reopened = Agent(agent.h)
    reopened.log_to_stderr = False
    assert reopened.start() is True
    try:
        assert reopened.submit("next message") == ("replied", "after compaction")
        assert len(srv.requests) == 4
        index = pending_index(reopened)
        assert index["pending"] == {} and not index.get("receipts", {})
        compacted = transcript(reopened.h)
        assert "compaction-marker" in json.dumps(compacted, ensure_ascii=False)
        assert [row for row in request_notes(compacted) if row["job_id"] == job_id] == []
        assert [row for row in request_notes(srv.requests[3]) if row["job_id"] == job_id] == []
        assert json.dumps(srv.requests[3]).count("compaction-marker") >= 1
        config["compaction"] = {"enabled": False}
        (reopened.h / "config.json").write_text(json.dumps(config), encoding="utf-8")
        reopened.load_config()
        assert reopened.submit("later") == ("replied", "later")
        assert [row for row in request_notes(srv.requests[4]) if row["job_id"] == job_id] == []
    finally:
        reopened.cancel()


def test_enabled_to_disabled_does_not_duplicate_delivered_result(tmp_path, make_agent):
    """Turning bash_jobs off after a result was collected keeps the result single and hides the tools."""
    shell = host_shell()
    tool = tool_for(shell)
    work = tmp_path / "s" / "work"
    write_worker(work)
    hold = py_cmd(shell, "worker.py", "hold", "ready.txt", "release.txt", "v1-marker")
    agent, srv = make_agent([[call(tool, 1, command=hold, background=True, description="V1 job")],
                             [say("launched")], [say("collected")], [say("disabled turn")],
                             [say("again")]],
                            bash_jobs={"enabled": True}, command_shell=shell)
    assert agent.submit("launch") == ("replied", "launched")
    job_id = json.loads(request_output(agent, f"call_{tool}_1"))["job_id"]
    wait_ready(work, "ready.txt")
    release_job(work)
    wait_terminal(agent, job_id)
    assert agent.submit("collect") == ("replied", "collected")
    assert len(srv.requests) == 3
    delivered = request_note_texts(srv.requests[2])
    assert len(delivered) == 1
    rows = [row for row in request_notes(srv.requests[2]) if row["job_id"] == job_id]
    assert len(rows) == 1 and rows[0]["status"] == "ok"
    assert pending_index(agent)["pending"] == {}

    config = json.loads((agent.h / "config.json").read_text(encoding="utf-8"))
    config["bash_jobs"] = {"enabled": False, "auto_background": False}
    (agent.h / "config.json").write_text(json.dumps(config), encoding="utf-8")
    assert agent.submit("disabled turn") == ("replied", "disabled turn")
    assert agent.cfg["bash_jobs"] == {"enabled": False, "auto_background": False}
    assert [tool_item.get("function", tool_item)["name"] for tool_item in srv.requests[3]["tools"]] == [
        tool, "view_image", "write_file", "edit_file", "read_file", "grep", "glob", "checkpoint", "todo",
        "session_history", "timer"]
    assert "background" not in srv.requests[3]["tools"][0]["parameters"]["properties"]
    assert len(request_note_texts(srv.requests[3])) == 1
    assert agent.submit("again") == ("replied", "again")
    assert len(request_note_texts(srv.requests[4])) == 1
    assert len([row for row in request_notes(srv.requests[4]) if row["job_id"] == job_id]) == 1
    assert pending_index(agent)["pending"] == {} and pending_index(agent).get("receipts", {}) == {}
    assert len([row for row in request_notes(transcript(agent.h)) if row["job_id"] == job_id]) == 1


def test_config_switch_with_live_job_delivers_once(tmp_path, make_agent, monkeypatch):
    """An API conversion while this Agent owns a live job keeps the job and delivers its result once."""
    key_env = "FH_BASH_JOBS_LIVE_SWITCH_KEY"
    monkeypatch.setenv(key_env, "fixture-key")
    shell = host_shell()
    tool = tool_for(shell)
    work = tmp_path / "s" / "work"
    write_worker(work)
    hold = py_cmd(shell, "worker.py", "hold", "ready.txt", "release.txt", "live-switch-marker")
    chat = FakeChat([{"content": "switched"}, {"content": "later"}])
    try:
        agent, _ = make_agent([[call(tool, 1, command=hold, background=True, description="Live job")],
                               [say("started")]],
                              bash_jobs={"enabled": True}, command_shell=shell,
                              provider=providers.RESPONSES)
        assert agent.submit("launch") == ("replied", "started")
        job_id = json.loads(request_output(agent, f"call_{tool}_1"))["job_id"]
        pids = wait_ready(work, "ready.txt")
        with process_handles(pids) as handles:
            assert_processes_alive(pids, handles)
            agent.switch_api("local-chat", providers.CHAT, api_base=chat.url,
                             api_key_env=key_env, auth="api_key")
            assert agent.provider.name == providers.CHAT
            assert job_id in pending_index(agent)["active"]
            assert_processes_alive(pids, handles)
            release_job(work)
            wait_terminal(agent, job_id)
            assert_processes_stopped(pids, handles)
        assert agent.submit("after switch") == ("replied", "switched")
        rows = [row for row in request_notes(chat.requests[0]) if row["job_id"] == job_id]
        assert len(rows) == 1 and rows[0]["status"] == "ok"
        assert "live-switch-marker" in rows[0]["tail"] and "finished" in rows[0]["tail"]
        assert pending_index(agent)["pending"] == {}
        assert agent.submit("later") == ("replied", "later")
        assert len([row for row in request_notes(chat.requests[1]) if row["job_id"] == job_id]) == 1
        assert len([row for row in request_notes(transcript(agent.h)) if row["job_id"] == job_id]) == 1
    finally:
        chat.close()


# * ---- Web REST, SSE, leases --------------------------------------------------------------------------------- #
def test_rest_cancel_is_deferred_and_result_delivered_once(web):
    """REST cancel stops the tree without acknowledging delivery; the next model step receives it once."""
    shell = host_shell()
    tool = tool_for(shell)
    work = Path(web.hub.cwd)
    write_worker(work)
    hold = py_cmd(shell, "worker.py", "hold", "ready.txt", "release.txt", "rest-cancel")
    srv = FakeResponses([[call(tool, 1, command=hold, background=True, description="REST cancel job")],
                         [say("started")], [say("after cancel")], [say("later")]])
    controller = events = None
    try:
        configure_web(srv)
        session.set_trust(work, True)
        sid = web.request("/api/sessions", {})[1]["id"]
        controller = web.hub.controller(sid)
        events = Events(controller)
        start_web_turn(events, web, sid, "launch")
        job_id = json.loads(request_output(controller.agent, f"call_{tool}_1"))["job_id"]
        pids = wait_ready(work)
        with process_handles(pids) as handles:
            assert_processes_alive(pids, handles)
            status, body = web.request(f"/api/sessions/{sid}/cancel-bash-job", {"job_id": job_id})
            assert status == 200 and body == {"ok": True, "job_id": job_id}
            assert_processes_stopped(pids, handles)
        terminal = events.wait(lambda event: event.get("type") == "bash_job"
                               and event.get("job_id") == job_id and event.get("state") == "terminal",
                               what="terminal cancelled event")
        assert terminal["status"] == "cancelled" and terminal["exit_code"] != 0
        status, again = web.request(f"/api/sessions/{sid}/cancel-bash-job", {"job_id": job_id})
        assert status == 200 and again == {"ok": True, "job_id": job_id}
        assert job_id in pending_index(controller.agent)["pending"], "REST cancel leaves delivery unacknowledged"

        start_web_turn(events, web, sid, "next")
        assert len(srv.requests) == 3
        texts = request_note_texts(srv.requests[2])
        assert len(texts) == 1
        rows = request_notes(srv.requests[2])
        assert [row["job_id"] for row in rows] == [job_id]
        assert rows[0]["status"] == "cancelled" and rows[0]["exit_code"] not in (0, None)
        assert pending_index(controller.agent)["pending"] == {}

        start_web_turn(events, web, sid, "later")
        assert len(srv.requests) == 4
        assert len([row for row in request_notes(srv.requests[3]) if row["job_id"] == job_id]) == 1
        status = json.loads(controller.agent.bash_jobs.tool({"action": "status"}))
        assert status["completed"] == [] and status["running"] == [] and status["cancelled"] == []
        waited = json.loads(controller.agent.bash_jobs.tool({"action": "wait", "timeout_s": 0}))
        assert waited["completed"] == [] and waited["running"] == []
    finally:
        if events is not None and controller is not None:
            events.close(controller)
        srv.close()


def test_hub_busy_shutdown_lease_snapshot_and_sse(web, tmp_path):
    """A live Web job keeps the hub busy, refuses shutdown and foreign writers, and publishes revisions."""
    shell = host_shell()
    tool = tool_for(shell)
    work = Path(web.hub.cwd)
    write_worker(work)
    hold = py_cmd(shell, "worker.py", "hold", "ready.txt", "release.txt", "web-job")
    srv = FakeResponses([[call(tool, 1, command=hold, background=True, description="Web live job")],
                         [say("started")]])
    controller = events = second = None
    shutdown_calls = []
    try:
        configure_web(srv)
        session.set_trust(work, True)
        sid = web.request("/api/sessions", {})[1]["id"]
        controller = web.hub.controller(sid)
        events = Events(controller)
        web.hub.on_shutdown = lambda: shutdown_calls.append(True)
        start_web_turn(events, web, sid, "launch")
        job_id = json.loads(request_output(controller.agent, f"call_{tool}_1"))["job_id"]
        wait_ready(work)
        assert controller.agent.has_background_jobs() and web.hub.busy()
        status, ping = web.request("/api/ping")
        assert status == 200 and ping["busy"] is True
        status, refused = web.request("/api/shutdown", {})
        assert status == 409, (status, refused)
        assert shutdown_calls == []

        status, snapshot = web.request(f"/api/sessions/{sid}")
        assert status == 200 and isinstance(snapshot["job_seq"], int)
        entry, = snapshot["state"]["bash_jobs"]
        assert entry["job_id"] == job_id and entry["state"] == "running"
        assert entry["tool"] == tool and entry["command"] == hold
        assert not {"tail", "output_log", "log_path"} & set(entry)
        hello, = sse_read(web.base, web.hub.token, f"/api/sessions/{sid}/events",
                         stop=lambda found: bool(found))
        assert hello["type"] == "hello"
        hello_job, = hello["state"]["bash_jobs"]
        assert hello_job["job_id"] == job_id and hello_job["state"] == "running"
        assert not {"tail", "output_log", "log_path"} & set(hello_job)

        other = Agent(controller.dir)
        other.log_to_stderr = False
        other.start()
        try:
            with pytest.raises(SessionBusy):
                other.submit("cannot run while the job holds the lease")
        finally:
            other.cancel()
        assert len(srv.requests) == 2

        second = Client(tmp_path / "second-web")
        status, seen = second.request(f"/api/sessions/{sid}")
        assert status == 200 and seen["state"]["elsewhere"] is True
        external, = seen["state"]["bash_jobs"]
        assert external["job_id"] == job_id and external["external"] is True
        assert external["state"] == "running"

        release_job(work)
        terminal = events.wait(lambda event: event.get("type") == "bash_job"
                               and event.get("job_id") == job_id and event.get("state") == "terminal",
                               what="terminal bash_job event")
        assert terminal["status"] == "ok" and terminal["exit_code"] == 0
        assert terminal["revision"] > entry["revision"]
        assert not {"tail", "output_log", "log_path"} & set(terminal)
        wait_until(lambda: not web.hub.busy(), what="the hub to become idle after the job")
        status, snapshot = web.request(f"/api/sessions/{sid}")
        latest, = snapshot["state"]["bash_jobs"]
        assert latest["job_id"] == job_id and latest["state"] == "terminal" and latest["status"] == "ok"
        status, done = web.request("/api/shutdown", {})
        assert status == 200 and done == {"ok": True} and shutdown_calls == [True]
    finally:
        if events is not None and controller is not None:
            events.close(controller)
        if second is not None:
            second.close()
        srv.close()


def test_rest_tail_and_cancel_binding_validation(web, tmp_path):
    """REST tail/cancel validate session binding, job IDs, limits and authorization without side effects."""
    shell = host_shell()
    tool = tool_for(shell)
    work = Path(web.hub.cwd)
    write_worker(work)
    hold = py_cmd(shell, "worker.py", "hold", "ready.txt", "release.txt", "rest-validate")
    foreign_hold = py_cmd(shell, "worker.py", "hold", "foreign-ready.txt", "foreign-release.txt",
                          "foreign")
    srv = FakeResponses([[call(tool, 1, command=hold, background=True, description="Validation job")],
                         [say("started")]])
    controller = foreign = second = events = None
    try:
        configure_web(srv)
        session.set_trust(work, True)
        sid = web.request("/api/sessions", {})[1]["id"]
        controller = web.hub.controller(sid)
        events = Events(controller)
        start_web_turn(events, web, sid, "launch")
        job_id = json.loads(request_output(controller.agent, f"call_{tool}_1"))["job_id"]
        pids = wait_ready(work)
        tail_path = f"/api/sessions/{sid}/bash-jobs/{job_id}/tail"

        status, snapshot = web.request(f"/api/sessions/{sid}")
        ticket = snapshot["asset_ticket"]
        assert web.request(tail_path, token=False)[0] == 403
        assert web.request(f"{tail_path}?ticket={ticket}", token=False)[0] == 403
        for bad, expected in (("bjob_short", 400), ("bjob_" + "f" * 32, 404),
                              ("bjob_..%2F..%2Fsession", 400)):
            status, _ = web.request(f"/api/sessions/{sid}/bash-jobs/{bad}/tail")
            assert status == expected, (bad, status)
        for query in ("path=../session.json", "tail_lines=0", "tail_lines=501", "tail_lines=x",
                      "max_bytes=0", "max_bytes=65537", "max_bytes=x"):
            status, body = web.request(f"{tail_path}?{query}")
            assert status == 400, (query, status, body)
        for bad_sid in ("..%2F..%2Fsession", "does-not-exist"):
            status, _ = web.request(f"/api/sessions/{bad_sid}/bash-jobs/{job_id}/tail")
            assert status == 404, bad_sid

        status, tail = web.request(f"{tail_path}?tail_lines=5&max_bytes=64")
        assert status == 200 and tail["status"] == "ok" and tail["job_status"] == "running"
        assert len(tail["tail"].encode("utf-8")) <= 64 and not tail["tail"].startswith("$ ")
        assert job_id in pending_index(controller.agent)["active"], "tail must not collect the result"

        for payload, expected in (({}, 400), ({"job_id": job_id, "extra": 1}, 400), ({"job_id": "bad"}, 400),
                                  ({"job_id": 5}, 400)):
            status, _ = web.request(f"/api/sessions/{sid}/cancel-bash-job", payload)
            assert status == expected, (payload, status)
        assert web.request(f"/api/sessions/{sid}/cancel-bash-job", {"job_id": job_id},
                           token=False)[0] == 403
        assert web.request(f"/api/sessions/{sid}/cancel-bash-job?ticket={ticket}", {"job_id": job_id},
                           token=False)[0] == 403

        other_sid = web.request("/api/sessions", {})[1]["id"]
        foreign = web.hub.controller(other_sid)
        foreign_job = json.loads(foreign.agent.tool_bash({
            "command": foreign_hold, "background": True, "description": "Foreign job"}, 1))["job_id"]
        foreign_pids = wait_ready(work, "foreign-ready.txt")
        status, _ = web.request(f"/api/sessions/{sid}/bash-jobs/{foreign_job}/tail")
        assert status == 404
        status, _ = web.request(f"/api/sessions/{sid}/cancel-bash-job", {"job_id": foreign_job})
        assert status == 404
        assert json.loads((foreign.dir / "bash_jobs" / foreign_job / "meta.json").read_text(
            encoding="utf-8"))["state"] == "running"

        second = Client(tmp_path / "rest-second")
        status, refused = second.request(f"/api/sessions/{sid}/cancel-bash-job", {"job_id": job_id})
        assert status == 409, (status, refused)
        assert json.loads((controller.dir / "bash_jobs" / job_id / "meta.json").read_text(
            encoding="utf-8"))["state"] == "running"
        assert len(set(pids)) == len(pids) == 2
        assert len(set(foreign_pids)) == len(foreign_pids) == 2
        assert all(pid_alive(pid) for pid in foreign_pids)

        with process_handles(pids) as handles:
            assert_processes_alive(pids, handles)
            status, body = web.request(f"/api/sessions/{sid}/cancel-bash-job", {"job_id": job_id})
            assert status == 200 and body == {"ok": True, "job_id": job_id}
            wait_until(lambda: not controller.agent.has_background_jobs(), what="the job to settle")
            status, again = web.request(f"/api/sessions/{sid}/cancel-bash-job", {"job_id": job_id})
            assert status == 200 and again == {"ok": True, "job_id": job_id}
            if WINDOWS:
                import _winapi
                for handle in handles:
                    assert _winapi.WaitForSingleObject(handle, 0) == 0
            else:
                assert not any(pid_alive(pid) for pid in pids)
    finally:
        if events is not None and controller is not None:
            events.close(controller)
        if foreign is not None:
            foreign.agent.cancel()
        if second is not None:
            second.close()
        srv.close()


def test_sse_jobs_after_resync_last_event_id_and_reload(web, tmp_path, monkeypatch):
    """jobs_after replays bounded child revisions, resyncs on gaps/external events, and reload restores jobs."""
    monkeypatch.setattr(control, "WATCH_EVERY_S", 0.05)
    shell = host_shell()
    tool = tool_for(shell)
    work = Path(web.hub.cwd)
    write_worker(work)
    first_command = py_cmd(shell, "worker.py", "hold", "ready.txt", "release.txt", "cursor-job")
    second_command = py_cmd(shell, "worker.py", "hold", "ready2.txt", "release2.txt", "second-job")
    srv = FakeResponses([[call(tool, 1, command=first_command, background=True, description="Cursor job")],
                         [say("started")], [say("external reply")],
                         [call(tool, 2, command=second_command, background=True, description="Second job")],
                         [say("second started")]])
    controller = events = second = None
    try:
        configure_web(srv)
        session.set_trust(work, True)
        sid = web.request("/api/sessions", {})[1]["id"]
        controller = web.hub.controller(sid)
        events = Events(controller)
        start_web_turn(events, web, sid, "launch")
        job_id = json.loads(request_output(controller.agent, f"call_{tool}_1"))["job_id"]
        wait_ready(work)
        base = web.request(f"/api/sessions/{sid}")[1]["job_seq"]
        release_job(work)
        terminal = events.wait(lambda event: event.get("type") == "bash_job"
                               and event.get("job_id") == job_id and event.get("state") == "terminal",
                               what="terminal event")
        target_seq = terminal["seq"]

        hello, = sse_read(web.base, web.hub.token, f"/api/sessions/{sid}/events?jobs_after={base}",
                          stop=lambda found: bool(found))
        assert hello["type"] == "hello" and hello["resumed"] is False
        assert hello["jobs_resync"] is False, "a gap of only bash_job revisions replays safely"
        replayed = {entry["job_id"]: entry for entry in hello["bash_jobs"]}
        assert replayed[job_id]["state"] == "terminal" and replayed[job_id]["status"] == "ok"
        assert replayed[job_id]["revision"] >= terminal["revision"]
        assert not {"tail", "output_log", "log_path"} & set(replayed[job_id])
        assert all(not {"tail", "output_log", "log_path"} & set(entry)
                   for entry in hello["state"]["bash_jobs"])

        mismatch, = sse_read(web.base, web.hub.token, f"/api/sessions/{sid}/events?jobs_after=0",
                             stop=lambda found: bool(found))
        assert mismatch["type"] == "hello" and mismatch["jobs_resync"] is True
        for query in ("jobs_after=invalid", f"jobs_after={target_seq + 1000}"):
            bad, = sse_read(web.base, web.hub.token, f"/api/sessions/{sid}/events?{query}",
                            stop=lambda found: bool(found))
            assert bad["type"] == "hello" and bad["jobs_resync"] is True and bad["bash_jobs"] == []

        replayed_events = sse_read(
            web.base, web.hub.token, f"/api/sessions/{sid}/events?jobs_after=invalid",
            headers={"Last-Event-ID": str(base)},
            stop=lambda found: any(event.get("seq") == target_seq for event in found))
        first = replayed_events[0]
        assert first["type"] == "hello" and first["resumed"] is True and first["jobs_resync"] is False
        assert any(event.get("type") == "bash_job" and event.get("job_id") == job_id
                   and event.get("seq") == target_seq for event in replayed_events[1:])
        bad_last, = sse_read(web.base, web.hub.token, f"/api/sessions/{sid}/events",
                             headers={"Last-Event-ID": str(target_seq + 1000)},
                             stop=lambda found: bool(found))
        assert bad_last["type"] == "hello" and bad_last["resumed"] is False
        assert bad_last["jobs_resync"] is True

        external_agent = Agent(controller.dir)
        external_agent.log_to_stderr = False
        external_agent.start()
        try:
            before_external = web.request(f"/api/sessions/{sid}")[1]["job_seq"]
            mark = events.mark()
            assert external_agent.submit("external turn") == ("replied", "external reply")
            events.wait(lambda event: event.get("type") == "external", after=mark, what="external event")
        finally:
            external_agent.cancel()
        external_hello, = sse_read(web.base, web.hub.token,
                                   f"/api/sessions/{sid}/events?jobs_after={before_external}",
                                   stop=lambda found: bool(found))
        assert external_hello["jobs_resync"] is True

        start_web_turn(events, web, sid, "launch second")
        second_job = json.loads(request_output(controller.agent, f"call_{tool}_2"))["job_id"]
        wait_ready(work, "ready2.txt")
        second = Client(tmp_path / "sse-reload")
        status, snapshot = second.request(f"/api/sessions/{sid}")
        assert status == 200
        external = next(job for job in snapshot["state"]["bash_jobs"] if job["job_id"] == second_job)
        assert external["job_id"] == second_job and external["external"] is True
        assert external["state"] == "running"
        second_hello, = sse_read(second.base, second.hub.token, f"/api/sessions/{sid}/events",
                                 stop=lambda found: bool(found))
        hello_job = next(job for job in second_hello["state"]["bash_jobs"] if job["job_id"] == second_job)
        assert hello_job["job_id"] == second_job and hello_job["external"] is True
        release_job(work, "release2.txt")

        def reloaded_terminal():
            status, seen = second.request(f"/api/sessions/{sid}")
            return status == 200 and any(job["job_id"] == second_job and job["state"] == "terminal"
                                         and job["status"] == "ok" for job in seen["state"]["bash_jobs"])

        wait_until(reloaded_terminal, 20.0, "the new controller to restore the terminal job")
        mark = events.mark()
        status, rewound = second.request(f"/api/sessions/{sid}/rewind", {"n": 0, "what": "conversation"})
        assert status == 200 and rewound["conversation"] is True, (status, rewound)
        events.wait(lambda event: event.get("type") == "external", after=mark, what="rewind external event")
        after_rewind, = sse_read(web.base, web.hub.token, f"/api/sessions/{sid}/events",
                                 headers={"Last-Event-ID": str(target_seq)},
                                 stop=lambda found: bool(found))
        assert after_rewind["type"] == "hello" and after_rewind["resumed"] is False
        assert after_rewind["jobs_resync"] is True
        after_rewind_jobs, = sse_read(web.base, web.hub.token,
                                      f"/api/sessions/{sid}/events?jobs_after={base}",
                                      stop=lambda found: bool(found))
        assert after_rewind_jobs["jobs_resync"] is True
    finally:
        if events is not None and controller is not None:
            events.close(controller)
        if second is not None:
            second.close()
        srv.close()


# * ---- fork, branch, rewind ----------------------------------------------------------------------------------- #
def test_branch_during_live_job_detaches_branch_and_source_delivers_once(web):
    """A branch keeps historical receipts as detached and owns no pending result; the source still delivers once."""
    shell = host_shell()
    tool = tool_for(shell)
    work = Path(web.hub.cwd)
    write_worker(work)
    hold = py_cmd(shell, "worker.py", "hold", "ready.txt", "release.txt", "branch-marker")
    srv = FakeResponses([[call(tool, 1, command=hold, background=True, description="Branch job")],
                         [say("started")], [say("branch reply")], [say("source next")]])
    controller = events = branch_controller = branch_events = None
    try:
        configure_web(srv)
        session.set_trust(work, True)
        sid = web.request("/api/sessions", {})[1]["id"]
        controller = web.hub.controller(sid)
        events = Events(controller)
        start_web_turn(events, web, sid, "launch")
        job_id = json.loads(request_output(controller.agent, f"call_{tool}_1"))["job_id"]
        pids = wait_ready(work)
        status, branched = web.request(f"/api/sessions/{sid}/branch", {"n": 0})
        assert status == 200, branched
        branch_sid = branched["id"]
        branch_dir = session.sessions_dir() / branch_sid
        assert not (branch_dir / ".state" / "bash-pending.json").exists()
        assert not (branch_dir / "bash_jobs").exists()
        assert len(srv.requests) == 2, "creating a branch must not send a model request"
        status, branch_state = web.request(f"/api/sessions/{branch_sid}")
        assert status == 200 and branch_state["state"]["bash_jobs"] == []
        branch_tools = [entry for entry in branch_state["history"] if entry.get("type") == "tool"
                        and entry.get("name") == tool]
        assert len(branch_tools) == 1
        assert branch_tools[0]["bash_job"]["state"] == "terminal"
        assert branch_tools[0]["bash_job"]["status"] == "detached"
        assert all(pid_alive(pid) for pid in pids)
        record = json.loads((controller.dir / "bash_jobs" / job_id / "meta.json").read_text(
            encoding="utf-8"))
        assert record["state"] == "running"

        branch_controller = web.hub.controller(branch_sid)
        branch_events = Events(branch_controller)
        start_web_turn(branch_events, web, branch_sid, "branch next")
        assert len(srv.requests) == 3
        assert [row for row in request_notes(srv.requests[2]) if row["job_id"] == job_id] == []
        status, branch_state = web.request(f"/api/sessions/{branch_sid}")
        assert status == 200 and branch_state["state"]["bash_jobs"] == []

        release_job(work)
        terminal = events.wait(lambda event: event.get("type") == "bash_job"
                               and event.get("job_id") == job_id and event.get("state") == "terminal",
                               what="source terminal event")
        assert terminal["status"] == "ok" and terminal["exit_code"] == 0
        assert job_id in pending_index(controller.agent)["pending"]
        start_web_turn(events, web, sid, "source next")
        assert len(srv.requests) == 4
        rows = [row for row in request_notes(srv.requests[3]) if row["job_id"] == job_id]
        assert len(rows) == 1 and rows[0]["status"] == "ok"
        assert "branch-marker" in rows[0]["tail"] and "finished" in rows[0]["tail"]
        assert pending_index(controller.agent)["pending"] == {}
        status, branch_state = web.request(f"/api/sessions/{branch_sid}")
        assert status == 200 and branch_state["state"]["bash_jobs"] == []
        branch_tools = [entry for entry in branch_state["history"] if entry.get("type") == "tool"
                        and entry.get("name") == tool]
        assert branch_tools[0]["bash_job"]["status"] == "detached"
    finally:
        if branch_events is not None and branch_controller is not None:
            branch_events.close(branch_controller)
        if events is not None and controller is not None:
            events.close(controller)
        srv.close()


def test_session_fork_does_not_inherit_pending_command_results(tmp_path, make_agent):
    """Forking copies the detached journal but no pending index, so only the source delivers the result."""
    shell = host_shell()
    tool = tool_for(shell)
    work = tmp_path / "s" / "work"
    write_worker(work)
    hold = py_cmd(shell, "worker.py", "hold", "ready.txt", "release.txt", "fork-marker")
    agent, srv = make_agent([[call(tool, 1, command=hold, background=True, description="Fork job")],
                             [say("started")], [say("branch reply")], [say("source next")]],
                            bash_jobs={"enabled": True}, command_shell=shell)
    assert agent.submit("launch") == ("replied", "started")
    job_id = json.loads(request_output(agent, f"call_{tool}_1"))["job_id"]
    pids = wait_ready(work, "ready.txt")

    branch_dir = session.fork(agent.h, acquire_lock=False)
    assert not (branch_dir / ".state" / "bash-pending.json").exists()
    assert not (branch_dir / "bash_jobs").exists()
    branch_tools = [entry for entry in control.history(branch_dir) if entry.get("type") == "tool"
                    and entry.get("name") == tool]
    assert len(branch_tools) == 1 and branch_tools[0]["bash_job"]["status"] == "detached"
    assert all(pid_alive(pid) for pid in pids)
    branch_agent = Agent(branch_dir)
    branch_agent.log_to_stderr = False
    assert branch_agent.start() is True
    try:
        assert branch_agent.submit("branch turn") == ("replied", "branch reply")
        assert len(srv.requests) == 3
        assert [row for row in request_notes(srv.requests[2]) if row["job_id"] == job_id] == []
        assert not (branch_dir / ".state" / "bash-pending.json").exists()
    finally:
        branch_agent.cancel()

    release_job(work)
    wait_terminal(agent, job_id)
    assert job_id in pending_index(agent)["pending"]
    assert agent.submit("source next") == ("replied", "source next")
    rows = [row for row in request_notes(srv.requests[3]) if row["job_id"] == job_id]
    assert len(rows) == 1 and rows[0]["status"] == "ok"
    assert "fork-marker" in rows[0]["tail"] and "finished" in rows[0]["tail"]
    assert pending_index(agent)["pending"] == {}


def test_rewind_refuses_active_job_and_discards_later_pending_results(web):
    """Rewind refuses a live job; rewinding before a later launch discards its pending result only."""
    shell = host_shell()
    tool = tool_for(shell)
    work = Path(web.hub.cwd)
    write_worker(work)
    command_a = py_cmd(shell, "worker.py", "hold", "ready-a.txt", "release-a.txt", "kept-job")
    command_b = py_cmd(shell, "worker.py", "hold", "ready-b.txt", "release-b.txt", "dropped-job")
    srv = FakeResponses([[call(tool, 1, command=command_a, background=True, description="Earlier job")],
                         [say("one")],
                         [call(tool, 2, command=command_b, background=True, description="Later job")],
                         [say("two")], [say("after rewind")]])
    controller = events = None
    try:
        configure_web(srv)
        session.set_trust(work, True)
        sid = web.request("/api/sessions", {})[1]["id"]
        controller = web.hub.controller(sid)
        events = Events(controller)
        start_web_turn(events, web, sid, "first")
        earlier = json.loads(request_output(controller.agent, f"call_{tool}_1"))["job_id"]
        wait_ready(work, "ready-a.txt")
        status, refused = web.request(f"/api/sessions/{sid}/rewind", {"n": 0, "what": "conversation"})
        assert status == 409, (status, refused)

        start_web_turn(events, web, sid, "second")
        later = next(job["job_id"] for job in controller.agent.bash_jobs.snapshot()
                     if job["job_id"] != earlier)
        wait_ready(work, "ready-b.txt")
        release_job(work, "release-a.txt")
        release_job(work, "release-b.txt")

        def both_terminal():
            # * Publication can overlap index reads until has_background_jobs() releases the jobs.
            return (not controller.agent.has_background_jobs()
                    and {earlier, later} <= set(pending_index(controller.agent)["pending"]))

        wait_until(both_terminal, 20.0, "both terminal pending results")
        status, rewound = web.request(f"/api/sessions/{sid}/rewind", {"n": 1, "what": "conversation"})
        assert status == 200 and rewound["conversation"] is True, (status, rewound)
        index = pending_index(controller.agent)
        assert earlier in index["pending"] and later not in index["pending"]
        assert later not in index.get("recent", {}) and later not in index.get("receipts", {})

        start_web_turn(events, web, sid, "after rewind")
        assert len(srv.requests) == 5
        rows = request_notes(srv.requests[4])
        assert [row["job_id"] for row in rows] == [earlier]
        assert rows[0]["status"] == "ok" and "kept-job" in rows[0]["tail"]
        assert "dropped-job" not in json.dumps(rows)
        assert pending_index(controller.agent)["pending"] == {}
    finally:
        if events is not None and controller is not None:
            events.close(controller)
        srv.close()


# * ---- Workbench overlap checks ------------------------------------------------------------------------------ #
def create_web_session(web, srv, *, cwd=None, no_project=False, **settings):
    configure_web(srv, **settings)
    payload = {"project": None} if no_project else ({"cwd": str(cwd)} if cwd is not None else {})
    status, made = web.request("/api/sessions", payload)
    assert status == 200, made
    return made["id"], web.hub.controller(made["id"])


def test_workbench_overlap_checks_for_active_jobs(web, tmp_path):
    """Active jobs block overlapping workbench and session restores; unrelated jobs do not."""
    shell = host_shell()
    tool = tool_for(shell)
    work_a = Path(web.hub.cwd)
    work_b = work_a / "nested"
    work_c = tmp_path / "unrelated"
    work_b.mkdir(parents=True, exist_ok=True)
    work_c.mkdir(parents=True, exist_ok=True)
    for folder in (work_a, work_b, work_c):
        session.set_trust(folder, True)
    write_worker(work_a)
    write_worker(work_b)
    (work_a / "a.txt").write_text("parent\n", encoding="utf-8")
    (work_b / "note.txt").write_text("child base\n", encoding="utf-8")
    (work_c / "note.txt").write_text("unrelated\n", encoding="utf-8")

    hold_a = py_cmd(shell, "worker.py", "hold", "ready-a.txt", "release-a.txt", "parent-job")
    hold_b = py_cmd(shell, "worker.py", "hold", "ready-b.txt", "release-b.txt", "child-job")
    hold_n = py_cmd(shell, "worker.py", "hold", "ready-n.txt", "release-n.txt", "no-project-job")
    srv_a = FakeResponses([[call(tool, 1, command=hold_a, background=True, description="Parent job")],
                           [say("a started")]])
    srv_b = FakeResponses([[call(tool, 1, command=hold_b, background=True, description="Child job")],
                           [say("b started")]])
    srv_c = FakeResponses([[say("unused")]])
    srv_n = FakeResponses([[call(tool, 1, command=hold_n, background=True, description="No project job")],
                           [say("n started")]])
    events_a = events_b = events_n = None
    ctrl_a = ctrl_b = ctrl_n = None
    targets = []
    try:
        sid_a, ctrl_a = create_web_session(web, srv_a, cwd=work_a, bash_jobs={"enabled": True})
        events_a = Events(ctrl_a)
        start_web_turn(events_a, web, sid_a, "parent launch")
        job_a = json.loads(request_output(ctrl_a.agent, f"call_{tool}_1"))["job_id"]
        wait_ready(work_a, "ready-a.txt")

        sid_b, ctrl_b = create_web_session(web, srv_b, cwd=work_b, bash_jobs={"enabled": True})
        sid_c, _ = create_web_session(web, srv_c, cwd=work_c, bash_jobs={"enabled": True})

        status, _ = workbench_post(web, "save-as", sid_b, path="note.txt", destination="~/blocked-save")
        assert status == 409
        status, _ = workbench_post(web, "git", sid_b, action="stage", paths=["note.txt"])
        assert status == 409
        status, _ = web.request(f"/api/sessions/{sid_b}/revert-files", {"paths": ["note.txt"]})
        assert status == 409
        status, _ = web.request(f"/api/sessions/{sid_b}/undo", {})
        assert status == 409
        status, body = web.request(f"/api/sessions/{sid_b}/rewind", {"n": 0, "what": "code"})
        assert status == 409 and body.get("code") == "folder_busy", (status, body)
        for what in ("code", "both"):
            status, body = web.request(f"/api/sessions/{sid_b}/rewind", {"n": 0, "what": what})
            assert status == 409 and body.get("code") == "folder_busy", (what, status, body)

        dest_c = "~/" + f"{sid_c}-note.txt"
        targets.append(Path(dest_c).expanduser())
        status, saved = workbench_post(web, "save-as", sid_c, path="note.txt", destination=dest_c)
        assert status == 200, (status, saved)
        assert targets[-1].read_text(encoding="utf-8") == "unrelated\n"

        status, _ = web.request(f"/api/sessions/{sid_a}/cancel-bash-job", {"job_id": job_a})
        assert status == 200
        wait_until(lambda: not ctrl_a.agent.has_background_jobs(), 20.0, "parent job cleanup")
        wait_until(lambda: not any(pid_alive(pid) for pid in (work_a / "ready-a.txt").read_text(
            encoding="utf-8").split()), 5.0, "parent job processes to exit")

        events_b = Events(ctrl_b)
        start_web_turn(events_b, web, sid_b, "child launch")
        job_b = json.loads(request_output(ctrl_b.agent, f"call_{tool}_1"))["job_id"]
        wait_ready(work_b, "ready-b.txt")
        status, _ = workbench_post(web, "save-as", sid_a, path="a.txt", destination="~/blocked-parent")
        assert status == 409
        status, _ = web.request(f"/api/sessions/{sid_a}/cancel-bash-job", {"job_id": job_b})
        assert status == 404
        status, _ = web.request(f"/api/sessions/{sid_b}/cancel-bash-job", {"job_id": job_b})
        assert status == 200
        wait_until(lambda: not ctrl_b.agent.has_background_jobs(), 20.0, "child job cleanup")

        dest_a = "~/" + f"{sid_a}-a.txt"
        targets.append(Path(dest_a).expanduser())
        status, saved = workbench_post(web, "save-as", sid_a, path="a.txt", destination=dest_a)
        assert status == 200, (status, saved)
        assert targets[-1].read_text(encoding="utf-8") == "parent\n"
        status, _ = web.request(f"/api/sessions/{sid_b}/undo", {})
        assert status == 200

        sid_n, ctrl_n = create_web_session(web, srv_n, no_project=True, bash_jobs={"enabled": True})
        workspace = Path(ctrl_n.agent.cfg["workdir"])
        write_worker(workspace)
        events_n = Events(ctrl_n)
        start_web_turn(events_n, web, sid_n, "no project launch")
        job_n = json.loads(request_output(ctrl_n.agent, f"call_{tool}_1"))["job_id"]
        wait_ready(workspace, "ready-n.txt")
        dest_n = "~/" + f"{sid_n}-promoted"
        targets.append(Path(dest_n).expanduser())
        status, _ = workbench_post(web, "promote", sid_n, destination=dest_n)
        assert status == 409
        release_job(workspace, "release-n.txt")
        wait_terminal(ctrl_n.agent, job_n)
        status, promoted = workbench_post(web, "promote", sid_n, destination=dest_n)
        assert status == 200, (status, promoted)
        assert targets[-1].is_dir()
    finally:
        for folder, name in ((work_a, "release-a.txt"), (work_b, "release-b.txt")):
            with suppress(OSError):
                (folder / name).write_text("go", encoding="utf-8")
        for events, ctrl in ((events_a, ctrl_a), (events_b, ctrl_b), (events_n, ctrl_n)):
            if events is not None and ctrl is not None:
                events.close(ctrl)
        for target in targets:
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            else:
                target.unlink(missing_ok=True)
        for srv in (srv_a, srv_b, srv_c, srv_n):
            srv.close()


def test_merge_back_refuses_busy_destination_and_ignores_open_terminals(web, tmp_path):
    """merge-back rejects an active job in the main worktree and proceeds with an open terminal there."""
    shell = host_shell()
    tool = tool_for(shell)
    main = tmp_path / "merge-main"
    main.mkdir()
    run_git(main, "init", "-b", "main")
    run_git(main, "config", "user.name", "Workbench test")
    run_git(main, "config", "user.email", "workbench@example.invalid")
    run_git(main, "config", "commit.gpgsign", "false")
    run_git(main, "config", "core.hooksPath", str(main / "no-hooks"))
    shared = main / "shared.txt"
    shared.write_text("base\n", encoding="utf-8")
    run_git(main, "add", "shared.txt")
    run_git(main, "commit", "-m", "base")
    base_head = run_git(main, "rev-parse", "HEAD").strip()
    write_worker(main)
    hold = py_cmd(shell, "worker.py", "hold", "ready.txt", "release.txt", "main-busy")
    srv = FakeResponses([[call(tool, 1, command=hold, background=True, description="Busy main job")],
                         [say("busy started")]])
    controller_b = events_b = None
    terminal_id = None
    try:
        configure_web(srv)
        session.set_trust(main, True)
        status, made = web.request("/api/sessions", {"cwd": str(main)})
        assert status == 200, made
        sid_b = made["id"]
        controller_b = web.hub.controller(sid_b)
        events_b = Events(controller_b)
        start_web_turn(events_b, web, sid_b, "busy main")
        wait_ready(main, "ready.txt")
        status, made_a = web.request("/api/sessions", {"cwd": str(main), "worktree": {"branch": "fh/merge"}})
        assert status == 200, made_a
        sid_a = made_a["id"]
        worktree = Path(session.info(session.sessions_dir() / sid_a)["cwd"])
        assert worktree != main.resolve()
        (worktree / "shared.txt").write_text("worktree\n", encoding="utf-8")
        run_git(worktree, "commit", "-am", "worktree change")
        worktree_head = run_git(worktree, "rev-parse", "HEAD").strip()
        assert run_git(main, "status", "--porcelain=v1", "--untracked-files=no") == ""

        status, refused = workbench_post(web, "git", sid_a, action="merge-back", confirm=True)
        assert status == 409, (status, refused)
        assert run_git(main, "rev-parse", "HEAD").strip() == base_head
        assert shared.read_text(encoding="utf-8") == "base\n"
        assert run_git(main, "status", "--porcelain=v1", "--untracked-files=no") == ""
        release_job(main)
        wait_until(lambda: not controller_b.agent.has_background_jobs(), 20.0, "main job cleanup")

        status, term = workbench_post(web, "terminal", sid_b, action="start")
        assert status == 200, term
        terminal_id = term["id"]
        terminal = web.hub.workbench.terminals[terminal_id]
        wait_until(lambda: terminal.process.poll() is None, 5.0, "open terminal process")
        status, merged = workbench_post(web, "git", sid_a, action="merge-back", confirm=True)
        assert status == 200, (status, merged)
        assert merged["into"] == "main"
        assert shared.read_text(encoding="utf-8") == "worktree\n"
        assert run_git(main, "rev-parse", "HEAD").strip() != base_head
        assert run_git(main, "merge-base", "--is-ancestor", worktree_head, "HEAD") == ""
    finally:
        if not (main / "release.txt").exists():
            with suppress(OSError):
                (main / "release.txt").write_text("go", encoding="utf-8")
        if terminal_id is not None:
            with suppress(Exception):
                workbench_post(web, "terminal", sid_b, action="close", id=terminal_id)
        if events_b is not None and controller_b is not None:
            events_b.close(controller_b)
        srv.close()


def test_disabled_bash_jobs_foreground_turn_does_not_block_revert_files(web):
    """With bash_jobs disabled, another session's plain foreground turn does not block revert-files."""
    shell = host_shell()
    tool = tool_for(shell)
    work = Path(web.hub.cwd)
    write_worker(work)
    (work / "edit.py").write_text(
        "import sys\nfrom pathlib import Path\nPath('note.txt').write_text(sys.argv[1] + '\\n')\n",
        encoding="utf-8")
    (work / "note.txt").write_text("base\n", encoding="utf-8")
    srv_b = FakeResponses([[call(tool, 1, command=py_cmd(shell, "edit.py", "changed"), description="Edit")],
                           [say("edited")]])
    hold = py_cmd(shell, "worker.py", "hold", "ready.txt", "release.txt", "foreground-start")
    srv_a = FakeResponses([[call(tool, 1, command=hold, timeout_s=30, description="Long foreground")],
                           [say("long done")]])
    events_b = events_a = controller_a = ctrl_b = None
    try:
        session.set_trust(work, True)
        sid_b, ctrl_b = create_web_session(web, srv_b, cwd=work, bash_jobs={"enabled": False})
        events_b = Events(ctrl_b)
        start_web_turn(events_b, web, sid_b, "edit note")
        assert (work / "note.txt").read_text(encoding="utf-8") == "changed\n"
        sid_a, controller_a = create_web_session(web, srv_a, cwd=work, bash_jobs={"enabled": False})
        events_a = Events(controller_a)
        before = events_a.mark()
        status, started = web.request(f"/api/sessions/{sid_a}/message", {"text": "run long foreground"})
        assert status == 200 and started == {"result": "started"}
        wait_ready(work, "ready.txt")
        assert controller_a.busy
        status, restored = web.request(f"/api/sessions/{sid_b}/revert-files", {"paths": ["note.txt"]})
        assert status == 200, (status, restored)
        assert (work / "note.txt").read_text(encoding="utf-8") == "base\n"
        release_job(work)
        events_a.wait(lambda event: event.get("type") == "turn_end", after=before, what="foreground turn_end")
        events_a.wait(lambda event: event.get("type") == "idle", after=before, what="foreground idle")

        run_git(work, "init", "-b", "main")
        run_git(work, "config", "user.name", "Workbench test")
        run_git(work, "config", "user.email", "workbench@example.invalid")
        run_git(work, "config", "commit.gpgsign", "false")
        status, staged = workbench_post(web, "git", sid_b, action="stage", paths=["note.txt"])
        assert status == 200, (status, staged)
        assert "note.txt" in run_git(work, "diff", "--cached", "--name-only").splitlines()
    finally:
        with suppress(OSError):
            release_job(work)
        if events_b is not None:
            events_b.close(ctrl_b)
        if events_a is not None and controller_a is not None:
            events_a.close(controller_a)
        srv_a.close()
        srv_b.close()


# * Headless runs, interrupt, identity, multi-client races and delivery budget
def test_headless_run_and_resume_cancel_jobs_and_deliver_once(tmp_path, monkeypatch):
    """Headless -p/--resume cancel remaining jobs and leave no live processes; resume delivers saved results once."""
    shell = host_shell()
    tool = tool_for(shell)
    work = tmp_path / "headless"
    work.mkdir()
    write_worker(work)
    hold = py_cmd(shell, "worker.py", "hold", "ready.txt", "release.txt", "headless-job")
    hold2 = py_cmd(shell, "worker.py", "hold", "ready2.txt", "release2.txt", "resumed-job")
    srv = FakeResponses([[call(tool, 1, command=hold, background=True, description="Headless live job")],
                         [say("done")],
                         [call(tool, 5, command=hold2, background=True, description="Resumed live job")],
                         [say("resumed launched")]])
    srv2 = FakeResponses([[call(tool, 1, command=hold, background=True, description="Resume job")],
                          [say("started")], [say("resume done")], [say("third done")]])
    monkeypatch.chdir(work)
    try:
        session.write_settings({"api_base": srv.url, "model": "fake", "auth": "none", "status_line": False,
                                "bash_jobs": {"enabled": True}, "command_shell": shell,
                                "bash_timeout_s": 20})
        assert cli.main(["-p", "run headless"]) == 0
        sessions = [entry for entry in session.sessions_dir().iterdir() if entry.is_dir()]
        assert len(sessions) == 1
        h = sessions[0]
        first_dirs = [path for path in (h / "bash_jobs").iterdir() if path.is_dir()]
        assert len(first_dirs) == 1
        record = json.loads((first_dirs[0] / "meta.json").read_text(encoding="utf-8"))
        assert record["state"] == "terminal" and record["status"] == "cancelled"
        assert record["exit_code"] not in (0, None)
        index = json.loads((h / ".state" / "bash-pending.json").read_text(encoding="utf-8"))
        assert index["active"] == {}
        assert len(srv.requests) == 2
        first_job = first_dirs[0].name
        wait_until(lambda: not pid_alive(record["pid"]), 5.0, "headless job process to exit")

        assert cli.main(["--resume", h.name, "-p", "launch resumed"]) == 0
        assert len(srv.requests) == 4
        job_dirs = [path for path in (h / "bash_jobs").iterdir() if path.is_dir()]
        assert len(job_dirs) == 2
        assert all(json.loads((path / "meta.json").read_text(encoding="utf-8"))["status"] == "cancelled"
                   for path in job_dirs)
        second_job = next(path for path in job_dirs if path.name != first_job)
        second_record = json.loads((second_job / "meta.json").read_text(encoding="utf-8"))
        assert second_record["state"] == "terminal" and second_record["status"] == "cancelled"
        wait_until(lambda: not pid_alive(second_record["pid"]), 5.0, "resumed headless job process to exit")

        work2 = tmp_path / "headless-resume"
        work2.mkdir()
        write_worker(work2)
        monkeypatch.chdir(work2)
        session.write_settings({"api_base": srv2.url, "model": "fake", "auth": "none", "status_line": False,
                                "bash_jobs": {"enabled": True}, "command_shell": shell,
                                "bash_timeout_s": 20})
        directory = session.create(work2, interactive=True, overrides={"status_line": False})
        agent = Agent(directory)
        agent.log_to_stderr = False
        agent.start()
        try:
            assert agent.submit("launch") == ("replied", "started")
            job_id = json.loads(request_output(agent, f"call_{tool}_1"))["job_id"]
            wait_ready(work2)
            release_job(work2)
            wait_terminal(agent, job_id)
            assert len(srv2.requests) == 2 and job_id in pending_index(agent)["pending"]
        finally:
            agent.cancel()
        assert cli.main(["--resume", directory.name, "-p", "next"]) == 0
        assert len(srv2.requests) == 3
        rows = [row for row in request_notes(srv2.requests[2]) if row["job_id"] == job_id]
        assert len(rows) == 1 and rows[0]["status"] == "ok"
        assert "headless-job" in rows[0]["tail"] and "finished" in rows[0]["tail"]
        index = json.loads((directory / ".state" / "bash-pending.json").read_text(encoding="utf-8"))
        assert index["pending"] == {} and not index.get("receipts", {})
        reopened = Agent(directory)
        reopened.log_to_stderr = False
        assert reopened.start() is True
        try:
            assert reopened.submit("third") == ("replied", "third done")
            assert len(srv2.requests) == 4
            assert len([row for row in request_notes(srv2.requests[3]) if row["job_id"] == job_id]) == 1
        finally:
            reopened.cancel()
    finally:
        srv.close()
        srv2.close()


def test_agent_cancel_during_wait_reaps_tree_and_saves_interrupted_transcript(tmp_path, make_agent):
    """Cancelling a blocking wait reaps the tree, journals an interrupt, and leaves a resumable transcript."""
    shell = host_shell()
    tool = tool_for(shell)
    work = tmp_path / "s" / "work"
    write_worker(work)
    command = py_cmd(shell, "worker.py", "tree", "ready.txt", "release.txt")
    agent, srv = make_agent([[call(tool, 1, command=command, background=True, description="Live tree")],
                             [say("started")]],
                            bash_jobs={"enabled": True}, command_shell=shell)
    assert agent.submit("launch") == ("replied", "started")
    job_id = json.loads(request_output(agent, f"call_{tool}_1"))["job_id"]
    pids = wait_ready(work)
    srv.script.append([call("bash_jobs", 2, action="wait", job_ids=[job_id], timeout_s=3600)])
    waiting = threading.Event()
    agent.observer = lambda kind, data: waiting.set() if kind == "tool_start" and data.get(
        "call_id") == "call_bash_jobs_2" else None
    with process_handles(pids) as handles, ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(agent.submit, "wait on the tree")
        assert waiting.wait(15), "the wait tool did not start"
        agent.cancel()
        with pytest.raises(Cancelled):
            running.result(timeout=20)
        assert_processes_stopped(pids, handles)
    agent.observer = None
    terminal = wait_terminal(agent, job_id)
    assert terminal["status"] == "cancelled" and terminal["reason"] == "cancelled"
    assert len(srv.requests) == 3, "cancelling a wait must not send another model request"
    assert journal(agent, "interrupt")
    output = next(item["output"] for item in transcript(agent.h)
                  if item.get("type") == "function_call_output" and item.get("call_id") == "call_bash_jobs_2")
    cancelled_wait = json.loads(output)
    assert cancelled_wait["status"] == "cancelled"
    assert [row["job_id"] for row in cancelled_wait["running"]] == [job_id]
    assert agent.meta["status"] == "idle"
    srv.script.append([say("after interrupt")])
    assert agent.submit("continue") == ("replied", "after interrupt")


def test_web_interrupt_and_close_reap_live_jobs(web):
    """Web interrupt and Controller.close cancel live command trees and release the session lease."""
    shell = host_shell()
    tool = tool_for(shell)
    work = Path(web.hub.cwd)
    write_worker(work)
    tree_a = py_cmd(shell, "worker.py", "tree", "ready-a.txt", "release-a.txt")
    tree_b = py_cmd(shell, "worker.py", "tree", "ready-b.txt", "release-b.txt")
    srv = FakeResponses([[call(tool, 1, command=tree_a, background=True, description="Interrupt tree")],
                         [say("started")],
                         [call(tool, 2, command=tree_b, background=True, description="Close tree")],
                         [say("started again")]])
    controller = events = None
    try:
        configure_web(srv)
        session.set_trust(work, True)
        sid = web.request("/api/sessions", {})[1]["id"]
        controller = web.hub.controller(sid)
        events = Events(controller)
        start_web_turn(events, web, sid, "launch interrupt tree")
        job_a = json.loads(request_output(controller.agent, f"call_{tool}_1"))["job_id"]
        pids_a = wait_ready(work, "ready-a.txt")
        with process_handles(pids_a) as handles:
            assert_processes_alive(pids_a, handles)
            status, body = web.request(f"/api/sessions/{sid}/interrupt", {"target": "turn"})
            assert status == 200 and body == {"ok": True}
            assert_processes_stopped(pids_a, handles)
        terminal_a = events.wait(lambda event: event.get("type") == "bash_job"
                                 and event.get("job_id") == job_a and event.get("state") == "terminal",
                                 what="interrupt terminal event")
        assert terminal_a["status"] == "cancelled"
        wait_until(lambda: not controller.agent.has_background_jobs(), 20.0, "interrupted job cleanup")

        start_web_turn(events, web, sid, "launch close tree")
        job_b = json.loads(request_output(controller.agent, f"call_{tool}_2"))["job_id"]
        pids_b = wait_ready(work, "ready-b.txt")
        with process_handles(pids_b) as handles:
            assert_processes_alive(pids_b, handles)
            controller.close()
            assert_processes_stopped(pids_b, handles)
        terminal_b = events.wait(lambda event: event.get("type") == "bash_job"
                                 and event.get("job_id") == job_b and event.get("state") == "terminal",
                                 what="close terminal event")
        assert terminal_b["status"] == "cancelled"
        assert not controller.agent.has_background_jobs()
        assert not controller.agent.session_in_use_elsewhere()
        assert len(srv.requests) == 4
    finally:
        if events is not None and controller is not None:
            events.close(controller)
        srv.close()


def test_second_client_adopts_persisted_session_identity_after_crash(tmp_path):
    """A client opened before the owner's first save adopts the persisted UUID and restores its job result."""
    shell = host_shell()
    tool = tool_for(shell)
    work = tmp_path / "v10" / "work"
    write_worker(work)
    hold = py_cmd(shell, "worker.py", "hold", "ready.txt", "release.txt", "v10-marker")
    srv = FakeResponses([[call(tool, 1, command=hold, background=True, description="V10 job")],
                         [say("started")], [say("second saw")]])
    first = second = reopened = None
    try:
        h = make_session(tmp_path / "v10", srv.url, auth="none", status_line=False,
                         bash_jobs={"enabled": True}, command_shell=shell)
        first, second = Agent(h), Agent(h)
        first.log_to_stderr = second.log_to_stderr = False
        first.start()
        second.start()
        assert first.meta["session_id"] != second.meta["session_id"]
        assert first.submit("launch") == ("replied", "started")
        job_id = json.loads(request_output(first, f"call_{tool}_1"))["job_id"]
        owner_id = first.meta["session_id"]
        disk = json.loads((h / ".state" / "meta.json").read_text(encoding="utf-8"))
        assert disk["session_id"] == owner_id
        job_record = json.loads((h / "bash_jobs" / job_id / "meta.json").read_text(encoding="utf-8"))
        assert job_record["session_id"] == owner_id
        wait_ready(work)
        release_job(work)
        wait_terminal(first, job_id)
        assert job_id in pending_index(first)["pending"]
        first.cancel()

        assert second.submit("after crash") == ("replied", "second saw")
        assert second.meta["session_id"] == owner_id
        disk = json.loads((h / ".state" / "meta.json").read_text(encoding="utf-8"))
        assert disk["session_id"] == owner_id
        rows = [row for row in request_notes(srv.requests[2]) if row["job_id"] == job_id]
        assert len(rows) == 1 and rows[0]["status"] == "ok"
        assert "v10-marker" in rows[0]["tail"] and "finished" in rows[0]["tail"]
        assert pending_index(second)["pending"] == {}
        reopened = Agent(h)
        reopened.log_to_stderr = False
        reopened.start()
        assert reopened.meta["session_id"] == owner_id
    finally:
        for agent in (first, second, reopened):
            if agent is not None:
                agent.cancel()
        srv.close()


def test_web_message_refused_while_owner_job_holds_lease(web, tmp_path, monkeypatch):
    """A Web observer cannot send, queue or persist attachments while another owner's job holds the lease."""
    shell = host_shell()
    tool = tool_for(shell)
    work = Path(web.hub.cwd)
    write_worker(work)
    hold = py_cmd(shell, "worker.py", "hold", "ready.txt", "release.txt", "owner-marker")
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA"
        "60e6kgAAAABJRU5ErkJggg==")
    srv = FakeResponses([[call(tool, 1, command=hold, background=True, description="Owner job")],
                         [say("started")]])
    controller = observer = second = events_owner = events_observer = None
    try:
        configure_web(srv)
        session.set_trust(work, True)
        sid = web.request("/api/sessions", {})[1]["id"]
        controller = web.hub.controller(sid)
        events_owner = Events(controller)
        second = Client(tmp_path / "observer-web")
        status, _ = second.request(f"/api/sessions/{sid}")
        assert status == 200
        observer = second.hub.controller(sid)
        events_observer = Events(observer)
        start_web_turn(events_owner, web, sid, "owner launch")
        wait_ready(work)
        assert controller.agent.has_background_jobs()

        def session_files(directory):
            names = ("transcript.json", "messages.json", "snapshots.json", ".state/workbench.json")
            return ({name: (directory / name).read_bytes() for name in names if (directory / name).exists()},
                    sorted(str(path.relative_to(directory)) for path in directory.glob("images/*")),
                    sorted(str(path.relative_to(directory)) for path in directory.glob(".state/queue/*")))

        before_files = session_files(controller.dir)
        before_messages = controller.messages()
        before_entries = controller.snaps.entries()
        before_requests = len(srv.requests)
        status, refused = second.request(f"/api/sessions/{sid}/message", {"text": "unsent-marker"})
        assert status == 409 and refused.get("error")
        assert observer.waiting == [] and observer.queued == []

        mark = events_observer.mark()
        original = observer.agent.session_in_use_elsewhere
        fired = []

        def miss_once():
            if not fired:
                fired.append(True)
                return False
            return original()

        with monkeypatch.context() as patch:
            patch.setattr(observer.agent, "session_in_use_elsewhere", miss_once)
            status, raced = second.request(f"/api/sessions/{sid}/message", {
                "text": "raced-unsent-marker",
                "images": [{"name": "unsent.png", "data": base64.b64encode(png).decode()}]})
        assert fired == [True], "the precheck-to-lease race boundary was not reached"
        if status == 409:
            assert raced.get("error")
        else:
            assert status == 200 and raced == {"result": "started"}, (status, raced)
            rejection = events_observer.wait(
                lambda event: event.get("type") == "turn_end" and event.get("status") == "error",
                after=mark, what="raced turn_end refusal")
            assert rejection.get("not_sent") == ["raced-unsent-marker"]
            assert rejection.get("give_back") == ["raced-unsent-marker"]
        wait_until(lambda: not observer.busy, 10.0, "the observer to become idle")
        assert len(srv.requests) == before_requests
        assert session_files(controller.dir) == before_files
        assert controller.messages() == before_messages
        assert controller.snaps.entries() == before_entries
        assert observer.waiting == [] and observer.queued == []
        assert controller.agent.has_background_jobs()
        release_job(work)
        wait_until(lambda: not controller.agent.has_background_jobs(), 20.0, "owner job cleanup")
    finally:
        if events_observer is not None and observer is not None:
            events_observer.close(observer)
        if events_owner is not None and controller is not None:
            events_owner.close(controller)
        if second is not None:
            second.close()
        srv.close()


def test_multiple_uncollected_jobs_share_bounded_delivery_budget(tmp_path, make_agent):
    """Several uncollected results arrive in bounded notes without loss or duplication."""
    shell = clean_shell()
    work = tmp_path / "s" / "work"
    work.mkdir(parents=True)
    (work / "flood.py").write_text(
        "import sys\n"
        "sys.stdout.buffer.write((sys.argv[1] * 4000 + '\\nEND-' + sys.argv[1] + '\\n').encode())\n"
        "sys.stdout.buffer.flush()\n", encoding="utf-8")
    limit = 1200
    agent, srv = make_agent([[say("received")], [say("later")], [say("again")]],
                            bash_jobs={"enabled": True}, command_shell=shell, tool_output_max_chars=limit)
    ids = []
    for marker in ("ALPHA", "BETA"):
        receipt = json.loads(agent.tool_bash({"command": py_cmd(shell, "flood.py", marker),
                                              "background": True, "description": f"Flood {marker}"}, 1))
        ids.append(receipt["job_id"])
    for job_id in ids:
        wait_terminal(agent, job_id)
    assert agent.submit("collect notes") == ("replied", "received")
    first_texts = request_note_texts(srv.requests[0])
    assert first_texts and all(len(text.encode("utf-8")) <= limit for text in first_texts)
    first_rows = [row for text in first_texts for row in note_rows_from_text(text)]
    assert 1 <= len(first_rows) <= 2
    assert len({row["job_id"] for row in first_rows}) == len(first_rows)
    for row in first_rows:
        assert row["job_id"] in ids and row["status"] == "ok" and row["truncated"] is True
        assert len(row["tail"].encode("utf-8")) < 4000
        assert row["tail"].endswith(("END-ALPHA\n", "END-BETA\n"))
    assert agent.submit("again") == ("replied", "later")
    all_texts = request_note_texts(srv.requests[1])
    assert all(len(text.encode("utf-8")) <= limit for text in all_texts)
    all_rows = [row for text in all_texts for row in note_rows_from_text(text)]
    assert {row["job_id"] for row in all_rows} == set(ids) and len(all_rows) == len(ids)
    assert pending_index(agent)["pending"] == {}
    assert agent.submit("third") == ("replied", "again")
    assert len(request_note_texts(srv.requests[2])) == len(all_texts)


@pytest.mark.skipif(WINDOWS, reason="POSIX process-group semantics run on Linux CI")
def test_posix_leader_exit_still_reaps_process_group(tmp_path, make_agent):
    """After the POSIX shell leader exits, a descendant in its process group is still terminated."""
    shell = "bash"
    if not bash_usable():
        pytest.skip("bash is unavailable on this host")
    work = tmp_path / "s" / "work"
    work.mkdir(parents=True)
    (work / "spawn.py").write_text(
        "import subprocess, sys\n"
        "from pathlib import Path\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        "Path('child.pid').write_text(str(child.pid))\n"
        "print('leader done', flush=True)\n", encoding="utf-8")
    agent, _ = make_agent([[say("unused")]], bash_jobs={"enabled": True}, command_shell=shell)
    command = f"{shlex.quote(Path(sys.executable).as_posix())} spawn.py"
    job_id = json.loads(agent.tool_bash({"command": command, "background": True,
                                         "description": "Leader exits early"}, 1))["job_id"]
    wait_until(lambda: (work / "child.pid").is_file(), 20.0, "the child pid marker")
    child = int((work / "child.pid").read_text(encoding="utf-8"))
    terminal = wait_terminal(agent, job_id)
    assert terminal["status"] == "ok" and terminal["exit_code"] == 0
    wait_until(lambda: not pid_alive(child), 5.0, "the descendant process to be reaped with its group")



def _quoted_py_path(shell: str, script: Path) -> str:
    if shell == "bash":
        return py_cmd(shell, shlex.quote(str(script)))
    if shell == "cmd":
        return py_cmd(shell, f'"{script}"')
    return py_cmd(shell, quote_powershell(str(script)))


def write_cwd_probe(folder: Path, name: str) -> tuple[Path, Path]:
    folder.mkdir(parents=True, exist_ok=True)
    marker = folder / f"{name}.cwd.txt"
    script = folder / f"{name}.py"
    # * Record the child cwd on disk so assertions never parse shell-specific path formatting.
    script.write_text(
        "import os\n"
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text(os.getcwd(), encoding='utf-8')\n"
        "print('cwd-probe-ran')\n",
        encoding="utf-8")
    return script, marker


@pytest.mark.parametrize("jobs_cfg", [
    {"enabled": False},
    {"enabled": True, "auto_background": False},
])
def test_cwd_relative_external_and_default_foreground_without_mutating_workdir(
        tmp_path, make_agent, shell, jobs_cfg):
    work = tmp_path / "s" / "work"
    rel_dir = work / "rel" / "deep"
    rel_dir.mkdir(parents=True)
    external = tmp_path / "external-fg-cwd"
    external.mkdir()
    (work / "rel" / "a.txt").write_text("keep", encoding="utf-8")
    p1, m1 = write_cwd_probe(tmp_path / "probes", "rel_case")
    p2, m2 = write_cwd_probe(tmp_path / "probes", "abs_case")
    p3, m3 = write_cwd_probe(tmp_path / "probes", "default_case")
    tool = tool_for(shell)
    script = [[
        call(tool, 1, description="Relative cwd", command=_quoted_py_path(shell, p1), cwd="rel/deep"),
        call(tool, 2, description="External cwd", command=_quoted_py_path(shell, p2), cwd=str(external)),
        call(tool, 3, description="Default cwd", command=_quoted_py_path(shell, p3)),
    ], [say("done")]]
    agent, _ = make_agent(script, bash_jobs=jobs_cfg, command_shell=shell, bash_timeout_s=20)
    assert Path(agent.cfg["workdir"]).resolve() == work.resolve()
    process_cwd = os.getcwd()
    outputs = {}

    assert agent.submit("Run with per-command cwd")[0] == "replied"

    assert os.getcwd() == process_cwd
    assert Path(agent.cfg["workdir"]).resolve() == work.resolve()
    for k in (1, 2, 3):
        outputs[k] = request_output(agent, f"call_{tool}_{k}")
    for marker, expected in ((m1, rel_dir), (m2, external), (m3, work)):
        assert marker.is_file()
        assert Path(marker.read_text(encoding="utf-8")).resolve() == expected.resolve()
    for k in (1, 2, 3):
        assert "cwd-probe-ran" in outputs[k]
    assert not (agent.h / "bash_jobs").exists()


@pytest.mark.parametrize("shell", [host_shell()])
def test_cwd_background_and_auto_handoff_keep_directory_status_and_activity(tmp_path, make_agent, shell):
    work = tmp_path / "s" / "work"
    rel_dir = work / "rel-handoff"
    rel_dir.mkdir(parents=True)
    external = tmp_path / "external-bg-cwd"
    external.mkdir()
    worker = write_worker(tmp_path / "probes")
    # * Relative ready/release paths inside the shared worker prove the child actually runs in the target cwd.
    command_a = _quoted_py_path(shell, worker) + " hold ready-a.txt release-a.txt bg-explicit"
    command_b = _quoted_py_path(shell, worker) + " hold ready-b.txt release-b.txt bg-auto"
    tool = tool_for(shell)
    script = [[call(tool, 1, description="Explicit background cwd", command=command_a,
                    cwd=str(external), background=True)], [say("started")]]
    agent, srv = make_agent(script, bash_jobs={"enabled": True, "auto_background": True},
                            command_shell=shell, bash_timeout_s=20)
    try:
        assert agent.submit("start background with cwd")[0] == "replied"
        receipt = json.loads(request_output(agent, f"call_{tool}_1"))
        assert receipt["status"] == "running_in_background"
        job_id = receipt["job_id"]
        wait_ready(external, "ready-a.txt")
        assert not (work / "ready-a.txt").exists()
        parents = agent.subagent_jobs.workspace.parents
        wait_until(lambda: external.resolve() in list(parents.values()), what="parent activity in explicit cwd")
        assert work.resolve() not in list(parents.values())
        meta_running = json.loads((agent.h / "bash_jobs" / job_id / "meta.json").read_text(encoding="utf-8"))
        assert meta_running["cwd"] == str(external.resolve()) and meta_running["state"] == "running"
        run_events = [e for e in journal(agent, "bash_job")
                      if e.get("job_id") == job_id and e.get("state") == "running"]
        assert run_events and all(e["cwd"] == str(external.resolve()) for e in run_events)
        status_data = json.loads(agent.bash_jobs.tool({"action": "status", "job_ids": [job_id]}))
        assert [row["job_id"] for row in status_data["running"]] == [job_id]

        release_job(external, "release-a.txt")
        terminal = wait_terminal(agent, job_id)
        assert terminal["status"] == "ok" and terminal["exit_code"] == 0
        assert terminal["cwd"] == str(external.resolve())
        meta_a = json.loads((agent.h / "bash_jobs" / job_id / "meta.json").read_text(encoding="utf-8"))
        assert meta_a["cwd"] == str(external.resolve()) and str(worker) in meta_a["command"]
        wait_until(lambda: external.resolve() not in list(parents.values()), what="activity cleanup after job")

        srv.script.extend([
            [call(tool, 2, description="Auto handoff cwd", command=command_b,
                  cwd="rel-handoff", timeout_s=1)],
            [say("handed off")],
        ])
        assert agent.submit("handoff relative cwd")[0] == "replied"
        receipt_b = json.loads(request_output(agent, f"call_{tool}_2"))
        assert receipt_b["status"] == "running_in_background"
        job_id_b = receipt_b["job_id"]
        expected_b = str(rel_dir.resolve())
        wait_ready(rel_dir, "ready-b.txt")
        assert not (work / "ready-b.txt").exists()
        wait_until(lambda: rel_dir.resolve() in list(parents.values()), what="activity after auto handoff")
        release_job(rel_dir, "release-b.txt")
        terminal_b = wait_terminal(agent, job_id_b)
        assert terminal_b["status"] == "ok" and terminal_b["exit_code"] == 0
        assert terminal_b["cwd"] == expected_b
        assert Path(agent.cfg["workdir"]).resolve() == work.resolve()
    finally:
        release_job(external, "release-a.txt")
        release_job(rel_dir, "release-b.txt")


@pytest.mark.parametrize("jobs_enabled", [False, True])
def test_invalid_cwd_rejected_without_launch_mkdir_or_job_artifacts(tmp_path, make_agent, shell, jobs_enabled):
    work = tmp_path / "s" / "work"
    work.mkdir(parents=True, exist_ok=True)
    plain_file = work / "file-as-cwd.txt"
    plain_file.write_text("not a directory", encoding="utf-8")
    script_path, marker = write_cwd_probe(tmp_path / "probes", "must_not_run")
    command = _quoted_py_path(shell, script_path)
    tool = tool_for(shell)
    bad_cwds = [
        "",
        "   ",
        "typo-missing-subdir",
        str(tmp_path / "abs-missing-cwd-dir"),
        "file-as-cwd.txt",
        123,
    ]
    extra = {"background": True} if jobs_enabled else {}
    calls = [call(tool, i + 1, description=f"Bad cwd {i}", command=command, cwd=value, **extra)
             for i, value in enumerate(bad_cwds)]
    jobs_cfg = {"enabled": True, "auto_background": True} if jobs_enabled else {"enabled": False}
    agent, _ = make_agent([calls, [say("done")]], bash_jobs=jobs_cfg,
                          command_shell=shell, bash_timeout_s=10)

    assert agent.submit("Try invalid cwd values")[0] == "replied"

    assert not marker.exists()
    assert not (work / "typo-missing-subdir").exists()
    assert not (tmp_path / "abs-missing-cwd-dir").exists()
    assert plain_file.read_text(encoding="utf-8") == "not a directory"
    assert Path(agent.cfg["workdir"]).resolve() == work.resolve()
    errors = [row for row in journal(agent, "tool_error") if row.get("tool") == tool]
    assert len(errors) == len(bad_cwds)
    assert {row["call_id"] for row in errors} == {f"call_{tool}_{i + 1}" for i in range(len(bad_cwds))}
    assert all(row.get("error_kind") == "invalid_args" for row in errors)
    assert not [row for row in journal(agent, "tool_result") if row.get("tool") == tool]
    assert not (agent.h / "bash_jobs").exists()
    assert not list(agent.out_dir.glob("t*_c*.txt"))



@pytest.mark.skipif(not WINDOWS, reason="Windows CMD UNC and drive-letter rules")
@pytest.mark.parametrize("jobs_enabled", [False, True])
def test_windows_cmd_rejects_unc_and_post_resolve_unc_without_network(
        tmp_path, make_agent, monkeypatch, jobs_enabled):
    local_src = tmp_path / "isolated-resolve-src"
    local_src.mkdir(parents=True)
    resolved_unc = Path(r"\\unc-postresolve-isolated.invalid\share\resolved")
    pre_paths = [
        r"\\unc-presolve-isolated.invalid\share\dir",
        r"\\?\UNC\unc-presolve-isolated.invalid\share\dir",
    ]
    fake_unc_prefixes = tuple(
        prefix.lower() for prefix in (
            r"\\unc-presolve-isolated.invalid", r"\\?\UNC\unc-presolve-isolated.invalid",
            r"\\unc-postresolve-isolated.invalid", r"\\?\UNC\unc-postresolve-isolated.invalid",
        ))

    def is_fake_unc(path):
        text = str(path).lower()
        return any(text.startswith(prefix) for prefix in fake_unc_prefixes)

    original_resolve, original_is_dir, original_samefile = Path.resolve, Path.is_dir, Path.samefile
    local_key = str(original_resolve(local_src, strict=True))
    local_norm = os.path.normcase(local_key)
    boundary_calls = []

    def fake_resolve(self, strict=False):
        if is_fake_unc(self):
            boundary_calls.append(("resolve", str(self)))
            return resolved_unc
        if os.path.normcase(str(self)) == local_norm:
            return resolved_unc
        return original_resolve(self, strict=strict)

    def fake_is_dir(self):
        if is_fake_unc(self):
            boundary_calls.append(("is_dir", str(self)))
            return False
        return original_is_dir(self)

    def fake_samefile(self, other_path):
        if is_fake_unc(self) or is_fake_unc(other_path):
            boundary_calls.append(("samefile", str(self)))
            return False
        return original_samefile(self, other_path)

    script_path, marker = write_cwd_probe(tmp_path / "probes", "unc_must_not_run")
    post_script, post_marker = write_cwd_probe(tmp_path / "probes", "post_must_not_run")
    # * Isolate every fake UNC boundary before the first submit so even a regressed pre-check cannot touch a network.
    monkeypatch.setattr(Path, "resolve", fake_resolve)
    monkeypatch.setattr(Path, "is_dir", fake_is_dir)
    monkeypatch.setattr(Path, "samefile", fake_samefile)

    command = _quoted_py_path("cmd", script_path)
    jobs_cfg = {"enabled": jobs_enabled, "auto_background": jobs_enabled}
    calls = [call("cmd", i + 1, description="Pre UNC", command=command, cwd=path)
             for i, path in enumerate(pre_paths)]
    agent, _ = make_agent([calls, [say("done")]], bash_jobs=jobs_cfg, command_shell="cmd",
                          bash_timeout_s=10, name=f"cmdunc{int(jobs_enabled)}")
    boundary_calls.clear()
    assert agent.submit("Reject UNC cwd for cmd")[0] == "replied"
    assert boundary_calls == []
    assert not marker.exists() and not (agent.h / "bash_jobs").exists()
    errors = [row for row in journal(agent, "tool_error") if row.get("tool") == "cmd"]
    assert len(errors) == 2 and all(row.get("error_kind") == "invalid_args" for row in errors)

    post_cmd = _quoted_py_path("cmd", post_script)
    cmd_only = make_agent([[call("cmd", 1, description="Post resolve UNC cmd", command=post_cmd, cwd=local_key)],
                           [say("done")]], bash_jobs=jobs_cfg, command_shell="cmd",
                          bash_timeout_s=10, name=f"postcmd{int(jobs_enabled)}")
    ps_only = make_agent([[call("powershell", 1, description="PowerShell UNC policy differs", command=post_cmd,
                                cwd=local_key)], [say("done")]], bash_jobs=jobs_cfg, command_shell="powershell",
                         bash_timeout_s=10, name=f"postps{int(jobs_enabled)}")
    boundary_calls.clear()
    assert cmd_only[0].submit("cmd post resolve")[0] == "replied"
    cmd_boundary = list(boundary_calls)
    boundary_calls.clear()
    assert ps_only[0].submit("ps post resolve")[0] == "replied"
    ps_boundary = list(boundary_calls)

    # * CMD rejects the resolved UNC before touching its filesystem boundary; PowerShell probes is_dir instead.
    assert cmd_boundary == []
    assert ("is_dir", str(resolved_unc)) in ps_boundary
    assert not post_marker.exists()
    cmd_errors = [row for row in journal(cmd_only[0], "tool_error") if row.get("tool") == "cmd"]
    ps_errors = [row for row in journal(ps_only[0], "tool_error") if row.get("tool") == "powershell"]
    assert len(cmd_errors) == 1 and cmd_errors[0]["error_kind"] == "invalid_args"
    assert len(ps_errors) == 1 and ps_errors[0]["error_kind"] == "invalid_args"
    assert not (cmd_only[0].h / "bash_jobs").exists() and not (ps_only[0].h / "bash_jobs").exists()


@pytest.mark.skipif(not WINDOWS, reason="Windows drive-relative path semantics")
def test_windows_drive_relative_cwd_rejected_for_all_shells(tmp_path, make_agent, shell):
    work = tmp_path / "s" / "work"
    rel = work / "valid-rel"
    rel.mkdir(parents=True)
    drive = work.drive.upper()[:2]
    other = "C:" if drive != "C:" else "D:"
    tool = tool_for(shell)
    bad_probe, bad_marker = write_cwd_probe(tmp_path / "probes", "drive_rel_bad")
    ok_probe, ok_marker = write_cwd_probe(tmp_path / "probes", "drive_rel_ok")
    def_probe, def_marker = write_cwd_probe(tmp_path / "probes", "drive_def_ok")
    bad_cmd = _quoted_py_path(shell, bad_probe)
    jobs_cfg = {"enabled": True, "auto_background": True}
    agent, srv = make_agent([
        [
            call(tool, 1, description="Drive colon folder", command=bad_cmd, cwd=drive + "folder", background=True),
            call(tool, 2, description="Drive colon alone", command=bad_cmd, cwd=drive, background=True),
            call(tool, 3, description="Other drive relative", command=bad_cmd, cwd=other + "other", background=True),
        ],
        [say("after bad")],
    ], bash_jobs=jobs_cfg, command_shell=shell, bash_timeout_s=10)

    assert agent.submit("Reject drive-relative cwd")[0] == "replied"

    assert not bad_marker.exists() and not (agent.h / "bash_jobs").exists()
    errors = {row["call_id"]: row for row in journal(agent, "tool_error") if row.get("tool") == tool}
    assert set(errors) == {f"call_{tool}_1", f"call_{tool}_2", f"call_{tool}_3"}
    assert all(row.get("error_kind") == "invalid_args" for row in errors.values())

    srv.script.extend([
        [call(tool, 4, description="Normal relative cwd", command=_quoted_py_path(shell, ok_probe), cwd="valid-rel")],
        [call(tool, 5, description="Default cwd", command=_quoted_py_path(shell, def_probe))],
        [say("after ok")],
    ])
    assert agent.submit("normal relative cwd still works")[0] == "replied"
    assert Path(ok_marker.read_text(encoding="utf-8")).resolve() == rel.resolve()
    assert Path(def_marker.read_text(encoding="utf-8")).resolve() == work.resolve()
    assert Path(agent.cfg["workdir"]).resolve() == work.resolve()
