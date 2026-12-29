"""C1 F1/F2 regressions: Web recovery shell validation and standalone/package context refresh shell lines."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import urllib.parse
import urllib.request

import pytest

from fakes import FakeResponses, call, make_session, say
from freehand import session


def _clean_env(home: Path, bash_path: Path) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items()
           if key.upper() not in {"OPENAI_API_KEY", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"}}
    env.pop("SHELL", None)
    env.update(FREEHAND_HOME=str(home), FREEHAND_BASH=str(bash_path), NO_PROXY="127.0.0.1")
    return env


def _stop_process(proc: subprocess.Popen, reader: threading.Thread | None = None) -> None:
    try:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
    finally:
        if reader is not None:
            reader.join(5)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()


def _start_web(work: Path, env: dict[str, str], stderr_path: Path, extra: list[str] | None = None):
    global_args = list(extra or [])
    argv = [sys.executable, "-m", "freehand", *global_args, "web", "--port", "0", "--json"]
    with stderr_path.open("wb") as stderr_file:
        proc = subprocess.Popen(argv, cwd=str(work), env=env, stdout=subprocess.PIPE, stderr=stderr_file)
        lines: list[bytes] = []
        reader = threading.Thread(target=lambda: lines.append(proc.stdout.readline()), daemon=True)
        reader.start()
        reader.join(20)
        if not lines or not lines[0]:
            _stop_process(proc, reader)
            pytest.fail("Web server did not announce its address")
        try:
            info = json.loads(lines[0].decode("utf-8"))
            url = info["url"]
            parsed = urllib.parse.urlsplit(url)
            has_token = bool(urllib.parse.parse_qs(parsed.query).get("token", [""])[0])
            assert parsed.hostname == "127.0.0.1" and parsed.port not in (None, 0) and has_token
        except BaseException:
            _stop_process(proc, reader)
            raise
    return proc, reader, url


def _workbench_health(url: str) -> dict:
    parsed = urllib.parse.urlsplit(url)
    token = urllib.parse.parse_qs(parsed.query)["token"][0]
    request = urllib.request.Request(
        f"http://{parsed.netloc}/api/workbench/health",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        health = json.loads(response.read())
    # * Windows venv launchers re-exec the interpreter, so health.pid is the child interpreter's PID.
    # * Binding comes from the token-authenticated listener announced on this process's stdout on a random port.
    assert type(health.get("pid")) is int and health["pid"] > 0
    return health


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows Web startup")
@pytest.mark.parametrize("extra", [[], ["--command-shell", "bash"]], ids=["default", "explicit-bash"])
def test_windows_web_broken_config_recovers_without_available_bash(tmp_path, extra):
    home = tmp_path / "home"
    work = tmp_path / "work"
    home.mkdir()
    work.mkdir()
    config_path = home / "config.json"
    original = b'{"command_shell": "bash", broken json'
    config_path.write_bytes(original)
    env = _clean_env(home, tmp_path / "missing-bash" / "bash.exe")

    proc, reader, url = _start_web(work, env, tmp_path / "web.stderr", extra)
    try:
        health = _workbench_health(url)
        assert Path(health["home"]).resolve() == home.resolve()
        assert health["config_ok"] is False
        assert health["config_error"]
        assert config_path.read_bytes() == original
    finally:
        _stop_process(proc, reader)


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows Web startup")
@pytest.mark.parametrize("mode", ["saved", "explicit"], ids=["unavailable-saved", "unavailable-explicit"])
def test_windows_web_valid_config_rejects_unavailable_shell(tmp_path, mode):
    home = tmp_path / "home"
    work = tmp_path / "work"
    home.mkdir()
    work.mkdir()
    # * For "explicit", a valid saved native shell must not excuse an unavailable explicit override.
    settings = {"command_shell": "bash" if mode == "saved" else "cmd", "model": "fake", "auth": "none"}
    config_path = home / "config.json"
    config_path.write_text(json.dumps(settings), encoding="utf-8")
    original = config_path.read_bytes()
    env = _clean_env(home, tmp_path / "missing-bash" / "bash.exe")
    extra = [] if mode == "saved" else ["--command-shell", "bash"]

    argv = [sys.executable, "-m", "freehand", *extra, "web", "--port", "0", "--json"]
    with (tmp_path / "web.stderr").open("wb") as stderr_file:
        proc = subprocess.Popen(argv, cwd=str(work), env=env, stdout=subprocess.PIPE, stderr=stderr_file)
        try:
            returncode = proc.wait(timeout=20)
        finally:
            _stop_process(proc)

    assert returncode != 0, "Web unexpectedly served or exited cleanly with an unavailable shell"
    assert config_path.read_bytes() == original


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows Web startup")
def test_windows_web_valid_config_with_native_shell_needs_no_bash(tmp_path, monkeypatch):
    home = tmp_path / "home"
    work = tmp_path / "work"
    home.mkdir()
    work.mkdir()
    config_path = home / "config.json"
    config_path.write_text(json.dumps({"command_shell": "cmd", "model": "fake", "auth": "none"}), encoding="utf-8")
    # * Materialize a modern config through the standard migrator so Web startup has nothing to rewrite.
    with monkeypatch.context() as mp:
        mp.setenv("FREEHAND_HOME", str(home))
        session.migrate_settings()
    original = config_path.read_bytes()
    env = _clean_env(home, tmp_path / "missing-bash" / "bash.exe")

    proc, reader, url = _start_web(work, env, tmp_path / "web.stderr")
    try:
        health = _workbench_health(url)
        assert Path(health["home"]).resolve() == home.resolve()
        assert health["config_ok"] is True
        assert config_path.read_bytes() == original
    finally:
        _stop_process(proc, reader)


def _item_text(item: dict) -> str:
    content = item.get("content", "")
    if isinstance(content, str):
        return content
    return "".join(part.get("text", "") for part in content if isinstance(part, dict))


def _environment_lines(text: str) -> list[str]:
    match = re.search(r"<environment>\n(.*?)\n</environment>", text, re.S)
    assert match is not None, f"No <environment> block in refreshed user item: {text[:400]!r}"
    return match.group(1).splitlines()


def test_standalone_refresh_context_keeps_environment_cwd_only(tmp_path):
    # * Harbor's standalone task context (ENV_NOTE) carries cwd only; refresh_context must not add a shell line.
    model = FakeResponses([[call("checkpoint", 1, action="compact", refresh_context=True)], [say("Done.")]])
    try:
        session_dir = make_session(tmp_path, model.url, checkpoint_tool={"enabled": True})
        home = tmp_path / "home"
        home.mkdir()
        env = _clean_env(home, tmp_path / "missing-bash" / "bash.exe")
        env["FREEHAND_SESSION"] = str(session_dir)
        result = subprocess.run(
            [sys.executable, "-I", str(session_dir / "src" / "agent.py")],
            cwd=str(tmp_path / "work"), env=env, capture_output=True, text=True, timeout=45,
        )
        assert result.returncode == 0, result.stderr
        items = json.loads((session_dir / "transcript.json").read_text(encoding="utf-8"))["items"]
        first_user = next(item for item in items if item.get("role") == "user")
        text = _item_text(first_user)
        assert _environment_lines(text) == [f"cwd: {tmp_path / 'work'}"]
        assert "Create hello.txt containing hello." in text
    finally:
        model.close()


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows command hosts")
@pytest.mark.parametrize("kind", ["powershell", "cmd"])
def test_package_native_shell_context_reports_shell_at_start_and_refresh(tmp_path, kind):
    home = tmp_path / "home"
    work = tmp_path / "work"
    home.mkdir()
    work.mkdir()
    model = FakeResponses([[call("checkpoint", 1, action="compact", refresh_context=True)], [say("Done.")]])
    try:
        (home / "config.json").write_text(json.dumps({
            "api_base": model.url, "model": "fake", "auth": "none", "session_titles": "off",
        }), encoding="utf-8")
        env = _clean_env(home, tmp_path / "missing-bash" / "bash.exe")
        result = subprocess.run(
            [sys.executable, "-m", "freehand", "--command-shell", kind, "-p", "Refresh context and finish."],
            cwd=str(work), env=env, capture_output=True, text=True, timeout=45,
        )
        assert result.returncode == 0, result.stderr
        assert len(model.requests) >= 2
        for request in (model.requests[0], model.requests[-1]):
            user_items = [item for item in request["input"] if item.get("role") == "user"]
            lines = _environment_lines(_item_text(user_items[0]))
            assert f"shell: {kind}" in lines
    finally:
        model.close()
