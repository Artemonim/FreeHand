"""Native Windows command tools, exercised through the normal CLI."""
import json
import os
import subprocess
import sys

import pytest

from fakes import FakeResponses, call, default_tool_names, say
from freehand.runtime.winshell import quote_powershell


pytestmark = pytest.mark.skipif(os.name != "nt", reason="requires the native Windows command hosts")


@pytest.mark.parametrize(("kind", "major"), [("pwsh", 7), ("powershell", 5)])
def test_windows_powershell_round_trip_and_resume_keep_the_shell(tmp_path, kind, major):
    work = tmp_path / "작업 폴더 with spaces"
    work.mkdir()
    home = tmp_path / "freehand"
    home.mkdir()
    env = {key: value for key, value in os.environ.items()
           if key.upper() not in {"OPENAI_API_KEY", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"}}
    env.update(FREEHAND_HOME=str(home), FREEHAND_BASH="intentionally-missing.exe", NO_PROXY="127.0.0.1")
    native = quote_powershell(sys.executable)
    command = (
        "Set-Content -LiteralPath '한글 결과.txt' -Value '문장' -Encoding UTF8\n"
        "[Console]::Error.WriteLine('표준 오류')\n"
        "Write-Output \"major=$($PSVersionTable.PSVersion.Major)\"\n"
        f"$long = '{'한' * 14000}'\n"
        "Write-Output \"length=$($long.Length)\"\n"
        f"& {native} -c 'raise SystemExit(7)'\n"
        "exit $LASTEXITCODE"
    )
    model = FakeResponses([[call("powershell", 1, command=command)], [say("First answer.")], [say("Resumed.")]])

    def run(*args):
        return subprocess.run([sys.executable, "-m", "freehand", *args], cwd=work, env=env, capture_output=True,
                              timeout=45)

    try:
        config = {"api_base": model.url, "model": "fake", "auth": "none", "session_titles": "off"}
        (home / "config.json").write_text(json.dumps(config), encoding="utf-8")
        first = run("--command-shell", kind, "-p", "Run the PowerShell command.")
        assert first.returncode == 0, first.stderr.decode("utf-8")
        assert (work / "한글 결과.txt").read_text(encoding="utf-8-sig").strip() == "문장"
        saved, = (entry for entry in (home / "sessions").iterdir() if entry.is_dir())
        assert json.loads((saved / "config.json").read_text(encoding="utf-8"))["command_shell"] == kind

        resumed = run("--resume", saved.name, "--command-shell", "bash", "-p", "Continue.")
        assert resumed.returncode == 0, resumed.stderr.decode("utf-8")
        assert "Resumed." in resumed.stdout.decode("utf-8")
        assert all([tool["name"] for tool in request["tools"]] == default_tool_names("powershell")
                   for request in model.requests)
        assert "Tools: powershell, view_image." in model.requests[0]["instructions"]
        output = next(item["output"] for item in model.requests[1]["input"]
                      if item.get("type") == "function_call_output")
        assert "표준 오류" in output and f"major={major}" in output and "[exit 7" in output
        assert "length=14000" in output
    finally:
        model.close()


def test_windows_cmd_batch_round_trip_through_the_cli(tmp_path):
    work = tmp_path / "작업 폴더 with spaces"
    work.mkdir()
    home = tmp_path / "freehand"
    home.mkdir()
    env = {key: value for key, value in os.environ.items()
           if key.upper() not in {"OPENAI_API_KEY", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"}}
    env.update(FREEHAND_HOME=str(home), FREEHAND_BASH="intentionally-missing.exe", NO_PROXY="127.0.0.1")
    command = (
        'echo 한글>"한글 결과.txt"\n'
        'echo one ^& two\n'
        'for %%v in (first second) do @echo loop-%%v\n'
        'echo stderr marker 1>&2\n'
        'exit /b 8'
    )
    model = FakeResponses([[call("cmd", 1, command=command)], [say("CMD answer.")]])
    try:
        config = {"api_base": model.url, "model": "fake", "auth": "none", "session_titles": "off"}
        (home / "config.json").write_text(json.dumps(config), encoding="utf-8")
        argv = [sys.executable, "-m", "freehand", "--command-shell", "cmd", "-p", "Run the CMD command."]
        result = subprocess.run(argv, cwd=work, env=env, capture_output=True, timeout=45)
        assert result.returncode == 0, result.stderr.decode("utf-8")
        assert (work / "한글 결과.txt").read_text(encoding="utf-8").strip() == "한글"
        assert [tool["name"] for tool in model.requests[0]["tools"]] == default_tool_names("cmd")
        assert "Tools: cmd, view_image." in model.requests[0]["instructions"]
        output = next(item["output"] for item in model.requests[1]["input"]
                      if item.get("type") == "function_call_output")
        assert all(fragment in output for fragment in ("one & two", "loop-first", "loop-second", "stderr marker"))
        assert "[exit 8" in output
    finally:
        model.close()


@pytest.mark.parametrize("kind", ["pwsh", "powershell", "cmd"])
@pytest.mark.parametrize("stop", ["cancel", "timeout"])
def test_windows_native_shell_reaps_the_command_tree(tmp_path, kind, stop):
    import _winapi
    from concurrent.futures import ThreadPoolExecutor
    import time

    from freehand.runtime.agent import Agent, Cancelled

    directory = tmp_path / "session"
    directory.mkdir()
    config = {"command_shell": kind, "workdir": str(tmp_path), "bash_jobs": {"auto_background": False}}
    (directory / "config.json").write_text(json.dumps(config), encoding="utf-8")
    (tmp_path / "worker.py").write_text(
        "import os, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "Path('pids').write_text(f'{os.getpid()} {child.pid}', encoding='utf-8')\n"
        "Path('ready').touch()\n"
        "time.sleep(60)\n", encoding="utf-8")
    agent = Agent(directory)
    agent.load_config()
    command = (f'"{sys.executable}" worker.py' if kind == "cmd"
               else f"& {quote_powershell(sys.executable)} worker.py")
    pids_file = tmp_path / "pids"
    ready = tmp_path / "ready"
    handles = []
    with ThreadPoolExecutor(max_workers=1) as pool:
        timeout = 30 if stop == "cancel" else 6
        run = pool.submit(agent.tool_bash, {"command": command, "timeout_s": timeout}, 1)
        try:
            deadline = time.monotonic() + 12
            while not ready.is_file() and not run.done() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert ready.is_file(), "the native command did not start its child processes"
            pids = [int(value) for value in pids_file.read_text(encoding="utf-8").split()]
            assert len(pids) == 2 and len(set(pids)) == 2 and all(pid > 0 for pid in pids)
            for pid in pids:
                handles.append(_winapi.OpenProcess(0x00100000, False, pid))
            if stop == "cancel":
                agent.cancel()
                with pytest.raises(Cancelled):
                    run.result(timeout=8)
            else:
                assert f"[killed after {timeout}s timeout]" in run.result(timeout=10)
            for handle in handles:
                assert _winapi.WaitForSingleObject(handle, 3000) == 0
        finally:
            if not run.done():
                agent.cancel()
            for handle in handles:
                _winapi.CloseHandle(handle)


def test_windows_web_uses_the_selected_native_shell_from_settings(tmp_path, monkeypatch):
    from freehand import control, session

    home = tmp_path / "home"
    work = tmp_path / "web project"
    home.mkdir()
    work.mkdir()
    monkeypatch.setenv("FREEHAND_HOME", str(home))
    model = FakeResponses([[call("cmd", 1, command="echo browser command")], [say("Done.")]])
    try:
        session.save_setting("command_shell", "cmd")
        session.save_setting("api_base", model.url)
        session.save_setting("auth", "none")
        session.save_setting("model", "fake")
        session.save_setting("session_titles", "off")
        session.set_trust(work, False)
        directory = session.create(work, interactive=True, web=True)
        ctl = control.Controller(directory, work)
        assert ctl.send("Run a command.") == "started"
        ctl.worker.join(30)
        assert not ctl.worker.is_alive()
        assert [tool["name"] for tool in model.requests[0]["tools"]] == default_tool_names("cmd")
        output = next(item["output"] for item in model.requests[1]["input"]
                      if item.get("type") == "function_call_output")
        assert "browser command" in output and "[exit 0" in output
    finally:
        model.close()
