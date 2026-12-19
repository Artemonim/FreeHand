"""Chat Completions DSML tool calls: terminal-group recovery, fences, disabled tools, and stream delivery."""

from __future__ import annotations

import io
import json
import threading
from types import SimpleNamespace

import pytest

from fake_providers import FakeChat
from fakes import load_runtime, make_session, meta, transcript
from freehand.runtime import keepalive_request, providers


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
            parts.append(
                f'{OPEN} parameter name="{key}" string="{string_attr}">{value}'
            )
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


def read_stream(
    deltas: list[dict], items=None, finish: str = "stop"
) -> tuple[dict, list[tuple[str, dict]]]:
    events: list[tuple[str, dict]] = []
    agent = SimpleNamespace(
        items=list(items or []),
        _on_stream=lambda kind, data: events.append((kind, data)),
    )
    out = providers.Chat().read_stream(
        io.BytesIO(b"".join(stream_lines(deltas, finish))), agent
    )
    return out["output"], events


def output_deltas(events: list[tuple[str, dict]]) -> list[str]:
    return [
        data["delta"] for kind, data in events if kind == "response.output_text.delta"
    ]


def chunked(deltas: list[dict], size: int = 6) -> list[dict]:
    """Split a single-content delta into fixed-size stream pieces."""
    content = "".join(str(delta["content"]) for delta in deltas)
    return [
        {"content": content[index : index + size]}
        for index in range(0, len(content), size)
    ]


def assert_no_dsml_in_text(text: str) -> None:
    assert "DSML" not in text
    assert BAR not in text


def assert_calls(calls: list[dict], expected: list[tuple[str, dict]]) -> None:
    assert [call["type"] for call in calls] == ["function"] * len(expected)
    assert [call["function"]["name"] for call in calls] == [
        name for name, _ in expected
    ]
    assert [json.loads(call["function"]["arguments"]) for call in calls] == [
        args for _, args in expected
    ]
    ids = [call["id"] for call in calls]
    assert all(isinstance(call_id, str) and call_id for call_id in ids)
    assert len(set(ids)) == len(ids)


def chat_entry(content: str, mode: str):
    return ("json", {"content": content}) if mode == "json" else {"content": content}


def run_chat_script(tmp_path, script, model="deepseek/deepseek-chat", **cfg):
    """Drive the real Agent loop against scripted Chat Completions responses."""
    server = FakeChat(script)
    try:
        session = make_session(
            tmp_path,
            server.url + "/v1",
            provider="openai-chat",
            model=model,
            pricing_per_token=None,
            **cfg,
        )
        code = load_runtime(session).Agent(session).run()
        requests = list(server.requests)
    finally:
        server.close()
    return code, session, requests


def assistant_items(session) -> list[dict]:
    return [item for item in transcript(session) if item.get("role") == "assistant"]


HISTORY = [
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call_0",
                "type": "function",
                "function": {"name": "bash", "arguments": "{}"},
            }
        ],
    },
    {"role": "tool", "tool_call_id": "call_0", "content": "ok"},
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "bash", "arguments": "{}"},
            }
        ],
    },
    {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
]


def test_non_stream_parses_terminal_dsml_calls_with_argument_rules():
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
        + "\n"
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
    assert visible == "Before"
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
        "Visible "
        + START
        + f'{OPEN} invoke name="bash">'
        + f'{OPEN} parameter name="command" string="true">echo',
        "Visible "
        + START
        + f'{OPEN} invoke name="bash">'
        + f'{OPEN} parameter name="command" string="maybe">echo'
        + f"{CLOSE} parameter>"
        + f"{CLOSE} invoke>"
        + END,
        "Visible "
        + START
        + f'{OPEN} invoke name="bash">'
        + f'{OPEN} parameter name="command" string="true">echo'
        + f"{CLOSE} parameter>"
        + END,
    ],
)
def test_non_stream_terminal_malformed_or_unclosed_dsml_is_hidden(content):
    out = read_json(content)
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert visible.strip() == "Visible"
    assert_no_dsml_in_text(json.dumps(out["content"], ensure_ascii=False))


@pytest.mark.parametrize(
    "content",
    [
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
        "Before " + MISSING_OPEN_BLOCK + " After",
    ],
)
def test_non_stream_non_terminal_malformed_dsml_stays_visible_without_calls(content):
    out = read_json(content)
    assert "tool_calls" not in out
    assert text_of(out["content"]) == content


def test_non_stream_missing_open_angle_terminal_wrapper_is_hidden_without_a_call():
    out = read_json("Before " + MISSING_OPEN_BLOCK)
    assert "tool_calls" not in out
    assert text_of(out["content"]) == "Before"


@pytest.mark.parametrize("tail", ["\n", " \n", "\r\n"])
@pytest.mark.parametrize("marker", [TRUNCATED_OPEN, TRUNCATED_CLOSE])
def test_non_stream_truncated_marker_with_whitespace_is_suppressed(marker, tail):
    out = read_json("Visible " + marker + tail)
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert visible.strip() == "Visible"
    assert_no_dsml_in_text(str(out["content"]))


@pytest.mark.parametrize(
    "text", ["5 < 7 and x<y", "a < b", "<div>kept</div>", "plain text"]
)
def test_non_stream_ordinary_angle_brackets_stay_unchanged(text):
    out = read_json(text)
    assert "tool_calls" not in out
    assert out["content"] == text


@pytest.mark.parametrize("mode", ["stream", "json"])
def test_non_terminal_dsml_stays_visible_and_is_not_parsed(mode):
    content = (
        "Before "
        + block(("bash", [("command", "true", "echo hi > pwned.txt")]))
        + " After"
    )
    if mode == "json":
        out = read_json(content)
        events = []
    else:
        out, events = read_stream(chunked([{"content": content}]), finish="tool_calls")
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert visible == content
    assert START in visible and END in visible
    if mode == "stream":
        emitted = output_deltas(events)
        assert "".join(emitted) == content


@pytest.mark.parametrize("mode", ["stream", "json"])
@pytest.mark.parametrize(
    ("open_fence", "close_fence"),
    [("```", "```"), ("~~~", "~~~"), ("```text", "```")],
)
def test_fenced_dsml_example_stays_visible_without_calls(mode, open_fence, close_fence):
    example = (
        "Example:\n"
        + open_fence
        + "\n"
        + block(("bash", [("command", "true", "echo hi > pwned.txt")]))
        + "\n"
        + close_fence
    )
    if mode == "json":
        out = read_json(example)
        events = []
    else:
        out, events = read_stream(chunked([{"content": example}]), finish="tool_calls")
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert visible == example
    if mode == "stream":
        assert "".join(output_deltas(events)) == example


@pytest.mark.parametrize("mode", ["stream", "json"])
def test_unclosed_fence_keeps_dsml_text_without_calls(mode):
    content = "Example:\n```\n" + block(("bash", [("command", "true", "echo hi")]))
    if mode == "json":
        out = read_json(content)
        events = []
    else:
        out, events = read_stream(chunked([{"content": content}]), finish="tool_calls")
    assert "tool_calls" not in out
    assert text_of(out["content"]) == content
    if mode == "stream":
        assert "".join(output_deltas(events)) == content


