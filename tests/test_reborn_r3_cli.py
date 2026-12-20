"""R.3 CLI: removed commands, headless data, plain streams, JSONL schema 1 and production HTML export."""
from __future__ import annotations

import json
import os
import shlex
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from fakes import FakeResponses, call, say
from freehand import session
from test_server import Client

ROOT = Path(__file__).resolve().parents[1]
SECRET = "R3_POSITIONAL_SECRET_7f3a1c9d"
MARKDOWN_REPLY = (
    "## Release summary\n\n"
    "| Item | Status |\n| --- | --- |\n| Alpha | done |\n| Beta | pending |\n\n"
    "See [docs](https://example.com/docs) for details.\n"
)


def cli_env(home: Path, *, clean: bool = False, **extra: object) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items()
           if key.upper() not in {"PYTHONPATH", "PYTHONUTF8", "PYTHONIOENCODING", "OPENAI_API_KEY",
                                  "FREEHAND_SESSION", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"}
           and not key.upper().endswith("_API_KEY")}
    env.update(FREEHAND_HOME=str(home), NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost",
               BROWSER=browser_neutralizer())
    if not clean:
        env["PYTHONPATH"] = str(ROOT / "src")
    env.update({key: str(value) for key, value in extra.items()})
    return env


def run_cli(cwd: Path, env: dict[str, str], *args: str, timeout: int = 40):
    return subprocess.run([sys.executable, "-m", "freehand", *args], cwd=cwd, env=env,
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)


def tree_bytes(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in sorted(root.rglob("*")) if path.is_file() and not path.name.endswith(".lock")}


def browser_neutralizer() -> str:
    # * A %s command makes any accidental webbrowser call run the test interpreter with -V and exit.
    return f"{shlex.quote(Path(sys.executable).as_posix())} -V %s"


def configure_fake(url: str) -> None:
    session.save_setting("api_base", url)
    session.save_setting("model", "fake")
    session.save_setting("auth", "none")
    session.save_setting("session_titles", "off")


INVALID_FORMS = [
    ("no-args", [], ()),
    ("positional-secret", [SECRET], (SECRET,)),
    ("continue-without-print", ["-c"], ()),
    ("resume-without-print", ["--resume", "20260101-000000-aaaaaa"], ()),
    ("resume-fork-without-print", ["--resume", "20260101-000000-aaaaaa", "--fork"], ()),
    ("removed-mcp", ["mcp"], ()),
    ("removed-mcp-add", ["mcp", "add", "c", "--", "echo", SECRET], (SECRET,)),
    ("removed-acp", ["acp"], ()),
]


@pytest.mark.parametrize(("name", "args", "secrets"), INVALID_FORMS,
                         ids=[case[0] for case in INVALID_FORMS])
def test_cli_invalid_forms_exit_2_without_echo_or_state_changes(tmp_path, isolated_home, name, args, secrets):
    isolated_home.mkdir(parents=True, exist_ok=True)
    (isolated_home / "config.json").write_bytes(b'{"model": "sentinel-model", "theme": "dark"}\n')
    before = tree_bytes(isolated_home)
    result = run_cli(tmp_path, cli_env(isolated_home), *args)
    assert result.returncode == 2, (name, result.stdout, result.stderr)
    assert result.stdout == b"", name
    err = result.stderr.decode("utf-8")
    for flag in ("web", "-p", "--resume"):
        assert flag in err, (name, err)
    for secret in secrets:
        assert secret not in err and secret.encode("utf-8") not in result.stdout, name
    assert tree_bytes(isolated_home) == before, name
    sessions = isolated_home / "sessions"
    assert not sessions.exists() or not any(sessions.iterdir()), name


def test_cli_continue_web_refuses_without_service_or_browser(tmp_path, isolated_home):
    isolated_home.mkdir(parents=True, exist_ok=True)
    (isolated_home / "config.json").write_bytes(b'{"model": "sentinel-model"}\n')
    before = tree_bytes(isolated_home)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = cli_env(isolated_home)
    try:
        result = run_cli(tmp_path, env, "--continue", "web", "--no-open", "--port", str(port), timeout=20)
    except subprocess.TimeoutExpired:
        pytest.fail("--continue web started the service instead of exiting 2")
    assert result.returncode == 2 and result.stdout == b""
    err = result.stderr.decode("utf-8")
    for flag in ("web", "-p", "--resume"):
        assert flag in err
    assert str(port) not in err
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.5)
        assert probe.connect_ex(("127.0.0.1", port)) != 0
    assert tree_bytes(isolated_home) == before
    sessions = isolated_home / "sessions"
    assert not sessions.exists() or not any(sessions.iterdir())


