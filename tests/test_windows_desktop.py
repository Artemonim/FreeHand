"""Exercise the installed Electron app and its bundled Windows service on the packaging runner."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time

import pytest

from fakes import FakeResponses, call, say
from test_mcp import STDIO_SERVER
from freehand import daemon


pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or not os.environ.get("FREEHAND_WINDOWS_INSTALLER"),
    reason="requires the Windows installer produced by CI",
)


def launch_app(app, env):
    result = subprocess.run([str(app)], env=env, capture_output=True, timeout=90)
    if result.returncode != 0:
        pytest.fail(f"the installed Electron smoke exited with status {result.returncode}")
    report = None
    for line in result.stdout.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict) and "bridge" in value:
            report = value
    if not report:
        pytest.fail("the installed Electron smoke did not report its renderer state")
    assert all(report.get(key) is True for key in ("page", "ready", "signedIn"))
    assert report.get("bridge") == "function"


def test_installed_windows_desktop_runs_and_reuses_its_service(tmp_path):
    import _winapi

    installer = Path(os.environ["FREEHAND_WINDOWS_INSTALLER"]).resolve(strict=True)
    install = tmp_path / "Freehand 설치"
    # NSIS requires the unquoted /D value as the last argument, even when the path contains spaces.
    command = subprocess.list2cmdline([str(installer), "/S"]) + f" /D={install}"
    subprocess.run(command, executable=str(installer), check=True, timeout=120)
    app = install / "Freehand.exe"
    assert app.is_file()
    bundled = install / "resources" / "freehand" / "freehand.exe"
    assert bundled.is_file()

    work = tmp_path / "작업 폴더"
    home = tmp_path / "test-home"
    work.mkdir()
    home.mkdir()
    env = {key: value for key, value in os.environ.items() if key.upper() not in
           {"FREEHAND_BIN", "FREEHAND_DESKTOP_SHOT", "OPENAI_API_KEY", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"}}
    env.update(FREEHAND_HOME=str(home), FREEHAND_DESKTOP_SMOKE_HOME=str(home),
               FREEHAND_DESKTOP_SMOKE="1", NO_PROXY="127.0.0.1")
    state_file = home / "web.json"
    mcp_script = tmp_path / "stdio server.py"
    mcp_script.write_text(STDIO_SERVER, encoding="utf-8")

    def ask_for_tool(request):
        context = request["input"][0]["content"][0]["text"]
        invocation = f"{shlex.quote(str(bundled))} -m freehand mcp"
        assert "\n- desktop\n" in context and " mcp call <server>" in context
        cmd = f"{invocation} call desktop echo " + shlex.quote('{"text":"MCP in packaged app"}')
        return [call("bash", 1, command="printf installed > marker; " + cmd)]

    model = FakeResponses([ask_for_tool, [say("Packaged answer.")]])
    handle = None
    state = None
    try:
        config = {"api_base": model.url, "model": "fake", "auth": "none", "next_question": False,
                  "session_titles": "off",
                  "mcp_servers": {"desktop": {"command": sys.executable, "args": [str(mcp_script)]}}}
        (home / "config.json").write_text(json.dumps(config), encoding="utf-8")
        launch_app(app, env)
        state = json.loads(state_file.read_text(encoding="utf-8"))
        handle = _winapi.OpenProcess(0x00100001, False, state["pid"])
        if daemon.ping(state) is None:
            pytest.fail("the bundled Web service stopped when Electron exited")

        daemon._call(state, "/api/trust", {"cwd": str(work), "trusted": False})
        sid = daemon._call(state, "/api/sessions", {"cwd": str(work)})["id"]
        route = f"/api/sessions/{sid}"
        response = daemon._call(state, route + "/message", {"text": "Create a marker."})
        assert response["result"] == "started"
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            snapshot = daemon._call(state, route)
            if not snapshot["state"]["busy"]:
                break
            time.sleep(0.05)
        else:
            pytest.fail("the bundled service did not finish the fake model turn")
        assert (work / "marker").read_text(encoding="utf-8") == "installed"
        assert any(item.get("text") == "Packaged answer." for item in snapshot["history"])
        tool = next(item["output"] for item in model.requests[1]["input"] if item.get("type") == "function_call_output")
        assert "MCP in packaged app" in tool and "[exit 0" in tool

        launch_app(app, env)
        reused_pid = json.loads(state_file.read_text(encoding="utf-8"))["pid"]
        assert reused_pid == state["pid"]

        ready = work / "terminal-ready"
        (work / "terminal-child.py").write_text(
            "import os, time\nfrom pathlib import Path\n"
            "Path('terminal-pid.tmp').write_text(str(os.getpid()))\n"
            "os.replace('terminal-pid.tmp', 'terminal-ready')\ntime.sleep(60)\n", encoding="utf-8")
        terminal = "/api/workbench/terminal"
        command = f"{shlex.quote(Path(sys.executable).as_posix())} terminal-child.py"
        term = daemon._call(state, terminal, {"session": sid, "action": "start", "command": command})
        terminal_id = term["id"]
        terminal_child = None
        try:
            deadline = time.monotonic() + 15
            while not ready.is_file() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert ready.is_file(), "the bundled terminal did not start the command"
            terminal_child = _winapi.OpenProcess(0x00100000, False, int(ready.read_text(encoding="utf-8")))
        finally:
            try:
                daemon._call(state, terminal, {"session": sid, "id": terminal_id, "action": "close"})
                if terminal_child is not None:
                    assert _winapi.WaitForSingleObject(terminal_child, 5000) == 0
            finally:
                if terminal_child is not None:
                    _winapi.CloseHandle(terminal_child)

        daemon._call(state, "/api/shutdown", {})
        assert _winapi.WaitForSingleObject(handle, 10000) == 0
        assert not state_file.exists()
    finally:
        if handle is not None:
            try:
                if _winapi.WaitForSingleObject(handle, 0) != 0:
                    _winapi.TerminateProcess(handle, 1)
                    _winapi.WaitForSingleObject(handle, 5000)
            finally:
                _winapi.CloseHandle(handle)
        elif state_file.is_file():
            state = json.loads(state_file.read_text(encoding="utf-8"))
            try:
                daemon._call(state, "/api/shutdown", {})
            except OSError:
                pass
        model.close()
