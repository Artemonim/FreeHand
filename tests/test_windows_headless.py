"""Native Windows coverage. The process and CLI tests use real Git Bash and an offline model."""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

from freehand.runtime import shellenv
from fakes import FakeResponses, call, say
from test_ci import _FakeDesktop, _windows_headless

pytestmark = pytest.mark.skipif(os.name != "nt", reason="requires native Windows")


def git_install(root: Path) -> Path:
    for item in ("cmd/git.exe", "bin/bash.exe", "usr/bin/bash.exe"):
        path = root / item
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    return root / "bin/bash.exe"


def test_windows_bash_override(tmp_path):
    override = tmp_path / "custom Bash" / "bash.exe"
    override.parent.mkdir()
    override.touch()
    fallback = git_install(tmp_path / "Program Files" / "Git")
    env = {"ProgramFiles": str(fallback.parents[2]), "FREEHAND_BASH": str(override)}
    assert shellenv.resolve_windows_bash(env) == str(override)
    assert shellenv.resolve_windows_bash({**env, "FREEHAND_BASH": ""}) == str(fallback)
    for value in ("bash.exe", str(tmp_path / "missing" / "bash.exe")):
        with pytest.raises(RuntimeError, match="FREEHAND_BASH"):
            shellenv.resolve_windows_bash({**env, "FREEHAND_BASH": value})


def test_windows_bash_discovery(tmp_path):
    windows = tmp_path / "Windows"
    system = windows / "System32"
    store = tmp_path / "WindowsApps"
    system.mkdir(parents=True)
    store.mkdir()
    (system / "bash.exe").touch()
    (store / "git.exe").touch()
    custom = git_install(tmp_path / "Custom Git")
    env = {"PATH": os.pathsep.join((str(system), str(store), "", str(custom.parents[1] / "cmd"))),
           "SystemRoot": str(windows)}
    assert shellenv.resolve_windows_bash(env) == str(custom)
    with pytest.raises(RuntimeError, match="FREEHAND_BASH"):
        shellenv.resolve_windows_bash({**env, "FREEHAND_BASH": str(system / "bash.exe")})
    with pytest.raises(RuntimeError, match="Git for Windows"):
        shellenv.resolve_windows_bash({"PATH": str(system)})


def test_windows_msys2_follows_git_bash_and_supplies_its_login_environment(tmp_path):
    root = tmp_path / "custom MSYS2"
    msys2 = root / "usr/bin/bash.exe"
    msys2.parent.mkdir(parents=True)
    for path in (msys2, msys2.with_name("msys-2.0.dll"), root / "msys2_shell.cmd"):
        path.touch()
    unrecognized = tmp_path / "unknown Bash"
    unrecognized.mkdir()
    (unrecognized / "bash.exe").touch()
    git = git_install(tmp_path / "Program Files/Git")
    env = {"PATH": os.pathsep.join((str(unrecognized), str(msys2.parent))), "ProgramFiles": str(git.parents[2])}
    assert shellenv.resolve_windows_bash(env) == str(git)
    assert shellenv.resolve_windows_bash({**env, "FREEHAND_BASH": str(msys2)}) == str(msys2)
    git.unlink()
    assert shellenv.resolve_windows_bash(env) == str(msys2)
    assert shellenv.windows_bash_environment(str(msys2), {"Msystem": "UCRT64", "EXTRA": "preserved"}) == {
        "EXTRA": "preserved", "MSYSTEM": "MSYS", "CHERE_INVOKING": "1", "MSYS2_PATH_TYPE": "inherit",
    }


def test_windows_msys2_agent_uses_native_paths_and_login_environment(tmp_path, cli_env):
    if os.environ.get("FREEHAND_TEST_MSYS2") != "1":
        pytest.skip("the MSYS2 CI leg sets FREEHAND_TEST_MSYS2")
    work = tmp_path / "작업 폴더 with spaces"
    work.mkdir()
    script = "from pathlib import Path; import sys; print(Path(sys.argv[1]).samefile(Path.cwd()))"
    native = f"{shlex.quote(Path(sys.executable).as_posix())} -c {shlex.quote(script)}"
    command = f"""printf '%s\\n' "$MSYSTEM"
{native} "$(pwd)"
printf '한글' > '작업 결과.txt'
printf 'stderr marker' >&2
exit 7"""
    model = FakeResponses([[call("bash", 1, command=command)], [say("done")]])
    try:
        config = {"api_base": model.url, "model": "fake", "auth": "none"}
        cli_settings(cli_env, **config)
        result = cli_run(work, cli_env, "-p", "Run the MSYS2 command")
        assert result.returncode == 0
        assert (work / "작업 결과.txt").read_text(encoding="utf-8") == "한글"
        tool = next(item["output"] for item in model.requests[1]["input"] if item.get("type") == "function_call_output")
        assert "MSYS\nTrue\nstderr marker" in tool.replace("\r\n", "\n") and "[exit 7" in tool
    finally:
        model.close()


def test_windows_win_bash_runs_after_msys2_with_its_own_flags(tmp_path, bash):
    if os.environ.get("FREEHAND_TEST_WIN_BASH") != "1":
        pytest.skip("the win-bash CI leg sets FREEHAND_TEST_WIN_BASH")
    win_bash = Path(bash)
    custom = tmp_path / "standalone MSYS2"
    msys2 = custom / "usr/bin/bash.exe"
    msys2.parent.mkdir(parents=True)
    for file in (msys2, msys2.with_name("msys-2.0.dll"), custom / "msys2_shell.cmd"):
        file.touch()
    git = git_install(tmp_path / "Program Files/Git")
    env = {"PATH": os.pathsep.join((str(win_bash.parent), str(msys2.parent))),
           "ProgramFiles": str(git.parents[2])}
    assert shellenv.resolve_windows_bash(env) == str(git)
    git.unlink()
    assert shellenv.resolve_windows_bash(env) == str(msys2)
    msys2.unlink()
    assert shellenv.resolve_windows_bash(env) == str(win_bash)
    assert shellenv.windows_bash_command(bash) == [bash, "-i"]
    assert shellenv.windows_bash_command(bash, "echo ready") == [bash, "-c", "echo ready"]


