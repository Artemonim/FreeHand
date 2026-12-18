"""Chat Completions DSML tool calls: both response paths, argument rules, and stream suppression."""
from __future__ import annotations

import io
import json
from types import SimpleNamespace

import pytest

from fake_providers import FakeChat
from fakes import load_runtime, make_session, meta, transcript
from freehand.runtime import providers


BAR = "\uff5c"
OPEN = "<" + BAR + "DSML" + BAR
CLOSE = "</" + BAR + "DSML" + BAR
START = OPEN + " calls>"
END = CLOSE + " calls>"
MISSING_OPEN_START = BAR + "DSML" + BAR + " calls>"
TRUNCATED_OPEN = OPEN[:-1]
TRUNCATED_CLOSE = CLOSE[:-1]


def block(*invokes: tuple[str, list[tuple[str, str, str]]]) -> str:
    """Build a DSML calls block from (tool name, [(parameter, "true"|"false", value), ...])."""
    parts = [START]
    for name, params in invokes:
        parts.append(f'{OPEN} invoke name="{name}">')
        for key, string_attr, value in params:
            parts.append(f'{OPEN} parameter name="{key}" string="{string_attr}">{value}')
            parts.append(f"{CLOSE} parameter>")
        parts.append(f"{CLOSE} invoke>")
    parts.append(END)
    return "".join(parts)


MISSING_OPEN_BLOCK = (
    MISSING_OPEN_START
    + f'{OPEN} invoke name="bash">'
    + f'{OPEN} parameter name="command" string="true">echo hi'
    + f"{CLOSE} parameter>"
    + f"{CLOSE} invoke>"
    + END
)


