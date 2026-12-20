"""File suggestions in the browser and the visibility of user-run commands."""
from __future__ import annotations

import subprocess

from fakes import FakeResponses, say
from freehand import control, session
from freehand.server import Hub
from waiting import wait_until


def test_file_index_in_a_repository_lists_tracked_and_untracked_but_not_ignored(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("out/\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("")
    (tmp_path / "src" / "domain.py").write_text("")
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "main.bin").write_text("")
    hub = Hub(tmp_path)
    files = hub.files(tmp_path, "")
    assert "src/main.py" in files and "out/main.bin" not in files
    assert hub.files(tmp_path, "main")[0] == "src/main.py"


def test_file_index_outside_git_skips_hidden_and_dependency_dirs(tmp_path):
    (tmp_path / "node_modules" / "x").mkdir(parents=True)
    (tmp_path / "node_modules" / "x" / "index.js").write_text("")
    (tmp_path / ".cache").mkdir()
    (tmp_path / ".cache" / "c.txt").write_text("")
    (tmp_path / "notes.md").write_text("")
    assert Hub(tmp_path).files(tmp_path, "") == ["notes.md"]


def test_bang_shares_output_and_double_bang_does_not(tmp_path):
    srv = FakeResponses([[say("Seen.")]])
    try:
        session.save_setting("api_base", srv.url)
        controller = control.Controller(session.create(tmp_path, interactive=True), tmp_path)
        try:
            assert controller.shell("echo visible-output")["shared"]
            assert "private-output" in controller.shell("echo private-output", share=False)["output"]
            controller.send("what did my command print?")
            wait_until(lambda: not controller.busy, what="the reply after the user commands")
        finally:
            controller.close()
    finally:
        srv.close()
    texts = [c.get("text", "") for i in srv.requests[0]["input"] if i.get("role") == "user" for c in i["content"]]
    assert any("$ echo visible-output\nvisible-output\n[exit 0]" in t for t in texts)
    assert not any("private-output" in t for t in texts)