def test_windows_win_bash_executes_a_cli_model_tool_and_native_command(tmp_path, cli_env):
    if os.environ.get("FREEHAND_TEST_WIN_BASH") != "1":
        pytest.skip("the win-bash CI leg sets FREEHAND_TEST_WIN_BASH")
    work = tmp_path / "작업 폴더 with spaces"
    work.mkdir()
    script = "from pathlib import Path; Path('native marker.txt').write_text('from native')"
    native = f"{shlex.quote(Path(sys.executable).as_posix())} -c {shlex.quote(script)}"
    command = f"echo legacy > 'shell marker.txt'\n{native}\necho stderr marker >&2\nexit 7"
    model = FakeResponses([[call("bash", 1, command=command)], [say("done")]])
    try:
        cli_settings(cli_env, api_base=model.url, model="fake", auth="none")
        result = cli_run(work, cli_env, "-p", "Run the win-bash command")
        assert result.returncode == 0
        assert (work / "shell marker.txt").read_text(encoding="utf-8").strip() == "legacy"
        assert (work / "native marker.txt").read_text(encoding="utf-8") == "from native"
        tool = next(item["output"] for item in model.requests[1]["input"] if item.get("type") == "function_call_output")
        assert "stderr marker" in tool and "[exit 7" in tool
    finally:
        model.close()


@pytest.fixture
def bash():
    return shellenv.resolve_windows_bash(os.environ)


def test_windows_bash_command_round_trip(tmp_path, bash):
    from freehand.runtime import winprocess

    work = tmp_path / "한글 폴더"
    work.mkdir()
    python = shlex.quote(Path(sys.executable).as_posix())
    command = ("test ! -t 0 && ! read -r line || exit 8\n"
               "printf '%s\\n' '한글 \"quote\" \\path'\n"
               "git --version\n"
               f"{python} -c 'import sys; print(\"native stderr\", file=sys.stderr)'\n"
               "printf done > '파일 이름.txt'\n")
    log = tmp_path / "output"
    for code in (0, 7):
        with log.open("wb") as output:
            proc = winprocess.start_bash([bash, "-lc", command + f"exit {code}"], cwd=str(work),
                                         env=os.environ, output=output)
            try:
                assert proc.wait(10) == code
            finally:
                proc.close()
        result = log.read_text(encoding="utf-8")
        assert '한글 "quote" \\path' in result and "git version" in result and "native stderr" in result
        assert (work / "파일 이름.txt").read_text() == "done"


def test_windows_job_start_failure(tmp_path, bash, monkeypatch):
    from freehand.runtime import winprocess

    def fail(*args):
        return False

    monkeypatch.setattr(winprocess, "_create_process", fail)
    with (tmp_path / "log").open("wb") as output, pytest.raises(OSError, match="Git Bash"):
        winprocess.start_bash([bash, "-lc", "touch started"], cwd=str(tmp_path), env=os.environ, output=output)
    assert not (tmp_path / "started").exists()


def test_windows_bash_rejects_embedded_nul(tmp_path, bash):
    from freehand.runtime import winprocess

    with (tmp_path / "log").open("wb") as output:
        with pytest.raises(ValueError, match="NUL"):
            proc = winprocess.start_bash([bash, "-lc", "touch truncated\0; false"], cwd=str(tmp_path),
                                         env=os.environ, output=output)
            try:
                proc.wait(5)
            finally:
                proc.close()
    assert not (tmp_path / "truncated").exists()


def test_windows_job_in_parent_job(tmp_path, bash):
    from freehand.runtime import winprocess

    script = ("import os, sys\n"
              "from freehand.runtime.winprocess import start_bash\n"
              "with open('inner.log', 'wb') as output:\n"
              "    p = start_bash([sys.argv[1], '-lc', 'printf nested'],\n"
              "                   cwd=os.getcwd(), env=os.environ, output=output)\n"
              "    try: sys.exit(p.wait(10))\n"
              "    finally: p.close()\n")
    with (tmp_path / "outer.log").open("wb") as output:
        outer = winprocess.start_bash([sys.executable, "-c", script, bash], cwd=str(tmp_path),
                                      env=os.environ, output=output)
        try:
            assert outer.wait(15) == 0
        finally:
            outer.close()
    assert (tmp_path / "inner.log").read_text() == "nested"


def await_file(path, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.025)
    pytest.fail(f"{path.name} was not produced")


def test_windows_bash_leaves_detached_work_running(tmp_path, bash):
    from freehand.runtime import winprocess

    cmd = "nohup bash -c 'while [ ! -f release ]; do sleep 0.05; done; printf done > result' > task.log 2>&1 &"
    with (tmp_path / "log").open("wb") as output:
        proc = winprocess.start_bash([bash, "-lc", cmd], cwd=str(tmp_path), env=os.environ, output=output)
        try:
            assert proc.wait(5) == 0
            assert not (tmp_path / "result").exists()
        finally:
            proc.close()
            (tmp_path / "release").touch()
    await_file(tmp_path / "result")


def bash_agent(tmp_path, bash, monkeypatch):
    from freehand.runtime.agent import Agent

    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("FREEHAND_BASH", bash)
    agent = Agent(tmp_path / "session")
    agent.cfg["workdir"] = str(tmp_path)
    return agent


def test_bash_uses_parent_path_with_filtered_child_env(tmp_path, bash, monkeypatch):
    agent = bash_agent(tmp_path, bash, monkeypatch)
    monkeypatch.setenv("WINDOWS_TEST_TOKEN", "synthetic")
    for policy in ({"exclude": ["FREEHAND_BASH", "WINDOWS_TEST_TOKEN"]}, {"inherit": "none"}):
        agent.cfg["shell_environment_policy"] = policy
        result = agent.tool_bash({"command": 'test -z "$FREEHAND_BASH$WINDOWS_TEST_TOKEN" && printf clean'}, 1)
        assert result.startswith("clean\n[exit 0,")