def text_of(content) -> str:
    """Visible text of a string or chat content parts."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and part.get("type") in ("text", "output_text")
        )
    return ""


def json_payload(content, tool_calls=None) -> dict:
    message = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return {
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": "tool_calls" if tool_calls else "stop",
            }
        ]
    }


def read_json(content, agent=None, tool_calls=None) -> dict:
    payload = json_payload(content, tool_calls)
    return providers.Chat().read_reply(payload, agent)["output"]


def stream_lines(deltas: list[dict], finish: str = "stop") -> list[bytes]:
    lines = []
    for delta in deltas:
        chunk = {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
        lines.append(b"data: " + json.dumps(chunk).encode("utf-8") + b"\n\n")
    final = {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}
    lines.append(b"data: " + json.dumps(final).encode("utf-8") + b"\n\n")
    lines.append(b"data: [DONE]\n\n")
    return lines


def read_stream(deltas: list[dict], items=None, finish: str = "stop") -> tuple[dict, list[tuple[str, dict]]]:
    events: list[tuple[str, dict]] = []
    agent = SimpleNamespace(
        items=list(items or []),
        _on_stream=lambda kind, data: events.append((kind, data)),
    )
    out = providers.Chat().read_stream(io.BytesIO(b"".join(stream_lines(deltas, finish))), agent)
    return out["output"], events


def output_deltas(events: list[tuple[str, dict]]) -> list[str]:
    return [data["delta"] for kind, data in events if kind == "response.output_text.delta"]


def assert_no_dsml_in_text(text: str) -> None:
    assert "DSML" not in text
    assert BAR not in text


def assert_calls(calls: list[dict], expected: list[tuple[str, dict]]) -> None:
    assert [call["type"] for call in calls] == ["function"] * len(expected)
    assert [call["function"]["name"] for call in calls] == [name for name, _ in expected]
    assert [json.loads(call["function"]["arguments"]) for call in calls] == [
        args for _, args in expected
    ]
    ids = [call["id"] for call in calls]
    assert all(isinstance(call_id, str) and call_id for call_id in ids)
    assert len(set(ids)) == len(ids)


HISTORY = [
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "call_0", "type": "function", "function": {"name": "bash", "arguments": "{}"}}],
    },
    {"role": "tool", "tool_call_id": "call_0", "content": "ok"},
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}],
    },
    {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
]


def test_non_stream_parses_dsml_calls_with_argument_rules():
    content = (
        "Before "
        + block(
            (
                "subagent_wait",
                [
                    ("wait_for", "true", "first"),
                    ("wait_for", "true", "second"),
                    ("timeout", "false", "5"),
                ],
            ),
            (
                "bash",
                [
                    ("command", "true", "echo hi"),
                    ("limit", "false", "5"),
                    ("raw", "false", "{not json"),
                    ("flag", "false", "true"),
                    ("nothing", "false", "null"),
                    ("config", "false", '{"a": [1, 2]}'),
                ],
            ),
        )
        + " After"
    )
    out = read_json(content, agent=SimpleNamespace(items=HISTORY))
    assert_calls(
        out["tool_calls"],
        [
            ("subagent_wait", {"wait_for": "second", "timeout": 5}),
            (
                "bash",
                {
                    "command": "echo hi",
                    "limit": 5,
                    "raw": "{not json",
                    "flag": True,
                    "nothing": None,
                    "config": {"a": [1, 2]},
                },
            ),
        ],
    )
    assert [call["id"] for call in out["tool_calls"]] == ["call_2", "call_3"]
    visible = text_of(out["content"])
    assert "Before" in visible and "After" in visible
    assert visible == visible.rstrip()
    assert_no_dsml_in_text(visible)


def test_non_stream_dsml_only_has_empty_content_like_a_structured_call():
    content = block(("bash", [("command", "true", "echo hi")]))
    out = read_json(content)
    assert out["content"] == ""
    assert_calls(out["tool_calls"], [("bash", {"command": "echo hi"})])
    assert out["tool_calls"][0]["id"] == "call_0"


@pytest.mark.parametrize(
    "content",
    [
        "Visible " + START + f'{OPEN} invoke name="bash">' + f'{OPEN} parameter name="command" string="true">echo',
        "Visible "
        + START
        + f'{OPEN} invoke name="bash">'
        + f'{OPEN} parameter name="command" string="maybe">echo'
        + f"{CLOSE} parameter>"
        + f"{CLOSE} invoke>"
        + END
        + " After",
        "Visible "
        + START
        + f'{OPEN} invoke name="bash">'
        + f'{OPEN} parameter name="command" string="true">echo'
        + f"{CLOSE} parameter>"
        + END
        + " After",
    ],
)
def test_non_stream_malformed_or_unclosed_dsml_is_hidden(content):
    out = read_json(content)
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert "Visible" in visible
    assert visible == visible.rstrip()
    assert_no_dsml_in_text(json.dumps(out["content"], ensure_ascii=False))


def test_non_stream_missing_open_angle_malformed_wrapper_is_hidden_without_a_call():
    out = read_json("Before " + MISSING_OPEN_BLOCK + " After")
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert "Before" in visible and "After" in visible
    assert visible == visible.rstrip()
    assert_no_dsml_in_text(json.dumps(out["content"], ensure_ascii=False))


@pytest.mark.parametrize("tail", ["\n", " \n", "\r\n"])
@pytest.mark.parametrize("marker", [TRUNCATED_OPEN, TRUNCATED_CLOSE])
def test_non_stream_truncated_marker_with_whitespace_is_suppressed(marker, tail):
    out = read_json("Visible " + marker + tail)
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert visible.strip() == "Visible"
    assert_no_dsml_in_text(str(out["content"]))


@pytest.mark.parametrize("text", ["5 < 7 and x<y", "a < b", "<div>kept</div>", "plain text"])
def test_non_stream_ordinary_angle_brackets_stay_unchanged(text):
    out = read_json(text)
    assert "tool_calls" not in out
    assert out["content"] == text


def test_non_stream_structured_tool_calls_win_and_suppress_dsml():
    structured = [
        {
            "id": "structured_1",
            "type": "function",
            "function": {"name": "bash", "arguments": '{"command": "ls"}'},
        }
    ]
    content = "Before " + block(("view_image", [("path", "true", "pic.png")])) + " After"
    out = read_json(content, tool_calls=structured)
    assert out["tool_calls"] == structured
    visible = text_of(out["content"])
    assert "Before" in visible and "After" in visible
    assert_no_dsml_in_text(json.dumps(out["content"], ensure_ascii=False))


def test_non_stream_list_content_parts_parse_dsml_across_text_parts():
    content = "Intro " + block(
        ("bash", [("command", "true", "echo hi")]),
        ("subagent_wait", [("wait_for", "false", "5")]),
    ) + " Outro"
    parts = []
    for index in range(0, len(content), 24):
        parts.append({"type": "text", "text": content[index : index + 24]})
    out = read_json(parts)
    assert_calls(
        out["tool_calls"],
        [("bash", {"command": "echo hi"}), ("subagent_wait", {"wait_for": 5})],
    )
    visible = text_of(out["content"])
    assert "Intro" in visible and "Outro" in visible
    assert_no_dsml_in_text(json.dumps(out["content"], ensure_ascii=False))


def test_non_stream_ordinary_list_content_parts_are_preserved():
    parts = [
        {"type": "text", "text": "Hello "},
        {"type": "text", "text": "a < b"},
        {"type": "text", "text": "!", "cache_control": {"type": "ephemeral"}},
    ]
    out = read_json(parts)
    assert "tool_calls" not in out
    assert out["content"] == parts


def test_stream_parses_split_dsml_calls_without_leaking_markup():
    content = (
        "Before "
        + block(
            (
                "subagent_wait",
                [("wait_for", "true", "first"), ("wait_for", "true", "second")],
            ),
            (
                "bash",
                [("command", "true", "echo hi"), ("count", "false", "2")],
            ),
        )
        + " After"
    )
    chunks = ["Before "]
    rest = content[len(chunks[0]) :]
    chunks += [rest[index : index + 4] for index in range(0, len(rest), 4)]
    out, events = read_stream(
        [{"content": chunk} for chunk in chunks],
        items=HISTORY,
        finish="tool_calls",
    )
    assert_calls(
        out["tool_calls"],
        [
            ("subagent_wait", {"wait_for": "second"}),
            ("bash", {"command": "echo hi", "count": 2}),
        ],
    )
    assert [call["id"] for call in out["tool_calls"]] == ["call_2", "call_3"]
    visible = text_of(out["content"])
    assert "Before" in visible and "After" in visible
    assert visible == visible.rstrip()
    assert_no_dsml_in_text(json.dumps(out["content"], ensure_ascii=False))
    deltas = output_deltas(events)
    assert "".join(deltas) == visible
    for delta in deltas:
        assert_no_dsml_in_text(delta)


def test_stream_dsml_only_has_empty_content_like_a_structured_call():
    content = block(("bash", [("command", "true", "echo hi")]))
    out, events = read_stream([{"content": content}], finish="tool_calls")
    assert out["content"] == ""
    assert_calls(out["tool_calls"], [("bash", {"command": "echo hi"})])
    assert out["tool_calls"][0]["id"] == "call_0"
    assert "".join(output_deltas(events)) == ""


@pytest.mark.parametrize(
    "content",
    [
        "Visible " + START + f'{OPEN} invoke name="bash">',
        "Visible "
        + START
        + f'{OPEN} invoke name="bash">'
        + f'{OPEN} parameter name="command" string="maybe">echo'
        + f"{CLOSE} parameter>"
        + f"{CLOSE} invoke>"
        + END
        + " After",
        "Visible "
        + START
        + f'{OPEN} invoke name="bash">'
        + f'{OPEN} parameter name="command" string="true">echo'
        + f"{CLOSE} parameter>"
        + END
        + " After",
    ],
)
def test_stream_malformed_or_unclosed_dsml_is_not_emitted_or_kept(content):
    chunks = [content[index : index + 6] for index in range(0, len(content), 6)]
    out, events = read_stream([{"content": chunk} for chunk in chunks], finish="stop")
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert "Visible" in visible
    assert visible == visible.rstrip()
    assert_no_dsml_in_text(json.dumps(out["content"], ensure_ascii=False))
    emitted = output_deltas(events)
    assert "".join(emitted) == visible
    for delta in emitted:
        assert_no_dsml_in_text(delta)


def test_stream_missing_open_angle_malformed_wrapper_is_hidden_without_a_call():
    content = "Before " + MISSING_OPEN_BLOCK + " After"
    chunks = [content[index : index + 5] for index in range(0, len(content), 5)]
    out, events = read_stream([{"content": chunk} for chunk in chunks], finish="stop")
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert "Before" in visible and "After" in visible
    assert visible == visible.rstrip()
    assert_no_dsml_in_text(json.dumps(out["content"], ensure_ascii=False))
    emitted = output_deltas(events)
    assert "".join(emitted) == visible
    for delta in emitted:
        assert_no_dsml_in_text(delta)


@pytest.mark.parametrize("tail", ["\n", " \n", "\r\n"])
@pytest.mark.parametrize("marker", [TRUNCATED_OPEN, TRUNCATED_CLOSE])
def test_stream_truncated_marker_with_whitespace_is_not_emitted_or_kept(marker, tail):
    out, events = read_stream(
        [{"content": "Visible "}, {"content": marker}, {"content": tail}],
        finish="stop",
    )
    visible = text_of(out["content"])
    assert visible.strip() == "Visible"
    assert_no_dsml_in_text(json.dumps(out["content"], ensure_ascii=False))
    deltas = output_deltas(events)
    assert "".join(deltas) == visible
    for delta in deltas:
        assert_no_dsml_in_text(delta)


def test_stream_list_content_parts_are_normalized_without_loss():
    deltas = [
        {"content": [{"type": "text", "text": "Hello "}, {"type": "text", "text": "world"}]},
        {"content": [{"type": "text", "text": "!"}]},
    ]
    out, events = read_stream(deltas, finish="stop")
    visible = text_of(out["content"])
    assert visible == "Hello world!"
    emitted = output_deltas(events)
    assert "".join(emitted) == visible
    for delta in emitted:
        assert_no_dsml_in_text(delta)


def test_stream_list_content_parts_parse_dsml_across_parts():
    content = "Intro " + block(
        ("bash", [("command", "true", "echo hi")]),
        ("view_image", [("path", "true", "pic.png")]),
    ) + " Outro"
    parts = [{"type": "text", "text": content[index : index + 20]} for index in range(0, len(content), 20)]
    deltas = [{"content": parts[:2]}, {"content": parts[2:5]}, {"content": parts[5:]}]
    out, events = read_stream(deltas, finish="tool_calls")
    assert_calls(
        out["tool_calls"],
        [("bash", {"command": "echo hi"}), ("view_image", {"path": "pic.png"})],
    )
    visible = text_of(out["content"])
    assert "Intro" in visible and "Outro" in visible
    assert_no_dsml_in_text(json.dumps(out["content"], ensure_ascii=False))
    emitted = output_deltas(events)
    assert "".join(emitted) == visible
    for delta in emitted:
        assert_no_dsml_in_text(delta)


def test_stream_structured_tool_calls_win_and_suppress_dsml():
    content = "Before " + block(("view_image", [("path", "true", "pic.png")])) + " After"
    structured_delta = {
        "tool_calls": [
            {
                "index": 0,
                "id": "structured_1",
                "type": "function",
                "function": {"name": "bash", "arguments": '{"command": "ls"}'},
            }
        ]
    }
    deltas = [{"content": content}, structured_delta]
    out, events = read_stream(deltas, finish="tool_calls")
    assert out["tool_calls"] == [
        {
            "id": "structured_1",
            "type": "function",
            "function": {"name": "bash", "arguments": '{"command": "ls"}'},
        }
    ]
    visible = text_of(out["content"])
    assert "Before" in visible and "After" in visible
    assert_no_dsml_in_text(json.dumps(out["content"], ensure_ascii=False))
    for delta in output_deltas(events):
        assert_no_dsml_in_text(delta)


def test_stream_ordinary_text_and_angle_brackets_are_not_lost_or_duplicated():
    chunks = ["2 < ", "3 and <div", "> done"]
    out, events = read_stream([{"content": chunk} for chunk in chunks], finish="stop")
    assert out["content"] == "2 < 3 and <div> done"
    emitted = output_deltas(events)
    assert "".join(emitted) == out["content"]
    for delta in emitted:
        assert_no_dsml_in_text(delta)

    out2, events2 = read_stream([{"content": "a <"}, {"content": "b"}], finish="stop")
    assert out2["content"] == "a <b"
    assert "".join(output_deltas(events2)) == out2["content"]


@pytest.mark.parametrize("mode", ["stream", "json"])
def test_ordinary_fullwidth_bar_before_letter_is_preserved(mode):
    """A trailing U+FF5C before ordinary Latin text is not mistaken for a marker prefix."""
    text = "A" + BAR + "B" + BAR + "C" + BAR + "D"
    if mode == "json":
        out = read_json(text)
        events = []
    else:
        split = text.rindex("D")
        out, events = read_stream(
            [{"content": text[:split]}, {"content": text[split:]}], finish="stop"
        )
    assert "tool_calls" not in out
    assert out["content"] == text
    if mode == "stream":
        assert "".join(output_deltas(events)) == text


@pytest.mark.parametrize("mode", ["stream", "json"])
def test_two_complete_calls_blocks_with_intervening_text_infer_both_calls(mode):
    first = block(("bash", [("command", "true", "echo first")]))
    second = block(("subagent_wait", [("wait_for", "true", "second")]))
    content = "Before " + first + " Between " + second + " After"
    if mode == "json":
        out = read_json(content, agent=SimpleNamespace(items=HISTORY))
        events = []
    else:
        chunks = [content[index : index + 6] for index in range(0, len(content), 6)]
        out, events = read_stream(
            [{"content": chunk} for chunk in chunks], items=HISTORY, finish="tool_calls"
        )
    assert_calls(
        out["tool_calls"],
        [("bash", {"command": "echo first"}), ("subagent_wait", {"wait_for": "second"})],
    )
    assert [call["id"] for call in out["tool_calls"]] == ["call_2", "call_3"]
    visible = text_of(out["content"])
    assert "Before" in visible and "Between" in visible and "After" in visible
    assert visible == visible.rstrip()
    assert_no_dsml_in_text(json.dumps(out["content"], ensure_ascii=False))
    if mode == "stream":
        emitted = output_deltas(events)
        assert "".join(emitted) == visible
        for delta in emitted:
            assert_no_dsml_in_text(delta)


@pytest.mark.parametrize("mode", ["stream", "json"])
def test_chat_loop_executes_dsml_tool_call_from_both_response_paths(tmp_path, mode):
    call_block = block(("bash", [("command", "true", "echo dsml-ok")]))
    response = (
        ("json", {"content": "Before " + call_block + " After"})
        if mode == "json"
        else {"content": "Before " + call_block + " After"}
    )
    server = FakeChat([response, {"content": "finished"}])
    try:
        session = make_session(
            tmp_path,
            server.url + "/v1",
            provider="openai-chat",
            model="some/model",
            pricing_per_token=None,
        )
        assert load_runtime(session).Agent(session).run() == 0
    finally:
        server.close()
    assert len(server.requests) == 2
    second = server.requests[1]["messages"]
    call = next(message for message in second if message.get("role") == "assistant" and message.get("tool_calls"))
    assert call["tool_calls"][0]["function"]["name"] == "bash"
    assert json.loads(call["tool_calls"][0]["function"]["arguments"]) == {"command": "echo dsml-ok"}
    assert_no_dsml_in_text(json.dumps(call, ensure_ascii=False))
    result = next(message for message in second if message.get("role") == "tool")
    assert "dsml-ok" in result["content"]
    assert meta(session)["status"] == "done"
    assert_no_dsml_in_text(json.dumps(transcript(session), ensure_ascii=False))
