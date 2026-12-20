"""R.3 headless Markdown: CommonMark fence boundaries, streaming chunks, CRLF and retry resets."""
from __future__ import annotations

import io

import pytest

from fakes import FakeResponses, say
from freehand import headless
from test_reborn_r3_cli import cli_env, configure_fake, run_cli

CASES = [
    ("tilde-fence-with-backticks",
     "~~~~markdown\n```\n\n**literal**\n\n```\n~~~~",
     ["**literal**"]),
    ("ordered-list-fence",
     "10. Example\n    Continuation\n    ```text\n    alpha\n\n    beta\n    ```\n",
     ["alpha", "beta"]),
    ("list-fence-indent",
     "- Example\n    ~~~markdown\n      ~~~\n\n  [ref]: /docs\n\n    ~~~\n",
     ["Example", "[ref]: /docs"]),
    ("list-blockquote-shift",
     "- Example\n  > ~~~markdown\n  > alpha\n  >\n> ~~~\n> [ref]: /docs\n>\n> ~~~\n",
     ["alpha", "[ref]: /docs"]),
    ("quote-tab-closer",
     "> ~~~markdown\n>\t  ~~~\n> [ref]: /docs\n>\n> ~~~\n",
     ["[ref]: /docs"]),
    ("list-quote-backticks",
     "- > ~~~markdown\n  > ```py\n  > print(1)\n  > ```\n  > [ref]: /docs\n  >\n"
     "  > **literal**\n  > ~~~\n",
     ["```py", "print(1)", "[ref]: /docs", "**literal**"]),
    ("indented-list-quote",
     "- Example\n    > ~~~markdown\n  > ```py\n  > print(1)\n  > ```\n  > [ref]: /docs\n  >\n"
     "  > **literal**\n  > ~~~\n",
     ["```py", "print(1)", "[ref]: /docs", "**literal**"]),
]


def render(text: str, *, chunk: int | None = None, crlf: bool = False) -> str:
    source = text.replace("\n", "\r\n") if crlf else text
    out = io.StringIO()
    renderer = headless.PlainEvents(out)
    pieces = [source] if chunk is None else [source[i:i + chunk] for i in range(0, len(source), chunk)]
    for piece in pieces:
        renderer("stream", {"event": "response.output_text.delta", "data": {"delta": piece}})
    renderer.finish()
    return out.getvalue()


def assert_literals(name: str, out: str, markers: list[str]) -> None:
    assert "\x1b" not in out, name
    for marker in markers:
        assert out.count(marker) == 1, (name, marker, out)
    positions = [out.index(marker) for marker in markers]
    assert positions == sorted(positions), (name, markers, out)
    if name == "tilde-fence-with-backticks" or any("```" in marker for marker in markers):
        assert out.count("```") == 2, (name, out)


@pytest.mark.parametrize(("name", "text", "markers"), CASES, ids=[case[0] for case in CASES])
def test_plain_events_keep_container_fences_literal_whole_chunks_and_crlf(name, text, markers):
    baseline = render(text)
    assert_literals(name, baseline, markers)
    for chunk in (1, 2, 3, 5):
        assert render(text, chunk=chunk) == baseline, (name, chunk)
    assert render(text, crlf=True) == baseline, (name, "crlf")


def test_plain_events_flush_paragraphs_and_closed_fences_immediately():
    buf = io.StringIO()
    renderer = headless.PlainEvents(buf)
    renderer("stream", {"event": "response.output_text.delta", "data": {"delta": "First paragraph.\n\n"}})
    assert "First paragraph." in buf.getvalue()
    renderer("stream", {"event": "response.output_text.delta",
                        "data": {"delta": "```text\nclosed fence line\n```\n"}})
    assert "closed fence line" in buf.getvalue()
    renderer("stream", {"event": "response.output_text.delta", "data": {"delta": "Last paragraph.\n\n"}})
    out = buf.getvalue()
    assert out.index("First paragraph.") < out.index("closed fence line") < out.index("Last paragraph.")
    assert out.count("closed fence line") == 1
    # ! An unclosed fence stays buffered until finish and still renders as literal code.
    renderer("stream", {"event": "response.output_text.delta", "data": {"delta": "```text\nopen line\n"}})
    renderer.finish()
    final = buf.getvalue()
    assert final.count("closed fence line") == 1 and final.count("open line") == 1


def test_backtick_fence_info_with_a_backtick_is_an_ordinary_paragraph():
    out = render("```bad`info\n**rendered**\n\n")
    assert "rendered" in out and "**rendered**" not in out


@pytest.mark.parametrize(("event", "payload"), [
    ("retry", {"reason": "temporary failure", "status": 503, "wait_s": 0.1, "attempt": 1,
               "detail": "upstream", "max_retries": 2}),
    ("transport_fallback", {"message": "switching transport", "detail": "connection reset"}),
], ids=["retry", "fallback"])
def test_retry_and_fallback_discard_partial_reply_after_an_output_block(event, payload):
    buf = io.StringIO()
    renderer = headless.PlainEvents(buf)
    renderer("stream", {"event": "response.output_text.delta", "data": {"delta": "Kept block.\n\n"}})
    renderer("stream", {"event": "response.output_text.delta",
                        "data": {"delta": "```text\nkept code\n```\n"}})
    assert "kept code" in buf.getvalue()
    renderer("stream", {"event": "response.output_text.delta",
                        "data": {"delta": "```python\ndropped partial"}})
    renderer(event, payload)
    renderer("stream", {"event": "response.output_text.delta", "data": {"delta": "Recovered answer.\n\n"}})
    renderer.finish()
    out = buf.getvalue()
    assert out.count("Kept block.") == 1 and out.count("kept code") == 1
    assert "dropped partial" not in out
    assert out.count("Recovered answer.") == 1
    assert out.index("kept code") < out.index("Recovered answer.")


def test_plain_events_keep_non_command_tool_output_literal():
    buf = io.StringIO()
    renderer = headless.PlainEvents(buf)
    renderer("tool_start", {"name": "view_image", "args": {"path": "shot.png"}})
    renderer("tool_end", {"name": "view_image", "args": {},
                          "result": "\x1b[2J**literal** [x](https://example.com/x)"})
    renderer.finish()
    out = buf.getvalue()
    assert out.count("**literal** [x](https://example.com/x)") == 1
    assert "literal (https://example.com/x)" not in out and "\x1b" not in out


@pytest.mark.parametrize(("name", "text", "markers"), CASES, ids=[case[0] for case in CASES])
def test_real_cli_print_keeps_container_fence_literals(tmp_path, isolated_home, name, text, markers):
    srv = FakeResponses([[say(text)]])
    try:
        configure_fake(srv.url)
        result = run_cli(tmp_path, cli_env(isolated_home), "-p", "show the block", "--no-tools", timeout=30)
    finally:
        srv.close()
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    err = result.stderr.decode("utf-8")
    assert_literals(name, err, markers)
    stdout = result.stdout.decode("utf-8").replace("\r\n", "\n")
    assert stdout.strip() == text.strip()