@pytest.mark.parametrize("mode", ["timeout", "cancel", "cancel_during_start"])
def test_windows_bash_timeout_or_cancel(tmp_path, bash, monkeypatch, mode):
    import _winapi
    from freehand.runtime import winprocess
    from freehand.runtime.agent import Cancelled

    cancel = mode != "timeout"
    release = threading.Event()
    if mode == "cancel_during_start":
        start = winprocess.start_bash

        def start_then_wait_for_cancel(*args, **kwargs):
            proc = start(*args, **kwargs)
            release.wait(10)
            return proc

        monkeypatch.setattr(winprocess, "start_bash", start_then_wait_for_cancel)

    agent = bash_agent(tmp_path, bash, monkeypatch)
    agent.cfg["bash_jobs"]["auto_background"] = False
    script = ("import os, subprocess, sys, time\n"
              "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
              "with open('pids.tmp', 'w') as f: f.write(f'{os.getpid()} {p.pid}')\n"
              "os.replace('pids.tmp', 'ready')\n"
              "time.sleep(60)\n")
    (tmp_path / "child.py").write_text(script, encoding="utf-8")
    command = f"{shlex.quote(Path(sys.executable).as_posix())} child.py; exit $?"
    results = []

    def run():
        try:
            results.append(agent.tool_bash({"command": command, "timeout_s": 30 if cancel else 4}, 1))
        except Cancelled as error:
            results.append(error)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    handles = []
    try:
        await_file(tmp_path / "ready")
        for pid in (tmp_path / "ready").read_text().split():
            handles.append(_winapi.OpenProcess(0x00100000, False, int(pid)))
        deadline = time.monotonic() + (5 if cancel else 9)
        if cancel:
            agent.cancel()
            agent.cancel()
        release.set()
        worker.join(5)
        assert not worker.is_alive()
        for handle in handles:
            assert _winapi.WaitForSingleObject(handle, max(0, int((deadline - time.monotonic()) * 1000))) == 0
        if cancel:
            assert isinstance(results[0], Cancelled)
        else:
            assert "[killed after 4s timeout]" in results[0]
            assert agent.tool_bash({"command": "printf next"}, 2).startswith("next\n[exit 0,")
    finally:
        release.set()
        if worker.is_alive():
            agent.cancel()
            worker.join(5)
        for handle in handles:
            _winapi.CloseHandle(handle)


def test_windows_cancel_wins_before_background_handoff(tmp_path, bash, monkeypatch):
    import _winapi
    from freehand.runtime.agent import Cancelled

    agent = bash_agent(tmp_path, bash, monkeypatch)
    # * This race concerns a foreground shell releasing its own nohup child.
    agent.cfg["bash_jobs"]["auto_background"] = False
    (tmp_path / "worker.py").write_text(
        "import os, time\nwith open('pid.tmp', 'w') as f: f.write(str(os.getpid()))\n"
        "os.replace('pid.tmp', 'ready')\ntime.sleep(60)\n", encoding="utf-8")
    python = shlex.quote(Path(sys.executable).as_posix())
    command = (f"nohup {python} worker.py > worker.log 2>&1 &\n"
               "while [ ! -f release-wrapper ]; do sleep 0.03; done")
    cancel_started = threading.Event()
    release_cancel = threading.Event()
    stop = agent._stop_bash

    def delayed_stop(proc):
        if threading.current_thread() is canceler:
            cancel_started.set()
            release_cancel.wait(10)
        stop(proc)

    monkeypatch.setattr(agent, "_stop_bash", delayed_stop)
    results = []

    def run():
        try:
            agent.tool_bash({"command": command, "timeout_s": 15}, 1)
        except Cancelled as error:
            results.append(error)

    runner = threading.Thread(target=run, daemon=True)
    canceler = threading.Thread(target=agent.cancel, daemon=True)
    runner.start()
    handle = None
    try:
        await_file(tmp_path / "ready")
        handle = _winapi.OpenProcess(0x00100001, False, int((tmp_path / "ready").read_text()))
        canceler.start()
        assert cancel_started.wait(5)
        (tmp_path / "release-wrapper").touch()
        runner.join(5)
        assert not runner.is_alive() and results
        assert _winapi.WaitForSingleObject(handle, 1000) == 0
    finally:
        (tmp_path / "release-wrapper").touch()
        release_cancel.set()
        if canceler.ident is not None:
            canceler.join(5)
        runner.join(5)
        if handle is not None:
            if _winapi.WaitForSingleObject(handle, 0) != 0:
                _winapi.TerminateProcess(handle, 1)
            _winapi.CloseHandle(handle)


@pytest.fixture
def cli_env(tmp_path, bash):
    home = tmp_path / "한글 🔧 홈"
    home.mkdir()
    env = {k: v for k, v in os.environ.items()
           if k.upper() not in {"PYTHONUTF8", "PYTHONIOENCODING", "OPENAI_API_KEY", "FREEHAND_SESSION",
                                "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"}}
    return {**env, "FREEHAND_HOME": str(home), "FREEHAND_BASH": bash, "NO_PROXY": "127.0.0.1"}


def cli_run(cwd, env, *args, input=None):
    return subprocess.run([sys.executable, "-m", "freehand", *args], cwd=cwd, env=env,
                          input=input, capture_output=True, timeout=20)


def cli_settings(env, **settings):
    (Path(env["FREEHAND_HOME"]) / "config.json").write_text(json.dumps(settings), encoding="utf-8")


@pytest.mark.parametrize("mode", ["argument", "stdin", "json"])
def test_windows_cli_headless(tmp_path, cli_env, mode):
    output = "결과 🔧"
    prompt = "한글로 시작 🐚"
    model = FakeResponses([[call("bash", 1, command="printf 'tool 한글' > '작업 이름.txt'; cat '작업 이름.txt'")],
                           [say(output)]])
    try:
        cli_settings(cli_env, api_base=model.url, model="fake", auth="none", hooks={})
        args = ["-p", "-" if mode == "stdin" else prompt]
        if mode == "json":
            args.append("--json")
        result = cli_run(tmp_path, cli_env, *args, input=prompt.encode() if mode == "stdin" else None)
        assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
        assert (tmp_path / "작업 이름.txt").read_text(encoding="utf-8") == "tool 한글"
        assert len(model.requests) == 2 and prompt in str(model.requests[0]["input"])
        assert "tool 한글" in str(model.requests[1]["input"])
        if mode == "json":
            events = [json.loads(line) for line in result.stdout.decode("utf-8").splitlines()]
            assert events[-1]["type"] == "result" and events[-1]["summary"] == output
            assert output.encode() in result.stdout
        else:
            assert result.stdout.decode("utf-8").strip() == output
    finally:
        model.close()