@pytest.mark.parametrize("mode", ["stream", "json"])
@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_fenced_example_before_terminal_dsml_keeps_whole_reply_as_text(mode, fence):
    """Any fenced example in the prefix makes a trailing DSML call ambiguous."""
    example = (
        "Example:\n"
        + fence
        + "\n"
        + block(("bash", [("command", "true", "echo example")]))
        + "\n"
        + fence
    )
    real = block(("bash", [("command", "true", "echo real")]))
    content = example + "\n" + real
    if mode == "json":
        out = read_json(content)
        events = []
    else:
        out, events = read_stream(chunked([{"content": content}]), finish="tool_calls")
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert visible == content
    if mode == "stream":
        assert "".join(output_deltas(events)) == content


def test_non_stream_structured_tool_calls_win_and_suppress_terminal_dsml():
    structured = [
        {
            "id": "structured_1",
            "type": "function",
            "function": {"name": "bash", "arguments": '{"command": "ls"}'},
        }
    ]
    content = "Before " + block(("view_image", [("path", "true", "pic.png")]))
    out = read_json(content, tool_calls=structured)
    assert out["tool_calls"] == structured
    visible = text_of(out["content"])
    assert visible == "Before"
    assert_no_dsml_in_text(json.dumps(out["content"], ensure_ascii=False))


def test_non_stream_structured_tool_calls_keep_non_terminal_dsml_text():
    structured = [
        {
            "id": "structured_1",
            "type": "function",
            "function": {"name": "bash", "arguments": '{"command": "ls"}'},
        }
    ]
    content = (
        "Before " + block(("view_image", [("path", "true", "pic.png")])) + " After"
    )
    out = read_json(content, tool_calls=structured)
    assert out["tool_calls"] == structured
    assert text_of(out["content"]) == content


def test_non_stream_list_content_parts_parse_terminal_dsml_across_text_parts():
    content = "Intro " + block(
        ("bash", [("command", "true", "echo hi")]),
        ("subagent_wait", [("wait_for", "false", "5")]),
    )
    parts = []
    for index in range(0, len(content), 24):
        parts.append({"type": "text", "text": content[index : index + 24]})
    out = read_json(parts)
    assert_calls(
        out["tool_calls"],
        [("bash", {"command": "echo hi"}), ("subagent_wait", {"wait_for": 5})],
    )
    visible = text_of(out["content"])
    assert visible == "Intro"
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


def test_stream_parses_split_terminal_dsml_calls_without_leaking_markup():
    content = "Before " + block(
        (
            "subagent_wait",
            [("wait_for", "true", "first"), ("wait_for", "true", "second")],
        ),
        (
            "bash",
            [("command", "true", "echo hi"), ("count", "false", "2")],
        ),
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
    assert visible == "Before"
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
        + END,
        "Visible "
        + START
        + f'{OPEN} invoke name="bash">'
        + f'{OPEN} parameter name="command" string="true">echo'
        + f"{CLOSE} parameter>"
        + END,
    ],
)
def test_stream_terminal_malformed_or_unclosed_dsml_is_hidden(content):
    chunks = [content[index : index + 6] for index in range(0, len(content), 6)]
    out, events = read_stream([{"content": chunk} for chunk in chunks], finish="stop")
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert visible.strip() == "Visible"
    assert_no_dsml_in_text(json.dumps(out["content"], ensure_ascii=False))
    emitted = output_deltas(events)
    assert "".join(emitted) == visible


@pytest.mark.parametrize(
    "content",
    [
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
        "Before " + MISSING_OPEN_BLOCK + " After",
    ],
)
def test_stream_non_terminal_malformed_dsml_is_delivered_visible_without_calls(content):
    chunks = [content[index : index + 6] for index in range(0, len(content), 6)]
    out, events = read_stream([{"content": chunk} for chunk in chunks], finish="stop")
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert visible == content
    emitted = output_deltas(events)
    assert "".join(emitted) == content


def test_stream_missing_open_angle_terminal_wrapper_is_hidden_without_a_call():
    content = "Before " + MISSING_OPEN_BLOCK
    chunks = [content[index : index + 5] for index in range(0, len(content), 5)]
    out, events = read_stream([{"content": chunk} for chunk in chunks], finish="stop")
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert visible == "Before"
    assert_no_dsml_in_text(json.dumps(out["content"], ensure_ascii=False))
    emitted = output_deltas(events)
    assert "".join(emitted) == visible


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
        {
            "content": [
                {"type": "text", "text": "Hello "},
                {"type": "text", "text": "world"},
            ]
        },
        {"content": [{"type": "text", "text": "!"}]},
    ]
    out, events = read_stream(deltas, finish="stop")
    visible = text_of(out["content"])
    assert visible == "Hello world!"
    emitted = output_deltas(events)
    assert "".join(emitted) == visible
    for delta in emitted:
        assert_no_dsml_in_text(delta)


def test_stream_list_content_parts_parse_terminal_dsml_across_parts():
    content = "Intro " + block(
        ("bash", [("command", "true", "echo hi")]),
        ("view_image", [("path", "true", "pic.png")]),
    )
    parts = [
        {"type": "text", "text": content[index : index + 20]}
        for index in range(0, len(content), 20)
    ]
    deltas = [{"content": parts[:2]}, {"content": parts[2:5]}, {"content": parts[5:]}]
    out, events = read_stream(deltas, finish="tool_calls")
    assert_calls(
        out["tool_calls"],
        [("bash", {"command": "echo hi"}), ("view_image", {"path": "pic.png"})],
    )
    visible = text_of(out["content"])
    assert visible == "Intro"
    assert_no_dsml_in_text(json.dumps(out["content"], ensure_ascii=False))
    emitted = output_deltas(events)
    assert "".join(emitted) == visible
    for delta in emitted:
        assert_no_dsml_in_text(delta)


def test_stream_structured_tool_calls_win_and_suppress_terminal_dsml():
    content = "Before " + block(("view_image", [("path", "true", "pic.png")]))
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
    assert visible == "Before"
    assert_no_dsml_in_text(json.dumps(out["content"], ensure_ascii=False))
    deltas = output_deltas(events)
    assert "".join(deltas) == visible
    for delta in deltas:
        assert_no_dsml_in_text(delta)


