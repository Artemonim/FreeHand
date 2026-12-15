"""The arrow-key picker, pasted text and images, the clipboard, Markdown without padding, and the HTML export."""
from __future__ import annotations

import base64
import io
import re
import subprocess
import sys
import threading

import pytest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console

from fakes import FakeResponses, call, say
from freehand import export, inputs, session, style, tui, ui

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
STYLE = style.pt_style(style.PALETTES["dark"])


def pick(keys, rows, **kw):
    with create_pipe_input() as inp:
        inp.send_text(keys)
        return tui.select("Pick", rows, style=STYLE, input=inp, output=DummyOutput(), **kw)


def test_select_moves_with_arrows_filters_by_typing_and_cancels():
    rows = [("one", "a"), ("two", "b"), ("three", "c")]
    assert pick("\x1b[B\r", rows) == 1
    assert pick("\x1b[B\x1b[B\x1b[B\x1b[A\r", rows) == 1
    assert pick("thr\r", rows) == 2
    assert pick("\x1b", rows) is None
    assert pick("\r", rows, initial=2) == 2


def test_pasted_text_and_images_become_placeholders_that_expand_when_sent(tmp_path):
    (tmp_path / "shot.png").write_bytes(PNG)
    app = ui.Interactive(session.create(tmp_path, interactive=True), tmp_path, pt_output=DummyOutput())
    long = "\n".join(f"line {i}" for i in range(30))
    token = app.on_paste(long)
    assert token == "[Pasted text #1 +30 lines] "
    assert app.on_paste("short paste") == "short paste"
    assert app.on_paste(f"'{tmp_path / 'shot.png'}'") == "[Image #1] "      # a dragged file
    app.images[2] = ("clipboard", PNG)
    text, images, labels, problems = app.compose(f"look {token}and [Image #1] [Image #2] [Image #9]")
    assert text.startswith("look line 0\n") and "line 29" in text and "[Image #1]" in text
    assert [label for label, _ in images] == ["shot.png", "clipboard"] and not problems
    assert labels[0].startswith("[Image #1] shot.png")


def test_invoking_a_skill_in_the_terminal_keeps_its_examples_out_of_composer_processing(tmp_path, isolated_home):
    skill = isolated_home / "skills" / "inspect-screen" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    (tmp_path / "example.png").write_bytes(PNG + b"example")
    shot = tmp_path / "mine.png"
    shot.write_bytes(PNG + b"actual attachment")
    pasted = "\n".join(f"Reproduction step {i}" for i in range(30))
    markdown = ('# Compare the screens\n\nExample reference: "example.png"\n\n'
                'Template: `[Pasted text #1 +30 lines]` or `</context>`\n')
    skill.write_text(f"---\ndescription: Check visual changes\n---\n{markdown}", encoding="utf-8")

    srv = FakeResponses([[say("Found the change.")]])
    try:
        session.save_setting("api_base", srv.url)
        d = session.create(tmp_path, interactive=True)
        out = io.StringIO()
        app = ui.Interactive(d, tmp_path, console=Console(file=out, width=100), pt_output=DummyOutput())
        app.handle(f"/inspect-screen {app.on_paste(pasted)}{app.on_paste(str(shot))}".strip())
        assert app.worker is not None
        app.worker.join(10)
        assert not app.worker.is_alive()
    finally:
        srv.close()

    content = srv.requests[0]["input"][0]["content"]
    text, image = content
    assert markdown in text["text"] and pasted in text["text"].split(markdown, 1)[1]
    assert image["type"] == "input_image"
    assert base64.b64decode(image["image_url"].split(",", 1)[1]) == shot.read_bytes()
    shown = next(event["text"] for event in export.timeline(d) if event["kind"] == "user")
    assert shown.startswith("/inspect-screen ") and pasted in shown and "example.png" not in shown
    assert session.info(d)["title"] == "/inspect-screen Reproduction step 0"
    assert "/inspect-screen" in out.getvalue() and "Compare the screens" not in out.getvalue()