def test_windows_bash_runs_long_utf8_script_from_native_workdir(tmp_path, cli_env):
    work = tmp_path / "작업 폴더 with spaces"
    work.mkdir()
    temp = tmp_path / "임시 폴더 with spaces"
    temp.mkdir()
    env = {**cli_env, "TEMP": str(temp), "TMP": str(temp), "TMPDIR": str(temp)}
    content = ("Keep 'quotes', \"double quotes\", $HOME, and 한글 verbatim.\n") * 1024
    command = ("cat > '파일 이름.txt' <<'END_OF_TEXT'\n" + content + "END_OF_TEXT\n"
               "printf 'long script complete\\n'; exit 7\n")
    assert len(command) > 40 * 1024
    model = FakeResponses([[call("bash", 1, command=command, description="Write the report")], [say("Done")]])
    try:
        cli_settings(env, api_base=model.url, model="fake", auth="none", command_shell="bash")
        result = cli_run(work, env, "-p", "Write the report")
        assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
        output = next(item["output"] for item in model.requests[1]["input"]
                      if item.get("type") == "function_call_output")
        assert "long script complete" in output and "[exit 7" in output
        assert (work / "파일 이름.txt").read_bytes() == content.encode("utf-8")
        assert not list(temp.iterdir())
    finally:
        model.close()


@pytest.mark.parametrize(("case", "expected"), [
    ("missing", "Git Bash not found"), ("invalid", "FREEHAND_BASH"),
    ("fork", "without --fork"),
    ("bare", "freehand -p"), ("update", "freehand -p"),
])
def test_windows_cli_preflight(tmp_path, cli_env, case, expected):
    model = FakeResponses([])
    try:
        settings = {"api_base": model.url, "model": "fake", "auth": "none"}
        args = ["-p", "task", "--json"]
        if case == "missing":
            for key in ("FREEHAND_BASH", "PATH", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "LOCALAPPDATA",
                        "SYSTEMDRIVE"):
                cli_env.pop(key, None)
        elif case == "invalid":
            cli_env["FREEHAND_BASH"] = "bash.exe"
        elif case == "fork":
            args.append("--" + case)
        elif case in {"bare", "update"}:
            args = ["update"] if case == "update" else []
        cli_settings(cli_env, **settings)
        result = cli_run(tmp_path, cli_env, *args)
        assert result.returncode == 2 and expected in result.stderr.decode("utf-8")
        assert not list((Path(cli_env["FREEHAND_HOME"]) / "sessions").glob("*"))
        assert not model.requests
        if "--json" in args:
            events = [json.loads(line) for line in result.stdout.decode("utf-8").splitlines()]
            assert len(events) == 1 and events[0]["type"] == "result" and events[0]["status"] == "error"
    finally:
        model.close()


def test_windows_doctor(tmp_path, cli_env):
    cli_env["HTTPS_PROXY"] = "http://synthetic:synthetic-password@localhost:1234"
    (Path(cli_env["FREEHAND_HOME"]) / "auth.json").write_text("{}", encoding="utf-8")
    result = cli_run(tmp_path, cli_env, "doctor")
    assert result.returncode == 0
    output = result.stdout.decode("utf-8")
    assert "✓" in output and cli_env["FREEHAND_BASH"] in output
    assert "OPENAI_API_KEY" in output and "chmod" not in output and "synthetic-password" not in output
    cli_env["FREEHAND_BASH"] = "bad path"
    result = cli_run(tmp_path, cli_env, "doctor")
    assert result.returncode == 1 and "FREEHAND_BASH" in result.stdout.decode("utf-8")
    for flag in ("--help", "--version"):
        assert cli_run(tmp_path, cli_env, flag).returncode == 0


def test_windows_cli_first_run_and_invalid_stdin(tmp_path, cli_env):
    result = cli_run(tmp_path, cli_env, "-p", "task", "--json")
    assert result.returncode == 2 and b"OPENAI_API_KEY" in result.stderr and b"freehand login" not in result.stderr
    assert json.loads(result.stdout)["status"] == "error"
    result = cli_run(tmp_path, cli_env, "-p", "-", "--json", input=b"\xff")
    assert result.returncode == 2 and b"UTF-8" in result.stderr
    assert json.loads(result.stdout)["status"] == "error"


def test_windows_git_inspection_uses_installed_git_and_decodes_unicode(tmp_path, cli_env):
    root = tmp_path / "저장소 🔧"
    child = root / "subdir"
    child.mkdir(parents=True)
    git = Path(cli_env["FREEHAND_BASH"]).parents[1] / "cmd/git.exe"
    subprocess.run([str(git), "init", "--quiet", str(root)], check=True, capture_output=True)
    probe = [sys.executable, "-c", "from pathlib import Path; from freehand.session import git_root; "
             "p = git_root(Path.cwd()); print(ascii(str(p)))"]
    for home in (root, child):
        if home == child:
            # A harmless native executable with the wrong interface stands in for a workspace-local git.exe.
            shutil.copyfile(Path(os.environ["SystemRoot"]) / "System32/where.exe", home / "git.exe")
        result = subprocess.run(probe, cwd=home, env=cli_env, capture_output=True, check=True)
        assert result.stdout.decode("ascii").strip() == ascii(str(root))
    doctor = cli_run(child, cli_env, "doctor")
    assert doctor.returncode == 0 and b"git version" in doctor.stdout