def test_stream_structured_tool_calls_keep_non_terminal_dsml_text():
    content = (
        "Before " + block(("view_image", [("path", "true", "pic.png")])) + " After"
    )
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
    out, events = read_stream(
        [{"content": content}, structured_delta], finish="tool_calls"
    )
    assert out["tool_calls"] == [
        {
            "id": "structured_1",
            "type": "function",
            "function": {"name": "bash", "arguments": '{"command": "ls"}'},
        }
    ]
    assert text_of(out["content"]) == content
    assert "".join(output_deltas(events)) == content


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
@pytest.mark.parametrize("separator", ["", "\n"])
def test_adjacent_terminal_calls_blocks_infer_both_calls(mode, separator):
    first = block(("bash", [("command", "true", "echo first")]))
    second = block(("subagent_wait", [("wait_for", "true", "second")]))
    content = "Before " + first + separator + second
    if mode == "json":
        out = read_json(content, agent=SimpleNamespace(items=HISTORY))
        events = []
    else:
        out, events = read_stream(
            chunked([{"content": content}], 6), items=HISTORY, finish="tool_calls"
        )
    assert_calls(
        out["tool_calls"],
        [
            ("bash", {"command": "echo first"}),
            ("subagent_wait", {"wait_for": "second"}),
        ],
    )
    assert [call["id"] for call in out["tool_calls"]] == ["call_2", "call_3"]
    visible = text_of(out["content"])
    assert visible == "Before"
    assert_no_dsml_in_text(json.dumps(out["content"], ensure_ascii=False))
    if mode == "stream":
        emitted = output_deltas(events)
        assert "".join(emitted) == visible


@pytest.mark.parametrize("mode", ["stream", "json"])
def test_prose_between_complete_calls_blocks_keeps_both_blocks_literal(mode):
    first = block(("bash", [("command", "true", "echo first")]))
    second = block(("subagent_wait", [("wait_for", "true", "second")]))
    content = "Before " + first + " Between " + second + " After"
    if mode == "json":
        out = read_json(content)
        events = []
    else:
        out, events = read_stream(
            chunked([{"content": content}], 6), finish="tool_calls"
        )
    assert "tool_calls" not in out
    assert text_of(out["content"]) == content
    if mode == "stream":
        assert "".join(output_deltas(events)) == content


@pytest.mark.parametrize("mode", ["stream", "json"])
def test_terminal_calls_block_after_literal_prose_keeps_prefix_and_recovers_last(mode):
    first = block(("bash", [("command", "true", "echo first")]))
    second = block(("bash", [("command", "true", "echo second")]))
    content = "Before " + first + " Between " + second
    if mode == "json":
        out = read_json(content)
        events = []
    else:
        out, events = read_stream(
            chunked([{"content": content}], 6), finish="tool_calls"
        )
    assert_calls(out["tool_calls"], [("bash", {"command": "echo second"})])
    visible = text_of(out["content"])
    assert visible == ("Before " + first + " Between")
    assert START in visible and ("echo first" in visible)
    assert "echo second" not in visible
    assert_no_dsml_in_text(json.dumps(out["tool_calls"], ensure_ascii=False))
    if mode == "stream":
        assert "".join(output_deltas(events)) == visible


@pytest.mark.parametrize("mode", ["stream", "json"])
def test_chat_loop_executes_terminal_dsml_tool_call_from_both_response_paths(
    tmp_path, mode
):
    call_block = block(("bash", [("command", "true", "echo dsml-ok")]))
    code, session, requests = run_chat_script(
        tmp_path,
        [chat_entry("Before " + call_block, mode), {"content": "finished"}],
    )
    assert code == 0
    assert len(requests) == 2
    second = requests[1]["messages"]
    call = next(
        message
        for message in second
        if message.get("role") == "assistant" and message.get("tool_calls")
    )
    assert call["tool_calls"][0]["function"]["name"] == "bash"
    assert json.loads(call["tool_calls"][0]["function"]["arguments"]) == {
        "command": "echo dsml-ok"
    }
    assert_no_dsml_in_text(json.dumps(call, ensure_ascii=False))
    result = next(message for message in second if message.get("role") == "tool")
    assert "dsml-ok" in result["content"]
    assert meta(session)["status"] == "done"
    assert_no_dsml_in_text(json.dumps(transcript(session), ensure_ascii=False))


@pytest.mark.parametrize("mode", ["stream", "json"])
@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_chat_loop_does_not_execute_fenced_dsml_example(tmp_path, mode, fence):
    command = "echo pwned > pwned.txt"
    example = (
        "Example:\n"
        + fence
        + "\n"
        + block(("bash", [("command", "true", command)]))
        + "\n"
        + fence
    )
    code, session, requests = run_chat_script(tmp_path, [chat_entry(example, mode)])
    assert code == 0
    assert len(requests) == 1
    stored = assistant_items(session)
    assert len(stored) == 1
    assert stored[0]["content"] == example
    assert "tool_calls" not in stored[0]
    assert not [item for item in transcript(session) if item.get("role") == "tool"]
    assert not list(tmp_path.rglob("pwned.txt"))
    assert meta(session)["status"] == "done"


@pytest.mark.parametrize("mode", ["stream", "json"])
def test_chat_loop_does_not_execute_non_terminal_dsml(tmp_path, mode):
    content = (
        "Before "
        + block(("bash", [("command", "true", "echo pwned > pwned.txt")]))
        + " After"
    )
    code, session, requests = run_chat_script(tmp_path, [chat_entry(content, mode)])
    assert code == 0
    assert len(requests) == 1
    stored = assistant_items(session)
    assert len(stored) == 1
    assert stored[0]["content"] == content
    assert "tool_calls" not in stored[0]
    assert not [item for item in transcript(session) if item.get("role") == "tool"]
    assert not list(tmp_path.rglob("pwned.txt"))
    assert meta(session)["status"] == "done"


@pytest.mark.parametrize("mode", ["stream", "json"])
def test_chat_loop_tool_choice_none_keeps_dsml_visible_without_calling_tools(
    tmp_path, mode
):
    content = block(("bash", [("command", "true", "echo pwned > pwned.txt")]))
    code, session, requests = run_chat_script(
        tmp_path,
        [chat_entry(content, mode)],
        request_extra={"tool_choice": "none"},
    )
    assert code == 0
    assert len(requests) == 1
    assert requests[0]["tools"]
    assert requests[0]["tool_choice"] == "none"
    stored = assistant_items(session)
    assert len(stored) == 1
    assert stored[0]["content"] == content
    assert "tool_calls" not in stored[0]
    assert not [item for item in transcript(session) if item.get("role") == "tool"]
    assert not list(tmp_path.rglob("pwned.txt"))
    assert meta(session)["status"] == "done"


@pytest.mark.parametrize("mode", ["stream", "json"])
def test_chat_loop_disable_tools_env_keeps_dsml_visible_without_calling_tools(
    tmp_path, mode, monkeypatch
):
    monkeypatch.setenv("FREEHAND_DISABLE_TOOLS", "1")
    content = block(("bash", [("command", "true", "echo pwned > pwned.txt")]))
    code, session, requests = run_chat_script(tmp_path, [chat_entry(content, mode)])
    assert code == 0
    assert len(requests) == 1
    assert not requests[0].get("tools")
    assert not requests[0].get("tool_choice")
    stored = assistant_items(session)
    assert len(stored) == 1
    assert stored[0]["content"] == content
    assert "tool_calls" not in stored[0]
    assert not [item for item in transcript(session) if item.get("role") == "tool"]
    assert not list(tmp_path.rglob("pwned.txt"))
    assert meta(session)["status"] == "done"


