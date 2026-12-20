"""Unicode Markdown on the CLI and recovery after repeated stops during a command."""
from __future__ import annotations

from contextlib import closing

from fakes import FakeResponses, call, say
from freehand import cli, control, session
from waiting import wait_until


def test_cli_renders_cjk_markdown(tmp_path, monkeypatch, capsys):
    srv = FakeResponses([
        [say("你好，**世界** 🚀\n\n| 列一 | 列二 |\n|---|---|\n| 中文 | value |\n\n"
             "```python\ndef add(a, b):\n    return a + b\n```\n")],
    ])
    try:
        session.save_setting("api_base", srv.url)
        monkeypatch.chdir(tmp_path)
        assert cli.main(["-p", "请用中文回复"]) == 0
        out = capsys.readouterr().err
    finally:
        srv.close()
    assert "你好" in out and "return a + b" in out and "Traceback" not in out


def test_rapid_interrupt_during_running_command_stays_clean(tmp_path):
    script = [[call("bash", 1, command="sleep 30")], [say("Recovered cleanly.")]]
    with closing(FakeResponses(script)) as srv:
        session.save_setting("api_base", srv.url)
        with closing(control.Controller(session.create(tmp_path, interactive=True), tmp_path)) as c:
            c.send("run sleep")
            wait_until(lambda: c.agent._proc is not None, timeout=10, what="sleep process to start")
            c.interrupt()
            c.interrupt()
            wait_until(lambda: not c.busy, what="the interrupted command")
            c.send("are you still working?")
            wait_until(lambda: not c.busy, what="the reply after interruption")
            history = c.conversation()["history"]
            assert any(e.get("text") == "Recovered cleanly." for e in history) and "Traceback" not in str(history)