def test_windows_workspace_git_operations_never_run_local_git(tmp_path, bash, monkeypatch):
    from freehand.server import Hub
    from freehand.snapshots import Snapshots

    root = tmp_path / "workspace"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "freehand-home"))
    git = Path(bash).parents[1] / "cmd/git.exe"
    subprocess.run([str(git), "init", "--quiet"], check=True, capture_output=True)
    shutil.copyfile(Path(os.environ["SystemRoot"]) / "System32/where.exe", root / "git.exe")
    (root / ".gitignore").write_text("ignored.txt\ngit.exe\n", encoding="utf-8")
    (root / "ignored.txt").touch()
    (root / "한글🔧.txt").write_text("work", encoding="utf-8")
    files = Hub(root).files(root, ".txt")
    assert "한글🔧.txt" in files and "ignored.txt" not in files
    assert Snapshots(tmp_path, root).checkpoint("workspace")


def test_windows_kimi_diagnostic_keeps_prerequisite(tmp_path, cli_env):
    cli_env.pop("KIMI_CODE_API_KEY", None)
    cli_settings(cli_env, provider="openai-chat", api_base="https://api.kimi.ai/coding/v1",
                 model="k3.1-pro", api_key_env="KIMI_CODE_API_KEY")
    for args in (["doctor"], ["-p", "task"]):
        result = cli_run(tmp_path, cli_env, *args)
        assert b"KIMI_CODE_API_KEY" in result.stdout + result.stderr


@pytest.mark.parametrize("added_during_turn", [False, True])
def test_windows_hook_receives_json_and_blocks_command(tmp_path, cli_env, added_during_turn):
    config = {"hooks": {"pre_bash": ["cat > hook-input; printf '차단 사유' >&2; exit 9"]}}

    def add_hook(_request):
        if added_during_turn:
            cli_settings(cli_env, api_base=model.url, auth="none", **config)
        return [call("bash", 1, command="printf ran > command-marker")]

    model = FakeResponses([add_hook, [say("done")]])
    try:
        cli_settings(cli_env, api_base=model.url, auth="none", **({} if added_during_turn else config))
        result = cli_run(tmp_path, cli_env, "-p", "task")
        assert result.returncode == 0 and len(model.requests) == 2
        assert "차단 사유" in str(model.requests[1]["input"])
        hook = json.loads((tmp_path / "hook-input").read_text(encoding="utf-8"))
        assert hook["event"] == "pre_bash" and hook["command"] == "printf ran > command-marker"
        assert not (tmp_path / "command-marker").exists()
    finally:
        model.close()


def test_windows_hook_timeout_and_background_handoff(tmp_path, cli_env, monkeypatch):
    from freehand import hooks

    monkeypatch.setenv("FREEHAND_HOME", cli_env["FREEHAND_HOME"])
    monkeypatch.setenv("FREEHAND_BASH", cli_env["FREEHAND_BASH"])
    cli_settings(cli_env, hooks={"pre_bash": [{"command": "sleep 30", "timeout_s": 1}]})
    assert hooks.run_event("pre_bash", {}, tmp_path, blocking=True) == "hook timed out after 1s"
    cli_settings(cli_env, hooks={"post_bash": ["nohup bash -c 'sleep 0.5; touch hook-finished' &"]})
    assert hooks.run_event("post_bash", {}, tmp_path) is None
    await_file(tmp_path / "hook-finished")