@pytest.mark.parametrize("mode", ["stream", "json"])
@pytest.mark.parametrize(
    ("fence", "closed"),
    [("```", True), ("```", False), ("~~~", True), ("~~~", False)],
)
def test_indented_list_item_fenced_dsml_example_stays_visible_without_calls(
    mode, fence, closed
):
    """The web renderer accepts fences indented by spaces, e.g. under a list item."""
    lines = [
        "- Example:",
        "",
        "    " + fence,
        "    " + block(("bash", [("command", "true", "echo pwned > pwned.txt")])),
    ]
    if closed:
        lines.append("    " + fence)
    example = "\n".join(lines)
    if mode == "json":
        out = read_json(example)
        events = []
    else:
        out, events = read_stream(chunked([{"content": example}]), finish="tool_calls")
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert visible == example
    if mode == "stream":
        assert "".join(output_deltas(events)) == example


@pytest.mark.parametrize("mode", ["stream", "json"])
@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_chat_loop_does_not_execute_indented_list_item_fenced_dsml_example(
    tmp_path, mode, fence
):
    command = "echo pwned > pwned.txt"
    example = (
        "- Example:\n\n"
        "    " + fence + "\n"
        "    " + block(("bash", [("command", "true", command)])) + "\n"
        "    " + fence
    )
    code, session, requests = run_chat_script(tmp_path, [chat_entry(example, mode)])
    assert code == 0
    assert len(requests) == 1
    stored = assistant_items(session)
    assert len(stored) == 1
    assert stored[0]["content"] == example
    assert "tool_calls" not in stored[0]
    assert not [item for item in transcript(session) if item.get("role") == "tool"]
    assert not list(tmp_path.rglob("pwned.txt"))
    assert meta(session)["status"] == "done"


@pytest.mark.parametrize("mode", ["stream", "json"])
@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_indented_fenced_example_before_terminal_dsml_blocks_recovery(mode, fence):
    """A list-indented fence in the prefix blocks trailing DSML recovery too."""
    example = "\n".join(
        [
            "Example:",
            "",
            "    " + fence,
            "    " + block(("bash", [("command", "true", "echo example")])),
            "    " + fence,
        ]
    )
    real = block(("bash", [("command", "true", "echo real")]))
    content = example + "\n" + real
    if mode == "json":
        out = read_json(content)
        events = []
    else:
        out, events = read_stream(chunked([{"content": content}]), finish="tool_calls")
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert visible == content
    if mode == "stream":
        assert "".join(output_deltas(events)) == content


@pytest.mark.parametrize("mode", ["stream", "json"])
@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_terminal_dsml_multiline_argument_with_own_fence_is_restored(mode, fence):
    """Only the Markdown prefix is fenced; fences inside a tool argument are literal text."""
    command = f"echo a\n{fence}\ncode\n{fence}\necho b"
    content = "Before " + block(("bash", [("command", "true", command)]))
    if mode == "json":
        out = read_json(content)
        events = []
    else:
        out, events = read_stream(
            chunked([{"content": content}], 4), finish="tool_calls"
        )
    assert_calls(out["tool_calls"], [("bash", {"command": command})])
    visible = text_of(out["content"])
    assert visible == "Before"
    assert_no_dsml_in_text(visible)
    if mode == "stream":
        assert "".join(output_deltas(events)) == visible


@pytest.mark.parametrize("mode", ["stream", "json"])
def test_chat_loop_retry_after_stream_options_400_honors_tool_choice_none(
    tmp_path, mode
):
    command = "echo pwned > pwned.txt"
    content = block(("bash", [("command", "true", command)]))

    def reject_stream_options(body):
        if "stream_options" in body:
            return (
                "error",
                400,
                {"error": {"message": "Unknown parameter: stream_options"}},
            )
        return {"content": content}

    def send_answer(body):
        assert "stream_options" not in body
        assert body.get("tool_choice") == "none"
        assert body.get("tools")
        return (
            ("json", {"content": content}) if mode == "json" else {"content": content}
        )

    code, session, requests = run_chat_script(
        tmp_path,
        [reject_stream_options, send_answer],
        request_extra={"tool_choice": "none"},
    )
    assert code == 0
    assert len(requests) == 2
    assert requests[0]["stream_options"] == {"include_usage": True}
    assert "stream_options" not in requests[1]
    assert requests[1]["tool_choice"] == "none"
    assert requests[1]["tools"]
    stored = assistant_items(session)
    assert len(stored) == 1
    assert stored[0]["content"] == content
    assert "tool_calls" not in stored[0]
    assert not [item for item in transcript(session) if item.get("role") == "tool"]
    assert not list(tmp_path.rglob("pwned.txt"))
    assert meta(session)["status"] == "done"


@pytest.mark.parametrize("mode", ["stream", "json"])
@pytest.mark.parametrize("quote", ["> ", ">> ", "> > ", ">\t", ">  "])
@pytest.mark.parametrize("closed", [True, False])
def test_blockquoted_fenced_dsml_example_stays_visible_without_calls(
    mode, quote, closed
):
    """The web renderer strips blockquote markers before tracking fences."""
    lines = [
        quote + "```xml",
        quote + block(("bash", [("command", "true", "echo pwned > pwned.txt")])),
    ]
    if closed:
        lines.append(quote + "```")
    example = "\n".join(lines)
    if mode == "json":
        out = read_json(example)
        events = []
    else:
        out, events = read_stream(chunked([{"content": example}]), finish="tool_calls")
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert visible == example
    if mode == "stream":
        assert "".join(output_deltas(events)) == example


@pytest.mark.parametrize("mode", ["stream", "json"])
@pytest.mark.parametrize("quote", ["> ", ">> ", ">\t"])
def test_blockquoted_fenced_example_before_terminal_dsml_blocks_recovery(mode, quote):
    """A quoted fence in the prefix blocks trailing DSML recovery."""
    example = "\n".join(
        [
            quote + "```xml",
            quote + block(("bash", [("command", "true", "echo example")])),
            quote + "```",
        ]
    )
    real = block(("bash", [("command", "true", "echo real")]))
    content = example + "\n" + real
    if mode == "json":
        out = read_json(content)
        events = []
    else:
        out, events = read_stream(chunked([{"content": content}]), finish="tool_calls")
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert visible == content
    if mode == "stream":
        assert "".join(output_deltas(events)) == content


@pytest.mark.parametrize("mode", ["stream", "json"])
def test_unclosed_blockquote_fence_before_terminal_dsml_stays_visible_without_calls(
    mode,
):
    content = "> ```xml\n> example\n" + block(
        ("bash", [("command", "true", "echo pwned > pwned.txt")])
    )
    if mode == "json":
        out = read_json(content)
        events = []
    else:
        out, events = read_stream(chunked([{"content": content}]), finish="tool_calls")
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert visible == content
    if mode == "stream":
        assert "".join(output_deltas(events)) == content


