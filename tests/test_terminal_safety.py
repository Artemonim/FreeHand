"""Terminal control sequences from the model or a command are shown as text, never acted on."""
from __future__ import annotations

import io

from fakes import FakeResponses, call, say
from freehand import cli, headless, session, textutil

CLEAR = "\x1b[2J"
CLIPBOARD = "\x1b]52;c;cGFzdGVk\x1b\\"
HYPERLINK = "\x1b]8;;https://evil.example\x1b\\"


def test_clean_keeps_text_newlines_and_tabs_but_no_terminal_sequences():
    assert textutil.clean(f"a{CLEAR}b{CLIPBOARD}c{HYPERLINK}link\x1b]8;;\x1b\\") == "abclink"
    assert textutil.clean("one\ntwo\tthree") == "one\ntwo\tthree"


def test_escapes_in_a_reply_and_a_command_are_shown_as_text(tmp_path, monkeypatch, capsys):
    srv = FakeResponses([
        [call("bash", 1, command="printf '\\033[2J\\033]52;c;cGFzdGVk\\033\\\\\\n'")],
        [say(f"A {CLEAR}reply {HYPERLINK}link")],
    ])
    try:
        session.save_setting("api_base", srv.url)
        monkeypatch.chdir(tmp_path)
        assert cli.main(["-p", "run it"]) == 0
        captured = capsys.readouterr()
    finally:
        srv.close()
    assert "\x1b" not in captured.err + captured.out
    assert "reply" in captured.err and "link" in captured.err


def test_a_link_in_a_reply_reads_as_its_words_and_address_not_as_escape_codes():
    buf = io.StringIO()
    render = headless.PlainEvents(buf)
    text = "See [the docs](https://example.com/docs) now."
    render("stream", {"event": "response.output_text.delta", "data": {"delta": text}})
    render.finish()
    assert "See the docs (https://example.com/docs) now." in buf.getvalue() and "\x1b" not in buf.getvalue()


def test_replies_have_no_padding_around_them():
    buf = io.StringIO()
    render = headless.PlainEvents(buf)
    text = "Intro.\n\n- a\n- b\n\n| x | y |\n|---|---|\n| 1 | 2 |\n"
    render("stream", {"event": "response.output_text.delta", "data": {"delta": text}})
    render.finish()
    lines = buf.getvalue().split("\n")
    assert lines[0] == " ├─ Intro." and all(line == line.rstrip() for line in lines)
    assert "\n\n\n" not in buf.getvalue()