def test_cli_continue_web_invalid_port_hides_value_in_parser_error(tmp_path, isolated_home):
    isolated_home.mkdir(parents=True, exist_ok=True)
    (isolated_home / "config.json").write_bytes(b'{"model": "sentinel-model"}\n')
    before = tree_bytes(isolated_home)
    private = "R3_PRIVATE_PORT_4d2c8f"
    result = run_cli(tmp_path, cli_env(isolated_home), "--continue", "web", "--port", private, timeout=20)
    assert result.returncode == 2 and result.stdout == b""
    err = result.stderr.decode("utf-8")
    for flag in ("web", "-p", "--resume"):
        assert flag in err
    assert private not in err
    assert tree_bytes(isolated_home) == before
    sessions = isolated_home / "sessions"
    assert not sessions.exists() or not any(sessions.iterdir())


@pytest.mark.parametrize("task", ["mcp", "acp", "web", "/undo", "/model"])
def test_cli_print_treats_former_commands_as_exact_user_data(tmp_path, isolated_home, task):
    srv = FakeResponses([[say("model reply")]])
    try:
        configure_fake(srv.url)
        result = run_cli(tmp_path, cli_env(isolated_home), "-p", task, "--no-tools")
    finally:
        srv.close()
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    assert len(srv.requests) == 1
    text = srv.requests[0]["input"][0]["content"][0]["text"]
    assert text.endswith("\n\n" + task + "\n")
    assert result.stdout.decode("utf-8").strip() == "model reply"


def test_cli_print_and_resume_keep_unicode_carriage_return_and_plain_stderr(tmp_path, isolated_home):
    first_reply = (
        "# Заголовок 标题 **粗体**\n\n"
        "See [docs](https://example.com/docs) and <https://example.org/a>.\n"
        "Escaped \\*stars\\* &amp; &copy; 中.\n"
        "[Contact <a@example.com>](https://example.com/team)\n"
        "left\rright \x1b[2J\x1b]52;c;eA==\x07 end"
    )
    second_reply = "Second **answer** — 完成\n\n[done](https://example.com/second)"
    srv = FakeResponses([[say(first_reply)], [say(second_reply)]])
    try:
        configure_fake(srv.url)
        env = cli_env(isolated_home)
        first = run_cli(tmp_path, env, "-p", "first question", "--no-tools")
        assert first.returncode == 0, first.stderr.decode("utf-8", errors="replace")
        sessions = [path for path in (isolated_home / "sessions").iterdir() if path.is_dir()]
        assert len(sessions) == 1
        sid = sessions[0].name
        second = run_cli(tmp_path, env, "--resume", sid, "-p", "follow up", "--no-tools")
        assert second.returncode == 0, second.stderr.decode("utf-8", errors="replace")
    finally:
        srv.close()
    assert len(srv.requests) == 2
    users = [item["content"][0]["text"] for item in srv.requests[1]["input"] if item.get("role") == "user"]
    assert len(users) == 2 and users[0].endswith("first question\n") and users[1] == "follow up"
    assert [path.name for path in (isolated_home / "sessions").iterdir() if path.is_dir()] == [sid]

    out = first.stdout.decode("utf-8")
    assert "\x1b" not in out and "标题" in out and "**粗体**" in out
    assert "[docs](https://example.com/docs)" in out and "&amp;" in out
    assert "left\rright" in out
    err = first.stderr.decode("utf-8")
    assert "\x1b" not in err
    assert "docs (https://example.com/docs)" in err
    assert "https://example.org/a" in err and "<https://example.org/a>" not in err
    assert "*stars*" in err and "\\*stars\\*" not in err
    assert "©" in err and "中" in err and "&copy;" not in err and "&amp;" not in err
    assert "https://example.com/team" in err and "a@example.com" in err
    assert "<a@example.com>" not in err and "](" not in err
    assert "leftright" in err and " end" in err

    out2 = second.stdout.decode("utf-8")
    assert "\x1b" not in out2 and "**answer**" in out2 and "完成" in out2
    assert "[done](https://example.com/second)" in out2
    err2 = second.stderr.decode("utf-8")
    assert "Second answer — 完成" in err2 and "done (https://example.com/second)" in err2
    assert "**" not in err2