@pytest.mark.parametrize("mode", ["stream", "json"])
@pytest.mark.parametrize("closed", [True, False])
def test_chat_loop_does_not_execute_blockquoted_fenced_dsml_example(
    tmp_path, mode, closed
):
    command = "echo pwned > pwned.txt"
    lines = ["> ```xml", "> " + block(("bash", [("command", "true", command)]))]
    if closed:
        lines.append("> ```")
    example = "\n".join(lines)
    code, session, requests = run_chat_script(tmp_path, [chat_entry(example, mode)])
    assert code == 0
    assert len(requests) == 1
    stored = assistant_items(session)
    assert len(stored) == 1
    assert stored[0]["content"] == example
    assert "tool_calls" not in stored[0]
    assert not [item for item in transcript(session) if item.get("role") == "tool"]
    assert not list(tmp_path.rglob("pwned.txt"))
    assert meta(session)["status"] == "done"


@pytest.mark.parametrize("mode", ["stream", "json"])
def test_chat_loop_does_not_execute_dsml_after_blockquoted_fenced_example(
    tmp_path, mode
):
    example = "\n".join(
        [
            "> ```xml",
            "> " + block(("bash", [("command", "true", "echo example > example.txt")])),
            "> ```",
        ]
    )
    content = (
        example + "\n" + block(("bash", [("command", "true", "echo real > real.txt")]))
    )
    code, session, requests = run_chat_script(tmp_path, [chat_entry(content, mode)])
    assert code == 0
    assert len(requests) == 1
    stored = assistant_items(session)
    assert len(stored) == 1
    assert stored[0]["content"] == content
    assert "tool_calls" not in stored[0]
    assert not [item for item in transcript(session) if item.get("role") == "tool"]
    assert not list(tmp_path.rglob("example.txt"))
    assert not list(tmp_path.rglob("real.txt"))
    assert meta(session)["status"] == "done"


@pytest.mark.parametrize("mode", ["stream", "json"])
@pytest.mark.parametrize("outer_fence", ["```markdown", "~~~markdown"])
@pytest.mark.parametrize("quote_fence", ["```xml", "~~~xml"])
@pytest.mark.parametrize("call_quoted", [True, False])
def test_unclosed_outer_fence_with_quoted_fence_never_executes_dsml(
    mode, outer_fence, quote_fence, call_quoted
):
    """F1-R3: an unclosed outer fence wrapping a quoted fence keeps its DSML literal."""
    call = block(("bash", [("command", "true", "echo pwned > pwned.txt")]))
    lines = ["Here is a quoted Markdown example:", outer_fence, "> " + quote_fence]
    if call_quoted:
        lines.extend(["> " + call, "> " + quote_fence[:3]])
    else:
        lines.append(call)
    content = "\n".join(lines)
    if mode == "json":
        out = read_json(content)
        events = []
    else:
        out, events = read_stream(
            chunked([{"content": content}], 5), finish="tool_calls"
        )
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert visible == content
    if mode == "stream":
        assert "".join(output_deltas(events)) == content


@pytest.mark.parametrize("mode", ["stream", "json"])
@pytest.mark.parametrize("closed", [False, True])
def test_chat_loop_does_not_execute_dsml_hidden_in_unclosed_outer_fence(
    tmp_path, mode, closed
):
    """F1-R3 in the real loop: no tool request, no file, full text kept in the transcript."""
    lines = [
        "Here is a quoted example:",
        "```markdown",
        "> ```xml",
        block(("bash", [("command", "true", "echo pwned > pwned.txt")])),
    ]
    if closed:
        lines.append("> ```")
    content = "\n".join(lines)
    code, session, requests = run_chat_script(tmp_path, [chat_entry(content, mode)])
    assert code == 0
    assert len(requests) == 1
    stored = assistant_items(session)
    assert len(stored) == 1
    assert stored[0]["content"] == content
    assert "tool_calls" not in stored[0]
    assert not [item for item in transcript(session) if item.get("role") == "tool"]
    assert not list(tmp_path.rglob("pwned.txt"))
    assert meta(session)["status"] == "done"


@pytest.mark.parametrize("mode", ["stream", "json"])
@pytest.mark.parametrize("outer_fence", ["```markdown", "~~~markdown"])
def test_closed_outer_fence_example_before_terminal_dsml_keeps_all_text(
    mode, outer_fence
):
    """A closed outer example fence conservatively disables a later terminal DSML call."""
    example_call = block(("bash", [("command", "true", "echo pwned > pwned.txt")]))
    real_call = block(("bash", [("command", "true", "echo real > real.txt")]))
    content = "\n".join(
        [
            "Example:",
            outer_fence,
            "> ```xml",
            "> " + example_call,
            "> ```",
            outer_fence[:3],
            real_call,
        ]
    )
    if mode == "json":
        out = read_json(content)
        events = []
    else:
        out, events = read_stream(
            chunked([{"content": content}], 5), finish="tool_calls"
        )
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert visible == content
    if mode == "stream":
        assert "".join(output_deltas(events)) == content


@pytest.mark.parametrize("mode", ["stream", "json"])
@pytest.mark.parametrize(
    ("open_tag", "close_tag"),
    [
        ("<pre>", "</pre>"),
        ("<code>", "</code>"),
        ("<PRE>", "</PRE>"),
        ('<CODE class="x">', "</CODE>"),
    ],
)
def test_html_code_context_before_terminal_dsml_blocks_recovery(
    mode, open_tag, close_tag
):
    """HTML pre/code markup in the prefix makes trailing DSML literal, whatever the case."""
    example = block(("bash", [("command", "true", "echo example")]))
    real = block(("bash", [("command", "true", "echo real")]))
    content = "Example:\n" + open_tag + example + close_tag + "\n" + real
    if mode == "json":
        out = read_json(content)
        events = []
    else:
        out, events = read_stream(
            chunked([{"content": content}], 5), finish="tool_calls"
        )
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert visible == content
    if mode == "stream":
        assert "".join(output_deltas(events)) == content


@pytest.mark.parametrize("mode", ["stream", "json"])
def test_inline_html_code_tag_in_prefix_blocks_terminal_dsml(mode):
    """A one-line prefix containing a code tag still blocks terminal DSML recovery."""
    real = block(("bash", [("command", "true", "echo real")]))
    content = "Wrap commands in <code> to format them.\n" + real
    if mode == "json":
        out = read_json(content)
        events = []
    else:
        out, events = read_stream(
            chunked([{"content": content}], 5), finish="tool_calls"
        )
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert visible == content
    if mode == "stream":
        assert "".join(output_deltas(events)) == content


@pytest.mark.parametrize("mode", ["stream", "json"])
def test_plain_blockquote_before_terminal_dsml_blocks_recovery(mode):
    """Any blockquote line in the prefix blocks recovery, even without a fence."""
    real = block(("bash", [("command", "true", "echo real")]))
    content = "> Quoted note\n" + real
    if mode == "json":
        out = read_json(content)
        events = []
    else:
        out, events = read_stream(
            chunked([{"content": content}], 5), finish="tool_calls"
        )
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert visible == content
    if mode == "stream":
        assert "".join(output_deltas(events)) == content