def test_windows_user_shell_streams_and_can_be_cancelled(tmp_path, bash, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from freehand import user_shell

    monkeypatch.setenv("FREEHAND_BASH", bash)
    command = "printf '실시간'; printf ' stderr' >&2; sleep 30"
    processes, chunks = [], []
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(user_shell.run_shell, command, tmp_path, started=processes.append, output=chunks)
        try:
            deadline = time.monotonic() + 5
            while b"stderr" not in b"".join(chunks) and not result.done() and time.monotonic() < deadline:
                time.sleep(0.025)
            assert b"".join(chunks).decode("utf-8") == "실시간 stderr"
            assert not result.done()
        finally:
            if processes and not result.done():
                user_shell.stop_shell(processes[0])
        code, output = result.result(timeout=5)
    assert code != 0 and output == "실시간 stderr"
    assert user_shell.run_shell("exit 7", tmp_path) == (7, "")


def test_windows_foreground_web_starts_real_turns(tmp_path, cli_env):
    task = "touch ready; sleep 30; touch should-not-exist"
    model = FakeResponses([[call("bash", 1, command="printf native > web-marker")], [say("Done.")],
                           [call("bash", 1, command=task)], [say("Recovered.")]])
    web = None
    try:
        cli_settings(cli_env, api_base=model.url, model="fake", auth="none", next_question=False,
                     session_titles="off")
        web = subprocess.Popen([sys.executable, "-m", "freehand", "web", "--port", "0", "--json"],
                               cwd=tmp_path, env=cli_env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        launch = []
        read = threading.Thread(target=lambda: launch.append(web.stdout.readline()), daemon=True)
        read.start()
        read.join(10)
        assert launch and launch[0], "the Windows Web server never announced its address"
        url = urllib.parse.urlsplit(json.loads(launch[0])["url"])
        assert url.hostname == "127.0.0.1"
        token = urllib.parse.parse_qs(url.query)["token"][0]

        def request(path, body=None):
            data = json.dumps(body).encode() if body is not None else None
            headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
            req = urllib.request.Request(f"http://{url.netloc}{path}", data=data, headers=headers)
            with urllib.request.urlopen(req, timeout=5) as reply:
                return json.load(reply)

        def idle(at):
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                state = request(at)
                if not state["state"]["busy"]:
                    return state
                time.sleep(0.05)
            pytest.fail("the Windows Web session did not become idle")

        sid = request("/api/sessions", {"project": None})["id"]
        at = f"/api/sessions/{sid}"
        assert request(at + "/message", {"text": "Create a file."})["result"] == "started"
        state = idle(at)
        cwd = Path(state["state"]["cwd"])
        assert (cwd / "web-marker").read_text() == "native"
        assert any(item.get("text") == "Done." for item in state["history"])
        assert request(at + "/shell", {"command": "printf user", "share": False})["output"] == "user"
        assert request(at + "/message", {"text": "Wait for me."})["result"] == "started"
        await_file(cwd / "ready")
        request(at + "/interrupt", {})
        idle(at)
        assert request(at + "/message", {"text": "Carry on."})["result"] == "started"
        assert any(item.get("text") == "Recovered." for item in idle(at)["history"])
        assert not (cwd / "should-not-exist").exists()
        route = "/api/workbench/terminal"
        term = request(route, {"session": sid, "action": "start", "command": "touch user-terminal"})
        tid = term["id"]
        await_file(cwd / "user-terminal")
        other = request("/api/sessions", {"project": None})["id"]
        with pytest.raises(urllib.error.HTTPError) as error:
            request(route, {"session": other, "id": tid, "action": "input", "text": "bad\r"})
        assert error.value.code == 404
        assert request(route, {"session": sid, "id": tid, "action": "resize", "rows": 40, "cols": 110})["ok"]
        assert request(route, {"session": sid, "id": tid, "action": "close"})["ok"]
    finally:
        if web:
            web.terminate()
            web.communicate(timeout=8)
        model.close()


def test_windows_native_console_runs_and_resumes_a_session(tmp_path, cli_env):
    model = FakeResponses([[say("First reply.")], [say("Resumed reply.")]])
    try:
        cli_settings(cli_env, api_base=model.url, model="fake", auth="none", session_titles="off",
                     projects={str(tmp_path.resolve()): "trusted"})
        child = Path(__file__).with_name("windows_console_child.py")
        startup = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=subprocess.SW_HIDE)
        run = subprocess.run([sys.executable, str(child)], cwd=tmp_path, env=cli_env, capture_output=True,
                             startupinfo=startup, creationflags=subprocess.CREATE_NEW_CONSOLE, timeout=55)
        error_log = tmp_path / "cli-error.log"
        detail = error_log.read_bytes().decode("utf-8", "replace")[-1400:] if error_log.exists() else ""
        assert run.returncode == 0, (run.stderr.decode("utf-8", "replace"), detail)
        assert len(model.requests) == 2 and "First reply." in str(model.requests[1]["input"])
    finally:
        model.close()


def test_windows_headless_resume_respects_another_process_lock(tmp_path, cli_env):
    from freehand.runtime import filelock

    model = FakeResponses([[say("First reply.")], [say("Second reply.")], [say("Continued.")]])
    try:
        cli_settings(cli_env, api_base=model.url, model="fake", auth="none")
        assert cli_run(tmp_path, cli_env, "-p", "First prompt.").returncode == 0
        sessions = Path(cli_env["FREEHAND_HOME"]) / "sessions"
        root, = [item for item in sessions.iterdir() if item.is_dir()]
        with filelock.hold(filelock.session_lock_path(root)):
            busy = cli_run(tmp_path, cli_env, "--resume", root.name, "--json", "-p", "Wait.")
            assert busy.returncode == 2 and b"already running" in busy.stderr
            assert json.loads(busy.stdout.splitlines()[-1])["status"] == "error"
            assert len(model.requests) == 1
        resume = cli_run(tmp_path, cli_env, "--resume", root.name, "-p", "Second prompt.")
        assert resume.returncode == 0 and b"Second reply." in resume.stdout
        cont = cli_run(tmp_path, cli_env, "--continue", "-p", "Third prompt.")
        assert cont.returncode == 0 and b"Continued." in cont.stdout
        assert [item for item in sessions.iterdir() if item.is_dir()] == [root]
        assert "Second reply." in str(model.requests[2]["input"])
    finally:
        model.close()


def test_windows_background_web_is_reused_by_concurrent_launches(tmp_path, cli_env):
    from concurrent.futures import ThreadPoolExecutor

    from freehand import daemon

    state_file = Path(cli_env["FREEHAND_HOME"]) / "web.json"
    with ThreadPoolExecutor(max_workers=2) as pool:
        launches = [pool.submit(cli_run, tmp_path, cli_env, "web", "--background") for _ in range(2)]
        results = [item.result(timeout=22) for item in launches]
    try:
        assert all(item.returncode == 0 for item in results), "a Windows Web launcher failed"
        addresses = [json.loads(item.stdout) for item in results]
        if addresses[0]["url"] != addresses[1]["url"]:
            pytest.fail("the launchers started different Web servers")
        assert sorted(item["reused"] for item in addresses) == [False, True]
        state = json.loads(state_file.read_text(encoding="utf-8"))
        if daemon.ping(state) is None:
            pytest.fail("the Windows Web server did not answer")
    finally:
        if state_file.is_file():
            state = json.loads(state_file.read_text(encoding="utf-8"))
            daemon._call(state, "/api/shutdown", {})
    deadline = time.monotonic() + 8
    while state_file.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not state_file.exists()


def test_windows_integrated_terminal_input_resize_interrupt_and_close(tmp_path, bash, monkeypatch):
    from freehand.terminals import Terminal

    monkeypatch.setenv("FREEHAND_BASH", bash)
    work = tmp_path / "한글 terminal"
    work.mkdir()
    terminal = Terminal(work, "owner")

    def wait_output(value, after=0, timeout=8, *, required=True):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = terminal.read(after)
            if value in state["output"]:
                return state
            if state["exit"] is not None:
                break
            time.sleep(0.03)
        if required:
            pytest.fail(f"terminal output did not contain {value!r}: {terminal.read(after)['output'][-500:]!r}")
        return None

    try:
        terminal.write("printf 'pty-%s\\n' 한글; touch local\r")
        state = wait_output("pty-한글")
        await_file(work / "local")
        assert state["owner"] == "owner" and state["cwd"] == str(work)
        terminal.resize(34, 92)
        # * Readline can drop initial input during resize. Only a standalone reply confirms command execution.
        deadline = time.monotonic() + 8
        attempt = 0
        while time.monotonic() < deadline:
            attempt += 1
            after = terminal.read()["cursor"]
            token = f"rsync-{os.getpid()}-{attempt}"
            terminal.write("\x03")
            terminal.write(f"echo {token}\r")
            found = wait_output("\r\n" + token + "\r\n", after, timeout=2, required=False)
            if found is not None:
                break
        else:
            pytest.fail("terminal did not become ready after resize")
        cursor_after_sync = terminal.read()["cursor"]
        terminal.write("printf 'size-%s\\n' \"$(stty size)\"\r")
        state = wait_output("size-34 92", cursor_after_sync)
        terminal.write("printf 'start-%s\\n' wait; sleep 30; touch unexpected\r")
        state = wait_output("start-wait", state["cursor"])
        terminal.write("\x03")
        state = wait_output("$ ", state["cursor"])
        terminal.write("printf 'ready-%s\\n' again\r")
        wait_output("ready-again", state["cursor"])
        assert not (work / "unexpected").exists()
        terminal.write("exit 7\r")
        assert terminal.process.wait(timeout=8) == 7
    finally:
        terminal.close()
        terminal.close()


def test_windows_integrated_terminal_close_reaps_native_children(tmp_path, bash, monkeypatch):
    import _winapi

    from freehand.terminals import Terminal

    monkeypatch.setenv("FREEHAND_BASH", bash)
    (tmp_path / "child.py").write_text(
        "import os, time\nfrom pathlib import Path\n"
        "Path('pid.tmp').write_text(str(os.getpid()))\nos.replace('pid.tmp', 'ready')\ntime.sleep(60)\n",
        encoding="utf-8")
    terminal = Terminal(tmp_path, "owner")
    handle = None
    try:
        terminal.write(f"{shlex.quote(Path(sys.executable).as_posix())} child.py\r")
        await_file(tmp_path / "ready")
        handle = _winapi.OpenProcess(0x00100000, False, int((tmp_path / "ready").read_text()))
        terminal.close()
        assert _winapi.WaitForSingleObject(handle, 1000) == 0
    finally:
        terminal.close()
        if handle is not None:
            _winapi.CloseHandle(handle)


@pytest.mark.parametrize("shell", ["cmd", "powershell", "pwsh", "bash"])
def test_windows_starts_from_four_shells(tmp_path, cli_env, shell):
    model = FakeResponses([[call("bash", 1, command="printf yes > ran")], [say("done")]])
    cli_env["FREEHAND_TEST_PYTHON"] = Path(sys.executable).as_posix() if shell == "bash" else sys.executable

    def invoke(command):
        if shell == "cmd":
            args = ["cmd.exe", "/d", "/c", f'call "%FREEHAND_TEST_PYTHON%" -m freehand {command}']
        elif shell == "bash":
            args = [cli_env["FREEHAND_BASH"], "-lc", f'"$FREEHAND_TEST_PYTHON" -m freehand {command}']
        else:
            script = f"& $env:FREEHAND_TEST_PYTHON -m freehand {command}; exit $LASTEXITCODE"
            args = [shell + ".exe", "-NoProfile", "-NonInteractive", "-Command", script]
        # Use cmd's own command string parsing for the text following /c.
        cmdline = f"{subprocess.list2cmdline(args[:-1])} {args[-1]}" if shell == "cmd" else args
        return subprocess.run(cmdline, cwd=tmp_path, env=cli_env, capture_output=True, timeout=25)

    try:
        cli_settings(cli_env, api_base=model.url, model="fake", auth="none")
        doctor = invoke("doctor")
        assert doctor.returncode == 0 and b"doctor (win32," in doctor.stdout, doctor.stderr
        run = invoke("-p task")
        assert run.returncode == 0 and run.stdout.strip() == b"done", run.stderr
        assert (tmp_path / "ran").read_text() == "yes"
    finally:
        model.close()


@pytest.mark.parametrize("kind", ["bash", "pwsh", "powershell", "cmd"])
def test_windows_console_ctrl_c(tmp_path, cli_env, kind):
    child = """\
import os, subprocess, sys, time
grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
with open('pids.tmp', 'w') as output:
    output.write(f'{os.getpid()} {grandchild.pid}')
os.replace('pids.tmp', 'ready')
time.sleep(60)
"""
    console = """\
import _winapi, ctypes, subprocess, sys, time
from ctypes import wintypes
from pathlib import Path

# Windows sends Ctrl+C to the console, including this supervisor. Only the CLI should handle it.
callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)(lambda code: True)
kernel = ctypes.WinDLL('kernel32', use_last_error=True)
assert kernel.SetConsoleCtrlHandler(callback, True)
cli = subprocess.Popen([sys.executable, '-m', 'freehand', '-p', 'interrupt task'])
ready = Path('ready')
handles = []
try:
    deadline = time.monotonic() + 12
    while not ready.exists() and time.monotonic() < deadline:
        assert cli.poll() is None
        time.sleep(0.02)
    handles = [_winapi.OpenProcess(0x00100000, False, int(pid)) for pid in ready.read_text().split()]
    deadline = time.monotonic() + 5
    assert kernel.GenerateConsoleCtrlEvent(0, 0)
    assert cli.wait(timeout=5) == 130
    for handle in handles:
        assert _winapi.WaitForSingleObject(handle, max(0, int((deadline - time.monotonic()) * 1000))) == 0
    print('Ctrl+C: exit 130; process tree stopped')
finally:
    if cli.poll() is None:
        cli.kill()
        cli.wait()
    for handle in handles:
        _winapi.CloseHandle(handle)
"""
    (tmp_path / "child.py").write_text(child, encoding="utf-8")
    (tmp_path / "console.py").write_text(console, encoding="utf-8")
    if kind == "bash":
        command = f"{shlex.quote(Path(sys.executable).as_posix())} child.py; exit $?"
        tool = "bash"
    elif kind == "cmd":
        command = f'"{sys.executable}" child.py'
        tool = "cmd"
    else:
        from freehand.runtime.winshell import quote_powershell

        command = f"& {quote_powershell(sys.executable)} child.py"
        tool = "powershell"
    model = FakeResponses([[call(tool, 1, command=command, timeout_s=40)], [say("next succeeded")]])
    try:
        cli_settings(cli_env, api_base=model.url, model="fake", auth="none", command_shell=kind)
        startup = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=subprocess.SW_HIDE)
        supervisor = Path(__file__).with_name("windows_console_child.py")
        run = subprocess.run([sys.executable, str(supervisor), "--ctrl-c"], cwd=tmp_path, env=cli_env,
                             capture_output=True, startupinfo=startup, creationflags=subprocess.CREATE_NEW_CONSOLE,
                             timeout=25)
        assert run.returncode == 0, (run.stdout, run.stderr)
        assert b"Ctrl+C: exit 130; process tree stopped" in run.stdout
        following = cli_run(tmp_path, cli_env, "-p", "next task")
        assert following.returncode == 0 and following.stdout.strip() == b"next succeeded"
    finally:
        model.close()