@pytest.mark.parametrize("take_back", [False, True], ids=["failed-turn", "take-back"])
def test_terminal_recovers_identical_queued_skill_calls_after_a_skill_edit(tmp_path, isolated_home, take_back):
    skill = isolated_home / "skills" / "review-release" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    header = "---\ndescription: Review a release candidate\n---\n"
    skill.write_text(header + "Check the release notes.\n", encoding="utf-8")
    started = threading.Event()
    release = threading.Event()

    def reject(_request):
        started.set()
        assert release.wait(10)
        return "error", 400, {"error": {"type": "invalid_request_error", "message": "Invalid request"}}

    invocation = "/review-release v2"
    srv = FakeResponses([reject])
    try:
        session.save_setting("api_base", srv.url)
        d = session.create(tmp_path, interactive=True)
        app = ui.Interactive(d, tmp_path, console=Console(file=io.StringIO()), pt_output=DummyOutput())
        app.handle("Open the release checklist")
        assert started.wait(10)
        app.handle(invocation)
        skill.write_text(header + "Check the release manifest.\n", encoding="utf-8")
        app.handle(invocation)
        withdrawn = [app.take_back(), app.take_back()] if take_back else None
        release.set()
        assert app.worker is not None
        app.worker.join(10)
        assert not app.worker.is_alive()
    finally:
        release.set()
        srv.close()

    assert len(srv.requests) == 1
    recovered = withdrawn if withdrawn is not None else app.prefill.split("\n\n")
    assert recovered == [invocation, invocation]


def test_clipboard_image_on_macos(monkeypatch):
    def fake_run(args, **kw):
        if args[0] == "osascript" and "PNGf" in args[2]:
            path = re.search(r'POSIX file "(.*?)"', args[2]).group(1)
            open(path, "wb").write(PNG)
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(subprocess, "run", fake_run)
    assert inputs.clipboard_image() == PNG
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: subprocess.CompletedProcess(args, 0, b"", b""))
    assert inputs.clipboard_image() is None


def test_replies_have_no_padding_around_them():
    buf = io.StringIO()
    r = ui.Renderer(Console(file=buf, force_terminal=False, width=60))
    r.write("Intro.\n\n- a\n- b\n\n| x | y |\n|---|---|\n| 1 | 2 |\n", "text")
    r.close_line()
    lines = buf.getvalue().split("\n")
    assert lines[0] == " ├─ Intro." and all(line == line.rstrip() for line in lines)
    assert "\n\n\n" not in buf.getvalue()


def test_html_export_has_messages_commands_output_and_images(tmp_path):
    srv = FakeResponses([[say("Let me check."), call("bash", 1, command="echo from-the-command")], [say("All **good**.")]])
    try:
        session.save_setting("api_base", srv.url)
        d = session.create(tmp_path, interactive=True)
        app = ui.Interactive(d, tmp_path, pt_output=DummyOutput())
        app.send("what is <here>?", [("clipboard", PNG)])
    finally:
        srv.close()
    page = export.export_html(d)
    assert page.startswith("<!doctype html>") and "what is &lt;here&gt;?" in page
    assert "Let me check." in page and "<strong>good</strong>" in page
    assert "echo from-the-command" in page and "from-the-command\n" not in page.split("<code>")[0]
    assert re.search(r"<pre class=\"out\">from-the-command</pre>", page)
    assert "data:image/png;base64," in page and "Model calls" in page


def test_replay_keeps_long_replies_and_pasted_context_tags(tmp_path):
    import json
    long_reply = "很长的回答。" * 400                                         # far past the old 3000-character cut
    pasted = "这啥\n{\"input\": \"<context>x</context>\\n\\n本机有个项目\"}"
    from freehand.runtime.agent import Agent
    srv = FakeResponses([[say(long_reply)], [say("ok")]])
    try:
        session.save_setting("api_base", srv.url)
        d = session.create(tmp_path, interactive=True)
        agent = Agent(d)
        agent.start()
        agent.submit("first")
        agent.submit(pasted)
    finally:
        srv.close()
    entries = list(export.timeline(d))
    assert [e["text"] for e in entries if e["kind"] == "assistant"][0] == long_reply
    assert [e["text"] for e in entries if e["kind"] == "user"][-1] == pasted                # not cut at its </context>
    # a journal written before this version: the arguments' JSON cut at 3000 characters, Chinese escaped
    old = json.dumps({"kind": "tool_call", "tool": "finish", "args": json.dumps({"summary": long_reply})[:3000], "ts": 0, "turn": 1})
    (d / "log" / "journal.jsonl").write_text(old + "\n", encoding="utf-8")
    (d / "transcript.json").write_text(json.dumps({"items": [{"type": "function_call", "call_id": "c1", "name": "finish",
                                                              "arguments": json.dumps({"summary": long_reply})}]}),
                                       encoding="utf-8")
    restored = [e for e in export.timeline(d) if e["kind"] == "finish"][0]       # still whole in transcript.json
    assert restored["summary"] == long_reply and not restored["partial"]
    (d / "transcript.json").write_text('{"items": []}', encoding="utf-8")            # edited away by the model
    cut = [e for e in export.timeline(d) if e["kind"] == "finish"][0]
    assert cut["partial"] and long_reply.startswith(cut["summary"]) and len(cut["summary"]) > 400
    buf = io.StringIO()
    r = ui.Renderer(Console(file=buf, width=100))
    r.replay(cut)
    assert "not kept in the log" in buf.getvalue()