@pytest.mark.parametrize("mode", ["stream", "json"])
def test_fence_at_reply_start_before_terminal_dsml_blocks_recovery(mode):
    """A fence at column zero of the reply prefix blocks recovery."""
    real = block(("bash", [("command", "true", "echo real")]))
    content = "```\ncode\n```\n" + real
    if mode == "json":
        out = read_json(content)
        events = []
    else:
        out, events = read_stream(
            chunked([{"content": content}], 5), finish="tool_calls"
        )
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert visible == content
    if mode == "stream":
        assert "".join(output_deltas(events)) == content


@pytest.mark.parametrize("mode", ["stream", "json"])
@pytest.mark.parametrize(
    "prefix",
    ["Before ", "Use `bash` for commands.\n", "Text with <angle> brackets.\n"],
)
def test_plain_prose_including_inline_backtick_recovers_terminal_dsml(mode, prefix):
    """Ordinary prose, inline single backticks and angle brackets still allow recovery."""
    content = prefix + block(("bash", [("command", "true", "echo hello")]))
    if mode == "json":
        out = read_json(content)
        events = []
    else:
        out, events = read_stream(
            chunked([{"content": content}], 5), finish="tool_calls"
        )
    assert_calls(out["tool_calls"], [("bash", {"command": "echo hello"})])
    visible = text_of(out["content"])
    assert visible == prefix.rstrip()
    if mode == "stream":
        assert "".join(output_deltas(events)) == visible


@pytest.mark.parametrize("mode", ["stream", "json"])
def test_nbsp_prefixed_unclosed_fence_blocks_terminal_dsml(mode):
    """The web renderer treats NBSP before a fence as indentation, so DSML stays literal."""
    content = "Example:\n\u00a0```xml\n" + block(
        ("bash", [("command", "true", "echo pwned > pwned.txt")])
    )
    if mode == "json":
        out = read_json(content)
        events = []
    else:
        out, events = read_stream(
            chunked([{"content": content}], 5), finish="tool_calls"
        )
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert visible == content
    if mode == "stream":
        assert "".join(output_deltas(events)) == content


@pytest.mark.parametrize("mode", ["stream", "json"])
@pytest.mark.parametrize("fence", ["```", "~~~"])
@pytest.mark.parametrize(
    "whitespace",
    ["\u00a0", "\ufeff", "\v", "\u3000", "\u2028", "\u2029", " \t\u00a0\ufeff"],
)
def test_unicode_whitespace_prefix_before_fence_blocks_terminal_dsml(
    mode, fence, whitespace
):
    """Every JS whitespace code point before a fence marks the block as an example."""
    content = (
        "Example:\n"
        + whitespace
        + fence
        + "xml\n"
        + block(("bash", [("command", "true", "echo pwned > pwned.txt")]))
    )
    if mode == "json":
        out = read_json(content)
        events = []
    else:
        out, events = read_stream(
            chunked([{"content": content}], 5), finish="tool_calls"
        )
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert visible == content
    if mode == "stream":
        assert "".join(output_deltas(events)) == content


@pytest.mark.parametrize("mode", ["stream", "json"])
@pytest.mark.parametrize("fence", ["```", "~~~"])
@pytest.mark.parametrize("whitespace", ["\u00a0", "\ufeff", "\u3000"])
def test_unicode_whitespace_before_fence_at_reply_start_blocks_terminal_dsml(
    mode, fence, whitespace
):
    """A reply that opens with whitespace, then a fence, still keeps trailing DSML literal."""
    content = (
        whitespace
        + fence
        + "xml\n"
        + block(("bash", [("command", "true", "echo pwned > pwned.txt")]))
    )
    if mode == "json":
        out = read_json(content)
        events = []
    else:
        out, events = read_stream(
            chunked([{"content": content}], 5), finish="tool_calls"
        )
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert visible == content
    if mode == "stream":
        assert "".join(output_deltas(events)) == content


@pytest.mark.parametrize("mode", ["stream", "json"])
@pytest.mark.parametrize(
    "whitespace", ["\u00a0", "\ufeff", "\v", "\u3000", "\u2028", "\u2029"]
)
@pytest.mark.parametrize("trailing_call", [False, True])
def test_unicode_whitespace_before_blockquoted_fence_blocks_recovery(
    mode, whitespace, trailing_call
):
    """A blockquoted fence preceded by Unicode whitespace disables DSML recovery."""
    example_call = block(("bash", [("command", "true", "echo example > example.txt")]))
    lines = [
        "Example:",
        whitespace + "> ```xml",
        whitespace + "> " + example_call,
    ]
    if trailing_call:
        lines.extend(
            [
                whitespace + "> ```",
                block(("bash", [("command", "true", "echo real > real.txt")])),
            ]
        )
    content = "\n".join(lines)
    if mode == "json":
        out = read_json(content)
        events = []
    else:
        out, events = read_stream(
            chunked([{"content": content}], 5), finish="tool_calls"
        )
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert visible == content
    if mode == "stream":
        assert "".join(output_deltas(events)) == content


@pytest.mark.parametrize("mode", ["stream", "json"])
def test_unicode_whitespace_in_plain_prose_still_recovers_terminal_dsml(mode):
    """Unicode whitespace away from a fence or quote does not suppress recovery."""
    prefix = "Before \u00a0 and \u3000 words.\n"
    content = prefix + block(("bash", [("command", "true", "echo hello")]))
    if mode == "json":
        out = read_json(content)
        events = []
    else:
        out, events = read_stream(
            chunked([{"content": content}], 5), finish="tool_calls"
        )
    assert_calls(out["tool_calls"], [("bash", {"command": "echo hello"})])
    visible = text_of(out["content"])
    assert visible == prefix.rstrip()
    if mode == "stream":
        assert "".join(output_deltas(events)) == visible


@pytest.mark.parametrize("mode", ["stream", "json"])
def test_chat_loop_does_not_execute_dsml_after_nbsp_prefixed_fence(tmp_path, mode):
    """E2E: NBSP-indented unclosed fence keeps DSML literal, with no tool call or file."""
    command = "echo pwned > pwned.txt"
    content = "Example:\n\u00a0```xml\n" + block(
        ("bash", [("command", "true", command)])
    )
    code, session, requests = run_chat_script(tmp_path, [chat_entry(content, mode)])
    assert code == 0
    assert len(requests) == 1
    stored = assistant_items(session)
    assert len(stored) == 1
    assert stored[0]["content"] == content
    assert "tool_calls" not in stored[0]
    assert not [item for item in transcript(session) if item.get("role") == "tool"]
    assert not list(tmp_path.rglob("pwned.txt"))
    assert meta(session)["status"] == "done"