def test_window_guard_short_run_checks_final_sample(monkeypatch):
    wh = _windows_headless()
    root = os.getpid()
    desktop = _FakeDesktop(root)
    monkeypatch.setattr(wh, "Win32Desktop", lambda: desktop)
    with pytest.raises(wh.HeadlessError) as error:
        with wh.monitor():
            desktop.replace(windows={(40, root)})
    assert str(root) in str(error.value)
    clean = _FakeDesktop(root)
    monkeypatch.setattr(wh, "Win32Desktop", lambda: clean)
    with wh.monitor():
        pass


def test_window_guard_final_sample_win32_failure_fails_closed(monkeypatch):
    wh = _windows_headless()
    root = os.getpid()
    desktop = _FakeDesktop(root)
    monkeypatch.setattr(wh, "Win32Desktop", lambda: desktop)
    with pytest.raises((OSError, wh.HeadlessError)):
        with wh.monitor():
            desktop.replace(error=OSError(5, "denied"))


def test_window_guard_cli_preserves_clean_exit_code(monkeypatch, capsys):
    wh = _windows_headless()
    root = os.getpid()
    monkeypatch.setattr(wh, "Win32Desktop", lambda: _FakeDesktop(root))
    monkeypatch.setattr(sys, "argv", ["windows_headless.py", "--", sys.executable, "-c",
                                      "raise SystemExit(7)"])
    assert wh.main() == 7
    assert capsys.readouterr().err == ""