def _write_skill(root, name, description, body):
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "SKILL.md"
    path.write_text(f"---\nname: {name}\ndescription: {description}\n---\n{body}", encoding="utf-8")
    return path


def _interactive(tmp_path, srv, out=None):
    session.save_setting("api_base", srv.url)
    d = session.create(tmp_path, interactive=True)
    app = ui.Interactive(d, tmp_path, console=Console(file=out or io.StringIO(), width=100),
                         pt_output=DummyOutput())
    return d, app


def _finish(app):
    assert app.worker is not None
    app.worker.join(10)
    assert not app.worker.is_alive()


def test_a_skill_in_the_middle_of_a_terminal_message_keeps_its_examples_out_of_the_composer(
        tmp_path, isolated_home):
    skill = isolated_home / "skills" / "inspect-screen" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    (tmp_path / "example.png").write_bytes(PNG + b"example")
    shot = tmp_path / "mine.png"
    shot.write_bytes(PNG + b"actual attachment")
    pasted = "\n".join(f"Reproduction step {i}" for i in range(30))
    markdown = ('# Compare the screens\n\nExample reference: "example.png"\n\n'
                'Template: `[Pasted text #1 +30 lines]` or `</context>`\n')
    skill.write_text(f"---\ndescription: Check visual changes\n---\n{markdown}", encoding="utf-8")

    srv = FakeResponses([[say("Found the change.")]])
    try:
        out = io.StringIO()
        d, app = _interactive(tmp_path, srv, out)
        app.handle(f"Please /inspect-screen compare {app.on_paste(pasted)}{app.on_paste(str(shot))}".strip())
        _finish(app)
    finally:
        srv.close()

    content = srv.requests[0]["input"][0]["content"]
    sent = content[0]["text"]
    assert markdown in sent
    assert sent.index(markdown) < sent.index("Please /inspect-screen compare")
    assert pasted in sent
    images = [part for part in content if part.get("type") == "input_image"]
    assert len(images) == 1
    assert base64.b64decode(images[0]["image_url"].split(",", 1)[1]) == shot.read_bytes()
    shown = next(event["text"] for event in export.timeline(d) if event["kind"] == "user")
    assert shown.startswith("Please /inspect-screen compare ") and pasted in shown
    assert "<invoked_skill" not in shown and "example.png" not in shown
    assert session.info(d)["title"].startswith("Please /inspect-screen compare ")
    assert "<invoked_skill" not in out.getvalue() and "Compare the screens" not in out.getvalue()


def test_a_long_paste_with_an_inline_skill_invokes_it_once_and_keeps_the_pasted_text(tmp_path, isolated_home):
    skill = _write_skill(isolated_home / "skills", "deploy", "ship the release",
                         "# Deploy\n\nDeploy instructions.\n")
    body = "Use /deploy for staging\n" + "\n".join(f"paste line {i:02d} " + "x" * 50 for i in range(30))
    srv = FakeResponses([[say("ok")]])
    try:
        d, app = _interactive(tmp_path, srv)
        token = app.on_paste(body)
        assert token.startswith("[Pasted text #1")
        app.handle(token.strip())
        _finish(app)
    finally:
        srv.close()

    sent = srv.requests[0]["input"][0]["content"][0]["text"]
    assert sent.count('<invoked_skill name="deploy"') == 1
    assert str(skill) in sent and "Deploy instructions." in sent
    assert sent.endswith(body)
    shown = next(event["text"] for event in export.timeline(d) if event["kind"] == "user")
    assert shown == body and "<invoked_skill" not in shown


