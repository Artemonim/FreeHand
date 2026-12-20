"""Session exports retain images, commands and historical journal entries."""
from __future__ import annotations

import json
import re

import pytest
from markdown_it import MarkdownIt

from fakes import FakeResponses, call, say
from freehand import export, session
from freehand.runtime.agent import Agent, image_part


@pytest.mark.parametrize("continued", [False, True])
def test_markdown_export_closes_a_command_that_never_received_a_result(tmp_path, continued):
    saved = session.create(tmp_path, interactive=True)
    (saved / "log").mkdir(exist_ok=True)
    (saved / ".state").mkdir(exist_ok=True)
    (saved / ".state" / "meta.json").write_text('{"model_calls": 1}')
    entries = [{"kind": "tool_call", "tool": "bash", "args": json.dumps({"command": "sleep 10"})}]
    if continued:
        entries += [{"kind": "interrupt"}, {"kind": "assistant", "text": "The command was stopped."}]
    (saved / "log" / "journal.jsonl").write_text("\n".join(json.dumps(item) for item in entries))
    tokens = MarkdownIt().parse(session.export_markdown(saved))
    code = [token.content for token in tokens if token.type == "fence"]
    assert code == ["$ sleep 10\n"]
    assert any(token.type == "inline" and "1 model calls" in token.content for token in tokens)
    if continued:
        assert any(token.type == "inline" and token.content == "The command was stopped." for token in tokens)


def test_html_export_has_messages_commands_output_and_images(tmp_path):
    srv = FakeResponses([[say("Let me check."), call("bash", 1, command="echo from-the-command")],
                         [say("All **good**.")]])
    try:
        session.save_setting("api_base", srv.url)
        d = session.create(tmp_path, interactive=True)
        agent = Agent(d)
        agent.start()
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        export.store_image(d, png)
        agent.submit("what is <here>?", [image_part(png)])
    finally:
        srv.close()
    page = export.export_html(d)
    assert page.startswith("<!doctype html>") and "what is &lt;here&gt;?" in page
    assert "Let me check." in page and "<strong>good</strong>" in page
    assert "echo from-the-command" in page and "from-the-command\n" not in page.split("<code>")[0]
    assert re.search(r"<pre class=\"out\">from-the-command</pre>", page)
    assert "data:image/png;base64," in page and "Model calls" in page


def test_replay_keeps_long_replies_and_pasted_context_tags(tmp_path):
    long_reply = "很长的回答。" * 400
    pasted = "这啥\n{\"input\": \"<context>x</context>\\n\\n本机有个项目\"}"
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
    assert [e["text"] for e in entries if e["kind"] == "user"][-1] == pasted
    # * Legacy journals truncate the escaped tool arguments at 3000 characters.
    old = json.dumps({"kind": "tool_call", "tool": "finish", "args": json.dumps({"summary": long_reply})[:3000],
                      "ts": 0, "turn": 1})
    (d / "log" / "journal.jsonl").write_text(old + "\n", encoding="utf-8")
    finish = {"type": "function_call", "call_id": "c1", "name": "finish",
              "arguments": json.dumps({"summary": long_reply})}
    (d / "transcript.json").write_text(json.dumps({"items": [finish]}), encoding="utf-8")
    restored = [e for e in export.timeline(d) if e["kind"] == "finish"][0]
    assert restored["summary"] == long_reply and not restored["partial"]
    (d / "transcript.json").write_text('{"items": []}', encoding="utf-8")
    cut = [e for e in export.timeline(d) if e["kind"] == "finish"][0]
    assert cut["partial"] and long_reply.startswith(cut["summary"]) and len(cut["summary"]) > 400