def test_cli_print_keeps_command_output_literal_and_renders_final_reply(tmp_path, isolated_home):
    # ! The expected output is split across argv values so the command echo cannot satisfy the result assertions.
    command = ("printf '%s%s %s%s\\033[2J\\n%s%s%s\\n' "
               "'**' 'literal**' '[x]' '(https://example.com/x)' 'R3_RAW_' 'COMMAND_' 'OUTPUT'")
    srv = FakeResponses([[call("bash", 1, command=command, description="print literal")],
                         [say("Done **bold**.")]])
    try:
        configure_fake(srv.url)
        result = run_cli(tmp_path, cli_env(isolated_home), "-p", "run the command")
    finally:
        srv.close()
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    assert result.stdout.decode("utf-8").strip() == "Done **bold**."
    err = result.stderr.decode("utf-8")
    assert "\x1b" not in err
    assert err.count("**literal** [x](https://example.com/x)") == 1
    assert err.count("R3_RAW_COMMAND_OUTPUT") == 1
    assert "literal (https://example.com/x)" not in err
    assert "Done bold." in err and "**bold**" not in err
    assert err.index("R3_RAW_COMMAND_OUTPUT") < err.index("Done bold.")


def test_cli_json_schema1_lines_raw_markdown_and_tool_data(tmp_path, isolated_home):
    reply = "# Report\n\n**value** [link](https://example.com/x) — 完成"
    srv = FakeResponses([
        [call("write_file", 1, description="write note", path="note.txt", content="**saved** data")],
        [say(reply)],
    ])
    try:
        configure_fake(srv.url)
        result = run_cli(tmp_path, cli_env(isolated_home), "-p", "write the note", "--json")
    finally:
        srv.close()
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    lines = [line for line in result.stdout.decode("utf-8").splitlines() if line.strip()]
    events = [json.loads(line) for line in lines]
    assert all(isinstance(event, dict) for event in events)
    assert events[0]["type"] == "session" and events[0]["schema"] == 1 and events[0]["resumed"] is False
    assert events[-1]["type"] == "result" and events[-1]["status"] == "done"
    assert events[-1]["summary"] == reply
    streamed = "".join(event["delta"] for event in events if event["type"] == "text")
    assert streamed == reply and "**value**" in streamed and "[link](" in streamed
    starts = [event for event in events if event["type"] == "tool_start"]
    ends = [event for event in events if event["type"] == "tool_end"]
    assert len(starts) == 1 and len(ends) == 1
    assert starts[0]["name"] == "write_file" and starts[0]["args"]["path"] == "note.txt"
    assert ends[0]["name"] == "write_file" and ends[0]["call_id"] == starts[0]["call_id"]
    assert ends[0]["ok"] is True and ends[0]["path"].endswith("note.txt")
    assert (tmp_path / "note.txt").read_text(encoding="utf-8") == "**saved** data"


def assert_export_html(page: str) -> None:
    assert page.startswith("<!doctype html>")
    assert "<h2>Release summary</h2>" in page
    assert "<table>" in page and "<th>Item</th>" in page and "<td>Alpha</td>" in page
    assert '<a href="https://example.com/docs">docs</a>' in page
    assert "## Release summary" not in page and "| Item | Status |" not in page


def packaging_cli() -> tuple[list[str], bool]:
    # * The QG may point this at a clean wheel environment; never borrow the live freehand on PATH.
    custom = os.environ.get("FREEHAND_R3_CLI")
    if custom:
        path = Path(custom)
        assert path.is_file(), "FREEHAND_R3_CLI must point to an existing freehand executable"
        return [str(path)], True
    return [sys.executable, "-m", "freehand"], False


def test_production_html_export_end_to_end(tmp_path, isolated_home):
    srv = FakeResponses([[say(MARKDOWN_REPLY)]])
    try:
        configure_fake(srv.url)
        command, is_clean = packaging_cli()
        env = cli_env(isolated_home, clean=is_clean)
        created = subprocess.run([*command, "-p", "summarize the release", "--no-tools"],
                                 cwd=tmp_path, env=env, stdin=subprocess.DEVNULL,
                                 capture_output=True, timeout=60)
    finally:
        srv.close()
    assert created.returncode == 0, created.stderr.decode("utf-8", errors="replace")
    sessions = [path.name for path in (isolated_home / "sessions").iterdir() if path.is_dir()]
    assert len(sessions) == 1
    sid = sessions[0]
    if os.name != "nt":
        exported = subprocess.run([*command, "sessions", "export", sid, "--html"], cwd=tmp_path, env=env,
                                  stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        assert exported.returncode == 0, exported.stderr.decode("utf-8", errors="replace")
        assert_export_html(exported.stdout.decode("utf-8"))
    else:
        unsupported = subprocess.run([*command, "sessions", "export", sid, "--html"], cwd=tmp_path, env=env,
                                     stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        assert unsupported.returncode == 2 and unsupported.stdout == b""
        client = Client(tmp_path / "server")
        try:
            headers, page = client.raw(f"/api/sessions/{sid}/export")
        finally:
            client.close()
        assert headers.get("Content-Type", "").startswith("text/html")
        assert_export_html(page.decode("utf-8"))