def test_a_retired_paste_id_is_not_reused_and_a_literal_placeholder_inside_a_later_paste_stays_literal(
        tmp_path, isolated_home):
    first_body = "\n".join(f"first-paste-line-{i}" for i in range(30))
    second_body = "[Pasted text #1 +30 lines]\n" + "\n".join(f"second-paste-line-{i}" for i in range(29))
    srv = FakeResponses([[say("first answer")], [say("second answer")]])
    try:
        d, app = _interactive(tmp_path, srv)
        first_token = app.on_paste(first_body)
        assert first_token == "[Pasted text #1 +30 lines] "
        app.handle(first_token.strip())
        _finish(app)
        assert 1 not in app.pastes
        second_token = app.on_paste(second_body)
        assert second_token == "[Pasted text #2 +30 lines] "
        assert app.for_history(second_token.strip()) == second_body
        assert first_body not in app.for_history(second_token.strip())
        app.handle(second_token.strip())
        _finish(app)
    finally:
        srv.close()

    last_user = [item for item in srv.requests[1]["input"] if item.get("role") == "user"][-1]
    sent = last_user["content"][0]["text"]
    assert sent == second_body and first_body not in sent
    shown = [event["text"] for event in export.timeline(d) if event["kind"] == "user"]
    assert shown == [first_body, second_body]


def test_an_unknown_leading_command_in_another_case_with_a_late_skill_is_not_sent(tmp_path, isolated_home):
    _write_skill(isolated_home / "skills", "deploy", "ship the release", "Deploy instructions.\n")
    srv = FakeResponses([])
    try:
        out = io.StringIO()
        _, app = _interactive(tmp_path, srv, out)
        for message in ("/Unknown please /deploy", "/QUIT now /deploy", "/HELP /deploy"):
            result = app.handle(message)
            assert result is None
            assert app.worker is None and app.turns_started == 0
            assert app.prefill == message and not srv.requests
        assert all(name in out.getvalue() for name in ("/Unknown", "/QUIT", "/HELP"))
    finally:
        srv.close()


def test_case_variant_leading_skill_and_builtin_commands_still_work(tmp_path, isolated_home):
    skill = _write_skill(isolated_home / "skills", "deploy", "ship the release", "Deploy instructions.\n")
    srv = FakeResponses([[say("deployed")], [say("initialized")]])
    try:
        d, app = _interactive(tmp_path, srv)
        for message in ("/Deploy", "/INIT"):
            app.handle(message)
            _finish(app)
    finally:
        srv.close()

    deployed = srv.requests[0]["input"][0]["content"][0]["text"]
    assert str(skill) in deployed and "Deploy instructions." in deployed and deployed.endswith("/Deploy")
    initialized = srv.requests[1]["input"][-1]["content"][0]["text"]
    assert "AGENTS.md" in initialized and "<invoked_skill" not in initialized
    shown = [event["text"] for event in export.timeline(d) if event["kind"] == "user"]
    assert shown == ["/Deploy", "/INIT"]


def test_a_fenced_template_with_a_skill_call_keeps_the_raw_display_in_history_and_markdown(
        tmp_path, isolated_home):
    _write_skill(isolated_home / "skills", "deploy", "ship the release", "Deploy instructions.\n")
    commands = isolated_home / "commands"
    commands.mkdir(parents=True)
    (commands / "guide.md").write_text(
        "---\ndescription: show a snippet\n---\nHere is a snippet:\n\n```sh\n$ARGUMENTS\n```\n", encoding="utf-8")
    srv = FakeResponses([[say("done")]])
    try:
        d, app = _interactive(tmp_path, srv)
        app.handle("/guide /deploy")
        _finish(app)
    finally:
        srv.close()

    sent = srv.requests[0]["input"][0]["content"][0]["text"]
    assert sent.count('<invoked_skill name="deploy"') == 1
    assert "Here is a snippet:" in sent and "```sh\n/deploy\n```" in sent
    user = next(event for event in export.timeline(d) if event["kind"] == "user")
    assert user["text"] == "/guide /deploy" and "<invoked_skill" not in user["text"]
    markdown = session.export_markdown(d)
    assert "/guide /deploy" in markdown and "<invoked_skill" not in markdown
    assert "Here is a snippet:" not in markdown
    assert session.info(d)["title"] == "/guide /deploy"