def test_window_guard_cli_rejects_visible_window_without_leaking_argv(monkeypatch, capsys):
    wh = _windows_headless()
    root = os.getpid()
    desktop = _FakeDesktop(root, reveal_after=1)
    monkeypatch.setattr(wh, "Win32Desktop", lambda: desktop)
    secret = "TOKEN_SENTINEL_9f3a"
    monkeypatch.setattr(sys, "argv", ["windows_headless.py", "--", sys.executable, "-c",
                                      "pass", f"--secret={secret}"])
    assert wh.main() == 1
    captured = capsys.readouterr()
    assert secret not in captured.out and secret not in captured.err
    assert str(root) in captured.err


def test_window_guard_cli_hides_command_and_os_error_details(monkeypatch, capsys):
    wh = _windows_headless()
    root = os.getpid()
    secret = "TOKEN_SENTINEL_9f3a"
    errno = 5
    desktop = _FakeDesktop(root, error=OSError(errno, f"C:\\private\\{secret}"))
    monkeypatch.setattr(wh, "Win32Desktop", lambda: desktop)
    monkeypatch.setattr(sys, "argv", ["windows_headless.py", "--", sys.executable, "-c",
                                      "pass", secret])
    assert wh.main() == 1
    captured = capsys.readouterr()
    assert secret not in captured.out and secret not in captured.err
    # * The error code is a fact; the surrounding wording is not part of the contract.
    assert str(errno) in captured.err


def _fake_windows_headless(real_path):
    return """
import importlib.util
import os

_spec = importlib.util.spec_from_file_location("_real_windows_headless", {real!r})
_real = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_real)
HeadlessError = _real.HeadlessError
WindowGuard = _real.WindowGuard
monitor = _real.monitor
main = _real.main


class Win32Desktop:
    def parents(self):
        root = os.getpid()
        return 10**12, {{root: os.getppid()}}

    def created(self, pid):
        return 100 if pid == os.getpid() else None

    def visible_windows(self):
        windows = {{(1, 999)}}
        if os.path.exists(os.environ["FAKE_WINDOW_SIGNAL"]):
            windows.add((4242, os.getpid()))
        return windows
""".format(real=real_path)


@pytest.mark.parametrize("forbidden", [False, True])
def test_window_guard_nested_pytest_exit_code_for_visible_windows(tmp_path, forbidden):
    project = tmp_path / "project"
    project.mkdir()
    (project / "conftest.py").write_text(Path(__file__).with_name("conftest.py").read_text(encoding="utf-8"),
                                          encoding="utf-8")
    real = (Path(__file__).resolve().parents[1] / "tools" / "ci" / "windows_headless.py").as_posix()
    (project / "windows_headless.py").write_text(_fake_windows_headless(real), encoding="utf-8")
    (project / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    signal = project / "visible-window"
    pid_file = project / "pid.txt"
    lines = [
        "import os",
        "from pathlib import Path",
        "def test_nested():",
        "    Path('ran').write_text('1', encoding='utf-8')",
        "    Path(os.environ['NESTED_PID']).write_text(str(os.getpid()), encoding='utf-8')",
    ]
    if forbidden:
        lines.extend([
            "    Path(os.environ['FAKE_WINDOW_SIGNAL']).write_text('visible', encoding='utf-8')",
        ])
    (project / "test_nested.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
    env = {**os.environ, "FAKE_WINDOW_SIGNAL": str(signal), "NESTED_PID": str(pid_file),
           "PYTHONPATH": str(project)}
    env.pop("PYTEST_ADDOPTS", None)
    result = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                             str(project / "test_nested.py")],
                            cwd=project, env=env, capture_output=True, text=True, timeout=60)
    output = result.stdout + result.stderr
    assert (project / "ran").is_file(), output
    assert pid_file.is_file(), output
    if forbidden:
        assert result.returncode == 1, output
        assert pid_file.read_text(encoding="utf-8") in output
    else:
        assert result.returncode == 0, output