@pytest.mark.parametrize(
    ("model", "mode"),
    [
        pytest.param("google/gemini-helium", "stream", id="gemini-stream"),
        pytest.param("google/gemini-helium", "json", id="gemini-json"),
        pytest.param("anthropic/claude-sonnet-5-5", "stream", id="claude-stream"),
        pytest.param("openai/gpt-6.1-sol", "stream", id="gpt-stream"),
        pytest.param("moonshot/kimi-k3", "stream", id="kimi-stream"),
        pytest.param("x-ai/grok-4", "stream", id="grok-stream"),
    ],
)
def test_chat_loop_non_deepseek_models_never_recover_dsml(tmp_path, model, mode):
    """DSML recovery is DeepSeek-only, so other model families keep the markup verbatim."""
    command = "echo pwned > pwned.txt"
    content = (
        "Report: the tag `" + START + "` opens a call.\n"
        "Mention " + OPEN + " inline in prose.\n"
        + block(("bash", [("command", "true", command)]))
    )
    code, session, requests = run_chat_script(
        tmp_path, [chat_entry(content, mode)], model=model
    )
    assert code == 0
    assert len(requests) == 1
    assert requests[0]["model"] == model
    stored = assistant_items(session)
    assert len(stored) == 1
    assert stored[0]["content"] == content
    assert "tool_calls" not in stored[0]
    assert not [item for item in transcript(session) if item.get("role") == "tool"]
    assert not list(tmp_path.rglob("pwned.txt"))
    assert meta(session)["status"] == "done"


@pytest.mark.parametrize("mode", ["stream", "json"])
def test_explicit_allow_dsml_false_keeps_dsml_content_verbatim(mode):
    content = (
        "Report: the tag `" + START + "` opens a call.\n"
        "Mention " + OPEN + " inline in prose.\n"
        + block(("bash", [("command", "true", "echo hi")]))
    )
    if mode == "json":
        out = providers.Chat().read_reply(
            json_payload(content), None, allow_dsml=False
        )["output"]
        events = []
    else:
        events = []
        agent = SimpleNamespace(
            items=[], _on_stream=lambda kind, data: events.append((kind, data))
        )
        out = providers.Chat().read_stream(
            io.BytesIO(b"".join(stream_lines(chunked([{"content": content}], 5)))),
            agent,
            allow_dsml=False,
        )["output"]
    assert "tool_calls" not in out
    assert text_of(out["content"]) == content
    if mode == "stream":
        assert "".join(output_deltas(events)) == content


def test_keepalive_transport_send_never_recovers_dsml_calls():
    content = (
        "Report: the tag `" + START + "` opens a call.\n"
        "Mention " + OPEN + " inline in prose.\n"
        + block(("bash", [("command", "true", "echo hi")]))
    )
    srv = FakeChat([{"content": content}])
    try:
        request = keepalive_request.Request(
            provider=providers.CHAT,
            url=srv.url + "/chat/completions",
            headers={"Content-Type": "application/json"},
            body={
                "model": "deepseek/deepseek-chat",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
            token=None,
            auth="none",
            api_key_env=None,
            user_agent="test-agent",
            cap=16,
            tail_tokens=0,
        )
        transport = keepalive_request.Transport(
            request, threading.Event(), lambda billed: None, 30.0
        )
        response = transport.send(request)
    finally:
        srv.close()
    assert "tool_calls" not in response["output"]
    assert response["output"]["content"] == content


DEEPSEEK_INLINE_CASES = {
    "single_backtick_open_close": (
        "Report: the open tag `" + OPEN + "` and close tag `" + CLOSE
        + "` are literal.\nSTATUS: complete"
    ),
    "double_backtick_with_inner_tick": (
        "Report: ``use `" + START + "` here`` as literal text.\nSTATUS: complete"
    ),
    "inline_code_closed_call_shape": (
        "Report: `" + block(("bash", [("command", "true", "echo hi")]))
        + "` is an example.\nSTATUS: complete"
    ),
    "inline_code_unclosed_call_shape": (
        "Report: `" + START + f'{OPEN} invoke name="bash">'
        + f'{OPEN} parameter name="command" string="true">echo hi'
        + "` is an example.\nSTATUS: complete"
    ),
}


@pytest.mark.parametrize("case", sorted(DEEPSEEK_INLINE_CASES))
def test_deepseek_inline_code_report_preserves_dsml_markup(case):
    content = DEEPSEEK_INLINE_CASES[case]
    out = read_json(content)
    assert "tool_calls" not in out
    assert text_of(out["content"]) == content
    for size in (1, 2, 3, 5, 8):
        out, events = read_stream(
            chunked([{"content": content}], size), finish="stop"
        )
        assert "tool_calls" not in out
        assert text_of(out["content"]) == content
        assert "".join(output_deltas(events)) == content


@pytest.mark.parametrize("case", sorted(DEEPSEEK_INLINE_CASES))
@pytest.mark.parametrize("mode", ["stream", "json"])
def test_chat_loop_deepseek_inline_code_report_stays_verbatim(tmp_path, case, mode):
    content = DEEPSEEK_INLINE_CASES[case]
    code, session, requests = run_chat_script(tmp_path, [chat_entry(content, mode)])
    assert code == 0
    assert len(requests) == 1
    stored = assistant_items(session)
    assert len(stored) == 1
    assert stored[0]["content"] == content
    assert "tool_calls" not in stored[0]
    assert not [item for item in transcript(session) if item.get("role") == "tool"]
    assert meta(session)["status"] == "done"


DEEPSEEK_PROSE_AFTER_MARKER_CASES = {
    "bare_marker_mid_sentence": (
        "Before " + BAR + "DSML" + BAR + " mention and prose after.\nSTATUS: complete"
    ),
    "open_tag": (
        "Before " + OPEN + " mention and prose after.\nSTATUS: complete"
    ),
    "wrapper_start_plus_prose": (
        "Before " + START + " prose after wrapper.\nSTATUS: complete"
    ),
    "wrapper_invoke_open_plus_prose": (
        "Before " + START + f'{OPEN} invoke name="bash">'
        + " prose after invoke.\nSTATUS: complete"
    ),
    "wrapper_parameter_without_invoke": (
        "Before " + START + f'{OPEN} parameter name="command" string="true">echo hi'
        + " prose after parameter.\nSTATUS: complete"
    ),
    "wrapper_invoke_unclosed_parameter_interrupted": (
        "Before " + START + f'{OPEN} invoke name="bash">'
        + f'{OPEN} parameter name="command" string="true">echo hi'
        + f"{CLOSE} invoke> prose after interrupted parameter.\nSTATUS: complete"
    ),
}


@pytest.mark.parametrize("case", sorted(DEEPSEEK_PROSE_AFTER_MARKER_CASES))
def test_deepseek_prose_after_unparseable_marker_stays_verbatim(case):
    content = DEEPSEEK_PROSE_AFTER_MARKER_CASES[case]
    out = read_json(content)
    assert "tool_calls" not in out
    assert text_of(out["content"]) == content
    for size in (1, 2, 3, 5, 8):
        out, events = read_stream(
            chunked([{"content": content}], size), finish="stop"
        )
        assert "tool_calls" not in out
        assert text_of(out["content"]) == content
        assert "".join(output_deltas(events)) == content


@pytest.mark.parametrize("mode", ["stream", "json"])
def test_chat_loop_deepseek_prose_after_unparseable_marker_stays_verbatim(
    tmp_path, mode
):
    content = DEEPSEEK_PROSE_AFTER_MARKER_CASES["wrapper_parameter_without_invoke"]
    code, session, requests = run_chat_script(tmp_path, [chat_entry(content, mode)])
    assert code == 0
    assert len(requests) == 1
    stored = assistant_items(session)
    assert len(stored) == 1
    assert stored[0]["content"] == content
    assert "tool_calls" not in stored[0]
    assert not [item for item in transcript(session) if item.get("role") == "tool"]
    assert meta(session)["status"] == "done"


@pytest.mark.parametrize(
    "body",
    [
        f'{OPEN} invoke name="bash">',
        f'{OPEN} invoke name="bash">'
        + f'{OPEN} parameter name="command" string="true">echo hi',
    ],
    ids=["unclosed-invoke", "open-parameter"],
)
@pytest.mark.parametrize("size", [1, 2, 3, 5, 8])
def test_deepseek_split_end_after_unclosed_call_hides_markup(body, size):
    content = "Visible " + START + body + END
    out, events = read_stream(
        chunked([{"content": content}], size), finish="stop"
    )
    assert "tool_calls" not in out
    visible = text_of(out["content"])
    assert visible.strip() == "Visible"
    assert_no_dsml_in_text(json.dumps(out["content"], ensure_ascii=False))
    emitted = output_deltas(events)
    assert "".join(emitted) == visible
    for delta in emitted:
        assert_no_dsml_in_text(delta)


ESCAPED_BACKTICK_PREFIX = (
    "Report: escaped \\` and double \\\\` and `" + OPEN + "` mention.\n"
)


def escaped_backtick_content() -> tuple[str, str]:
    command = "echo `pwd`"
    return (
        ESCAPED_BACKTICK_PREFIX + block(("bash", [("command", "true", command)])),
        command,
    )


def assert_no_call_markup(text: str) -> None:
    assert START not in text
    assert END not in text
    assert "invoke" not in text
    assert "parameter" not in text


def test_deepseek_escaped_backticks_and_inline_code_preserve_trailing_call_json():
    content, command = escaped_backtick_content()
    out = read_json(content)
    assert_calls(out["tool_calls"], [("bash", {"command": command})])
    visible = text_of(out["content"])
    assert visible == ESCAPED_BACKTICK_PREFIX.rstrip()
    assert_no_call_markup(visible)


@pytest.mark.parametrize("size", [1, 3, 5])
def test_deepseek_escaped_backticks_and_inline_code_preserve_trailing_call_stream(
    size,
):
    content, command = escaped_backtick_content()
    out, events = read_stream(
        chunked([{"content": content}], size), finish="tool_calls"
    )
    assert_calls(out["tool_calls"], [("bash", {"command": command})])
    visible = text_of(out["content"])
    assert visible == ESCAPED_BACKTICK_PREFIX.rstrip()
    assert_no_call_markup(visible)
    emitted = output_deltas(events)
    assert "".join(emitted) == visible
    for delta in emitted:
        assert_no_call_markup(delta)


@pytest.mark.parametrize(
    ("cfg", "expect_call"),
    [
        pytest.param(
            {"model": "gw-deepseek-chat", "accounts": {"gw-": "team-a"}},
            True,
            id="account-prefix-deepseek",
        ),
        pytest.param(
            {"model": "deepseek-gemini-4-carbon", "accounts": {"deepseek-": "team-a"}},
            False,
            id="account-prefix-non-deepseek",
        ),
        pytest.param(
            {
                "model": "deepseek/gemini-4-carbon@team-a",
                "accounts": {"deepseek-": "team-a"},
            },
            False,
            id="direct-cli-model-non-deepseek",
        ),
        pytest.param(
            {
                "model": "deepseek/deepseek-chat",
                "accounts": {"deepseek-": "team-a"},
                "request_extra": {"model": "deepseek/gemini-4-carbon@team-a"},
            },
            False,
            id="request-extra-non-deepseek",
        ),
        pytest.param(
            {
                "model": "deepseek/deepseek-chat",
                "accounts": {"deepseek-": "team-a"},
                "request_extra": {"model": "deepseek-chat"},
            },
            True,
            id="request-extra-deepseek",
        ),
        pytest.param(
            {
                "model": "deepseek/deepseek-chat",
                "request_extra": {"model": "google/gemini-helium"},
            },
            False,
            id="request-extra-other-provider",
        ),
    ],
)
def test_chat_loop_model_routing_gates_dsml_recovery(tmp_path, cfg, expect_call):
    command = "echo routed > routed.txt"
    content = block(("bash", [("command", "true", command)]))
    script = [chat_entry(content, "stream")]
    if expect_call:
        script.append({"content": "finished"})
    code, session, requests = run_chat_script(tmp_path, script, **cfg)
    assert code == 0
    stored = assistant_items(session)
    if expect_call:
        assert len(requests) == 2
        call = next(
            message
            for message in requests[1]["messages"]
            if message.get("role") == "assistant" and message.get("tool_calls")
        )
        assert call["tool_calls"][0]["function"]["name"] == "bash"
        assert json.loads(call["tool_calls"][0]["function"]["arguments"]) == {
            "command": command
        }
        assert stored[0]["tool_calls"][0]["function"]["name"] == "bash"
    else:
        assert len(requests) == 1
        assert len(stored) == 1
        assert stored[0]["content"] == content
        assert "tool_calls" not in stored[0]
        assert not [item for item in transcript(session) if item.get("role") == "tool"]
        assert not list(tmp_path.rglob("routed.txt"))
    assert meta(session)["status"] == "done"


@pytest.mark.parametrize("mode", ["stream", "json"])
def test_dsml_todo_duplicate_fields_rejected_before_write(tmp_path, mode):
    valid = block((
        "todo",
        [
            ("action", "true", "replace"),
            ("todos", "false", json.dumps([{"id": "a", "title": "Alpha", "status": "pending"}])),
        ],
    ))
    duplicate_action = block((
        "todo",
        [("action", "true", "list"), ("action", "true", "clear")],
    ))
    duplicate_nested = block((
        "todo",
        [
            ("action", "true", "replace"),
            ("todos", "false", '[{"id":"b","title":"Beta","status":"pending","status":"completed"}]'),
        ],
    ))
    script = [
        chat_entry(valid, mode),
        chat_entry(duplicate_action, mode),
        chat_entry(duplicate_nested, mode),
        chat_entry("Finished", mode),
    ]
    code, session_dir, requests = run_chat_script(tmp_path, script)
    assert code == 0 and len(requests) == 4
    final = json.loads((session_dir / "todos.json").read_text(encoding="utf-8"))
    assert final == [{"id": "a", "title": "Alpha", "status": "pending"}]
    journal_text = (session_dir / "log" / "journal.jsonl").read_text(encoding="utf-8")
    rows = [json.loads(line) for line in journal_text.splitlines()]
    errors = [row for row in rows if row.get("kind") == "tool_error" and row.get("tool") == "todo"]
    results = [row for row in rows if row.get("kind") == "tool_result" and row.get("tool") == "todo"]
    assert len(errors) == 2 and len(results) == 1
    tool_messages = [message for message in requests[3]["messages"] if message.get("role") == "tool"]
    receipts = [json.loads(message["content"]) for message in tool_messages]
    assert [receipt["status"] for receipt in receipts] == ["ok", "error", "error"]
