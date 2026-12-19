"""The built-in view_image tool: metadata, ordering, failures, headers, formats and context handling."""
from __future__ import annotations

import base64
import html
import io
import json
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from fake_providers import FakeAnthropic, FakeChat, text, tool_use
from fakes import FakeResponses, call, default_tool_names, load_runtime, make_session, meta, say, transcript
from freehand import control, export, session, ui
from freehand.runtime import compaction, imagetool, providers, shellenv
import test_subagent as _delegation


relay = _delegation.relay
relay_config = _delegation.relay_config


INCLUDED = "This image is included in the next request as an image input."
PNG_SIG = b"\x89PNG\r\n\x1a\n"


def png_bytes(width=7, height=5):
    return (PNG_SIG + b"\x00\x00\x00\rIHDR" + width.to_bytes(4, "big") + height.to_bytes(4, "big")
            + b"\x08\x06\x00\x00\x00" + b"\x00\x00\x00\x00")


def jpeg_bytes(width=7, height=5, nf=3, app=False):
    sof = (b"\xff\xc0" + (8 + 3 * nf).to_bytes(2, "big") + b"\x08" + height.to_bytes(2, "big")
           + width.to_bytes(2, "big") + bytes([nf]) + b"\x01\x11\x00" * nf)
    prefix = b""
    if app:
        payload = b"x" * 14
        prefix = b"\xff\xe0" + (len(payload) + 2).to_bytes(2, "big") + payload
    return b"\xff\xd8" + prefix + sof


def gif_bytes(width=320, height=200):
    return b"GIF89a" + width.to_bytes(2, "little") + height.to_bytes(2, "little") + b"\x00\x00\x00"


def webp_chunk(kind, payload, *, chunk_size=None, riff_size=None):
    size = len(payload) if chunk_size is None else chunk_size
    riff = 12 + size if riff_size is None else riff_size
    return b"RIFF" + riff.to_bytes(4, "little") + b"WEBP" + kind + size.to_bytes(4, "little") + payload


def vp8_payload(width, height, extra_bits=0):
    return (b"\x00\x00\x00\x9d\x01\x2a" + ((width & 0x3FFF) | extra_bits).to_bytes(2, "little")
            + (height & 0x3FFF).to_bytes(2, "little"))


def webp_vp8(width, height, extra_bits=0):
    return webp_chunk(b"VP8 ", vp8_payload(width, height, extra_bits))


def webp_vp8l(width, height):
    bits = (width - 1) | ((height - 1) << 14)
    return webp_chunk(b"VP8L", b"\x2f" + bits.to_bytes(4, "little"))


def webp_vp8x(width, height):
    payload = b"\x00" * 4 + (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little")
    return webp_chunk(b"VP8X", payload)


def image_parts(item):
    if not isinstance(item, dict) or not isinstance(item.get("content"), list):
        return []
    return [part for part in item["content"] if isinstance(part, dict)
            and part.get("type") in ("input_image", "image", "image_url")]


def item_text(item):
    content = item.get("content") if isinstance(item, dict) else None
    if isinstance(content, str):
        return content
    return "".join(str(part.get("text", "")) for part in content or [] if isinstance(part, dict))


def _provider_script(provider, turns):
    script = []
    counter = 0
    for turn in turns:
        if "text" in turn:
            if provider == providers.RESPONSES:
                script.append([say(turn["text"])])
            elif provider == providers.CHAT:
                script.append({"content": turn["text"]})
            else:
                script.append([text(turn["text"])])
            continue
        if "error" in turn:
            status, payload = turn["error"]
            script.append(("error", status, payload))
            continue
        blocks = []
        for spec in turn["calls"]:
            name, args = spec[0], spec[1]
            call_id = spec[2] if len(spec) > 2 else None
            counter += 1
            if provider == providers.RESPONSES:
                if call_id is None:
                    blocks.append(call(name, counter, **args))
                else:
                    blocks.append({"type": "function_call", "id": f"fc_{name}_{counter}",
                                   "call_id": call_id, "name": name, "arguments": json.dumps(args)})
            elif provider == providers.CHAT:
                extra = {"id": call_id} if call_id else {}
                blocks.append((name, args, extra) if extra else (name, args))
            else:
                blocks.append({"type": "tool_use", "id": call_id or f"toolu_{name}_{counter}",
                               "name": name, "input": args})
        if provider == providers.RESPONSES:
            script.append(blocks)
        elif provider == providers.CHAT:
            script.append({"content": None, "tool_calls": blocks})
        else:
            script.append(blocks)
    return script


def _provider_setup(provider, monkeypatch, turns):
    script = _provider_script(provider, turns)
    if provider == providers.RESPONSES:
        srv = FakeResponses(script)
        return srv, srv.url, {}
    if provider == providers.CHAT:
        srv = FakeChat(script)
        return srv, srv.url + "/v1", {"provider": providers.CHAT, "model": "some/model"}
    monkeypatch.setenv("FH_VIEW_KEY", "sk-ant-test")
    srv = FakeAnthropic(script)
    return srv, srv.url, {"provider": provider, "api_key_env": "FH_VIEW_KEY",
                          "model": "claude-opus-5-5", "pricing_per_token": None}


def _wire_for(provider, request):
    return request["input"] if provider == providers.RESPONSES else request["messages"]


def _layout(provider, items):
    if provider == providers.RESPONSES:
        calls = [(i, item.get("call_id")) for i, item in enumerate(items)
                 if item.get("type") == "function_call"]
        outputs = [(i, item.get("call_id"), item.get("output")) for i, item in enumerate(items)
                   if item.get("type") == "function_call_output"]
    elif provider == providers.CHAT:
        calls = [(i, c.get("id")) for i, item in enumerate(items) if item.get("role") == "assistant"
                 for c in item.get("tool_calls") or []]
        outputs = [(i, item.get("tool_call_id"), item.get("content")) for i, item in enumerate(items)
                   if item.get("role") == "tool"]
    else:
        calls = [(i, b.get("id")) for i, item in enumerate(items) if item.get("role") == "assistant"
                 for b in (item.get("content") if isinstance(item.get("content"), list) else [])
                 if isinstance(b, dict) and b.get("type") == "tool_use"]
        outputs = [(i, b.get("tool_use_id"), b.get("content")) for i, item in enumerate(items)
                   for b in (item.get("content") if isinstance(item.get("content"), list) else [])
                   if isinstance(b, dict) and b.get("type") == "tool_result"]
    images = [i for i, item in enumerate(items) if item.get("role") == "user" and image_parts(item)]
    return calls, outputs, images


def _call_names(provider, items):
    if provider == providers.RESPONSES:
        return [item.get("name") for item in items if item.get("type") == "function_call"]
    if provider == providers.CHAT:
        return [c["function"]["name"] for item in items if item.get("role") == "assistant"
                for c in item.get("tool_calls") or []]
    return [b.get("name") for item in items if item.get("role") == "assistant"
            for b in (item.get("content") if isinstance(item.get("content"), list) else [])
            if isinstance(b, dict) and b.get("type") == "tool_use"]


def _is_note(item):
    return (isinstance(item, dict) and item.get("role") in ("developer", "system", "user")
            and not image_parts(item) and item_text(item).startswith("[harness]"))


def _contiguous(indices):
    unique = set(indices)
    return bool(unique) and set(range(min(unique), max(unique) + 1)) <= unique


class _BlockingGate(threading.Event):
    """Blocks the first gated tool until the test cancels and releases it."""

    def __init__(self):
        super().__init__()
        self.waiting = threading.Event()

    def wait(self, timeout=None):
        self.waiting.set()
        return super().wait(timeout)


class _SecondCallGate(threading.Event):
    """Lets one gated tool through, then blocks the next until the test cancels and releases it."""

    def __init__(self):
        super().__init__()
        self.waits = 0
        self.waiting = threading.Event()

    def wait(self, timeout=None):
        self.waits += 1
        if self.waits == 1:
            return True
        self.waiting.set()
        return super().wait(timeout)


# ---- P0: the tool end to end ----------------------------------------------------------------------- #
@pytest.mark.parametrize("outside", [False, True], ids=["relative", "absolute"])
def test_view_image_e2e_metadata_order_and_journal(tmp_path, outside):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    data = png_bytes(7, 5)
    if outside:
        image = tmp_path / "outside" / "pic.png"
        image.parent.mkdir()
        arg = str(image)
    else:
        image = work / "pic.png"
        arg = "pic.png"
    image.write_bytes(data)
    srv = FakeResponses([[call("view_image", 1, path=arg)], [say("seen")]])
    try:
        h = make_session(tmp_path, srv.url)
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()

    items = transcript(h)
    call_index = next(i for i, item in enumerate(items) if item.get("type") == "function_call")
    assert items[call_index]["name"] == "view_image"
    assert json.loads(items[call_index]["arguments"]) == {"path": arg}
    output = items[call_index + 1]
    assert output["type"] == "function_call_output" and output["call_id"] == "call_view_image_1"
    image_item = items[call_index + 2]
    caption, part = image_item["content"]
    assert caption == {"type": "input_text", "text": f"[harness] view_image {arg}"}
    encoded = base64.b64encode(data).decode()
    assert part["type"] == "input_image" and part["image_url"] == "data:image/png;base64," + encoded
    result = output["output"]
    for fact in (f"Image: {arg}", "Format: PNG", "Dimensions: 7x5", f"Size: {len(data)} bytes", INCLUDED):
        assert fact in result

    sent = srv.requests[1]["input"]
    fc = next(i for i, item in enumerate(sent) if item.get("type") == "function_call")
    out = next(i for i, item in enumerate(sent) if item.get("type") == "function_call_output")
    pictures = [i for i, item in enumerate(sent) if item.get("role") == "user" and image_parts(item)]
    assert out == fc + 1 and pictures == [fc + 2]
    assert sent[pictures[0]]["content"][0]["text"] == f"[harness] view_image {arg}"
    assert sent[pictures[0]]["content"][1]["image_url"] == "data:image/png;base64," + encoded

    raw = (h / "log" / "journal.jsonl").read_text()
    records = [json.loads(line) for line in raw.splitlines()]
    results = [r for r in records if r["kind"] == "tool_result" and r.get("tool") == "view_image"]
    assert len(results) == 1
    entry = results[0]
    assert entry["ok"] is True and entry["format"] == "PNG"
    assert entry["width"] == 7 and entry["height"] == 5 and entry["bytes"] == len(data)
    assert entry["call_id"] == "call_view_image_1"
    assert Path(entry["path"]).resolve() == image.resolve()
    assert "data:image" not in raw and encoded not in raw
    assert meta(h)["status"] == "done"


@pytest.mark.parametrize("case", [
    "missing-arg", "empty", "whitespace", "nul", "lone-surrogate", "extra-max-width", "extra-field",
    "missing-file", "directory", "not-an-image", "oversize",
])
def test_view_image_errors_leave_no_image_or_confirmation(tmp_path, case):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "pic.png").write_bytes(png_bytes(7, 5))
    (work / "sub").mkdir()
    (work / "note.txt").write_text("not an image", encoding="utf-8")
    args = {
        "missing-arg": {}, "empty": {"path": ""}, "whitespace": {"path": "  "},
        "nul": {"path": "a\x00b.png"}, "lone-surrogate": {"path": "\ud800"},
        "extra-max-width": {"path": "pic.png", "max_width": 100},
        "extra-field": {"path": "pic.png", "detail": "high"},
        "missing-file": {"path": "nope.png"}, "directory": {"path": "sub"},
        "not-an-image": {"path": "note.txt"}, "oversize": {"path": "pic.png"},
    }[case]
    fact = {
        "missing-arg": "path", "empty": "nothing was run", "whitespace": "nothing was run",
        "nul": "NUL", "lone-surrogate": "UTF-8", "extra-max-width": "nothing was run",
        "extra-field": "nothing was run", "missing-file": "view_image:",
        "directory": "regular file", "not-an-image": "PNG", "oversize": "limit",
    }[case]
    config = {"image_max_bytes": 10} if case == "oversize" else {}
    srv = FakeResponses([[call("view_image", 1, **args)], [say("recovered")]])
    try:
        h = make_session(tmp_path, srv.url, **config)
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()

    items = transcript(h)
    assert not [part for item in items for part in image_parts(item)]
    sent = srv.requests[1]["input"]
    assert not [part for item in sent for part in image_parts(item)]
    assert not [item for item in sent if item_text(item).startswith("[harness] view_image ")]
    outputs = [item["output"] for item in sent if item.get("type") == "function_call_output"]
    assert len(outputs) == 1
    assert outputs[0].startswith("view_image:") and INCLUDED not in outputs[0]
    assert fact in outputs[0]

    raw = (h / "log" / "journal.jsonl").read_text()
    records = [json.loads(line) for line in raw.splitlines()]
    assert not [r for r in records if r["kind"] == "tool_result" and r.get("tool") == "view_image"]
    errors = [r for r in records if r["kind"] == "tool_error" and r.get("tool") == "view_image"]
    assert len(errors) == 1 and errors[0]["call_id"] == "call_view_image_1"
    assert "data:image" not in raw and base64.b64encode(png_bytes(7, 5)).decode() not in raw
    assert meta(h)["status"] == "done" and meta(h)["crashes"] == 0


def test_view_image_accepts_a_file_exactly_at_the_configured_limit(tmp_path):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    data = png_bytes(7, 5)
    (work / "pic.png").write_bytes(data)
    srv = FakeResponses([[call("view_image", 1, path="pic.png")], [say("ok")]])
    try:
        h = make_session(tmp_path, srv.url, image_max_bytes=len(data))
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    assert [part for item in transcript(h) for part in image_parts(item)]


def test_view_image_is_hidden_and_rejected_when_tools_are_disabled(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "pic.png").write_bytes(png_bytes(7, 5))
    monkeypatch.setenv(shellenv.ENV_DISABLE_TOOLS, "1")
    srv = FakeResponses([[call("view_image", 1, path="pic.png")], [say("ok")]])
    try:
        h = make_session(tmp_path, srv.url)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.log_to_stderr = False
        assert agent.run() == 0
    finally:
        srv.close()
    assert agent.tools == []
    assert "view_image(path)" not in agent.prompt and "Tools: bash, view_image." not in agent.prompt
    assert "Use view_image" not in agent.prompt
    assert srv.requests[0]["tools"] == []
    items = transcript(h)
    assert not [part for item in items for part in image_parts(item)]
    outputs = [item["output"] for item in items if item.get("type") == "function_call_output"]
    assert len(outputs) == 1 and outputs[0].startswith("view_image:") and INCLUDED not in outputs[0]
    raw = (h / "log" / "journal.jsonl").read_text()
    records = [json.loads(line) for line in raw.splitlines()]
    assert [r for r in records if r["kind"] == "tool_error" and r.get("tool") == "view_image"]
    assert not [r for r in records if r["kind"] == "tool_result" and r.get("tool") == "view_image"]


# ---- header bounds and metadata --------------------------------------------------------------------- #
VALID_HEADERS = [
    ("png", png_bytes(640, 480), {"w": 640, "h": 480}),
    ("png-max-bound", png_bytes(2**31 - 1, 1), {"w": 2**31 - 1, "h": 1}),
    ("gif", gif_bytes(320, 200), {"w": 320, "h": 200}),
    ("jpeg-nf1", jpeg_bytes(10, 20, nf=1), {"w": 10, "h": 20}),
    ("jpeg-nf3", jpeg_bytes(7, 5, nf=3), {"w": 7, "h": 5}),
    ("jpeg-nf4", jpeg_bytes(1024, 768, nf=4), {"w": 1024, "h": 768}),
    ("jpeg-app0", jpeg_bytes(11, 13, nf=3, app=True), {"w": 11, "h": 13}),
    ("webp-vp8", webp_vp8(320, 240), {"w": 320, "h": 240}),
    ("webp-vp8-scaled-bits", webp_vp8(320, 240, extra_bits=0xC000), {"w": 320, "h": 240}),
    ("webp-vp8l", webp_vp8l(100, 50), {"w": 100, "h": 50}),
    ("webp-vp8x", webp_vp8x(800, 600), {"w": 800, "h": 600}),
]

BROKEN_HEADERS = [
    ("png-sig-plus-0x01", PNG_SIG + b"\x01" + b"\x00" * 40),
    ("png-truncated", png_bytes()[:32]),
    ("png-zero-width", png_bytes(0, 5)),
    ("png-zero-height", png_bytes(5, 0)),
    ("png-too-wide", png_bytes(2**31, 5)),
    ("png-bad-ihdr-length", PNG_SIG + b"\x00\x00\x00\x0cIHDR" + b"\x00" * 40),
    ("png-bad-ihdr-type", PNG_SIG + b"\x00\x00\x00\rXHDR" + b"\x00" * 40),
    ("gif89atest", b"GIF89atest"),
    ("gif-truncated", b"GIF89a\x01\x02"),
    ("gif-zero-width", gif_bytes(0, 200)),
    ("jpeg-sof-too-short", b"\xff\xd8\xff\xc0\x00\x07\x08\x00\x01\x00\x02"),
    ("jpeg-sof-truncated", b"\xff\xd8\xff\xc0\x00\x11\x08\x00\x01\x00\x02"),
    ("jpeg-zero-components", jpeg_bytes(7, 5, nf=0)),
    ("jpeg-component-count-mismatch",
     b"\xff\xd8\xff\xc0\x00\x11\x08\x00\x05\x00\x07\x02" + b"\x00" * 9),
    ("webp-zero-chunk-size", webp_chunk(b"VP8 ", vp8_payload(320, 240), chunk_size=0)),
    ("webp-zero-riff-size", webp_chunk(b"VP8 ", vp8_payload(320, 240), riff_size=0)),
    ("webp-riff-too-small", webp_chunk(b"VP8 ", vp8_payload(320, 240), riff_size=21)),
    ("webp-truncated", webp_vp8(320, 240)[:-1]),
    ("webp-bad-kind", webp_chunk(b"JUNK", b"\x00" * 10)),
    ("webp-bad-vp8-start-code", webp_chunk(b"VP8 ", b"\x00" * 10)),
    ("webp-bad-vp8l-signature", webp_chunk(b"VP8L", b"\x00" * 5)),
]


@pytest.mark.parametrize(("head", "expected"), [
    pytest.param(head, expected, id=name) for name, head, expected in VALID_HEADERS
])
def test_dimensions_reads_valid_png_gif_jpeg_and_webp_headers(head, expected):
    assert imagetool.dimensions(head) == expected


@pytest.mark.parametrize("head", [pytest.param(head, id=name) for name, head in BROKEN_HEADERS])
def test_dimensions_rejects_damaged_or_truncated_headers(head):
    assert imagetool.dimensions(head) == {}


def test_metadata_and_summary_use_unknown_for_damaged_headers(tmp_path):
    path = tmp_path / "damaged.png"
    path.write_bytes(PNG_SIG + b"\x00" * 16)
    data, details = imagetool.read(path, 1_000_000)
    assert data == path.read_bytes()
    assert details == {"path": str(path), "format": "PNG", "bytes": 24, "width": None, "height": None}
    summary = imagetool.summary("damaged.png", details)
    assert "Dimensions: unknown" in summary and "0x0" not in summary and INCLUDED in summary


def test_agent_image_size_handles_data_url_without_base64_and_damaged_headers(tmp_path):
    mod = load_runtime(tmp_path / "session")
    assert mod.image_size("data:image/png;charset=utf-8") == {"kb": 0}
    damaged = base64.b64encode(PNG_SIG + b"\x00" * 16).decode()
    assert mod.image_size("data:image/png;base64," + damaged) == {"kb": 0}
    valid = base64.b64encode(png_bytes(7, 5)).decode()
    assert mod.image_size("data:image/png;base64," + valid) == {"kb": 0, "w": 7, "h": 5}


# ---- wire order across providers -------------------------------------------------------------------- #
@pytest.mark.parametrize(("scenario", "call_names", "call_count", "image_count"), [
    ("single", ["view_image"], 1, 1),
    ("two-view", ["view_image", "view_image"], 2, 2),
    ("view-and-write", ["view_image", "write_file"], 2, 1),
    ("error-middle", ["view_image", "view_image", "view_image"], 3, 2),
])
def test_view_image_wire_order_across_provider_formats(tmp_path, scenario, call_names, call_count, image_count):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    one, two = png_bytes(7, 5), png_bytes(9, 4)
    (work / "one.png").write_bytes(one)
    (work / "two.png").write_bytes(two)
    paths = {
        "single": ["one.png"],
        "two-view": ["one.png", "two.png"],
        "view-and-write": ["one.png", None],
        "error-middle": ["one.png", "missing.png", "two.png"],
    }[scenario]
    calls = []
    for n, path in enumerate(paths, 1):
        if path is None:
            calls.append(call("write_file", n, description="Note", path="note.txt", content="written"))
        else:
            calls.append(call("view_image", n, path=path))
    config = {"file_tools": {"enabled": True}} if scenario == "view-and-write" else {}
    srv = FakeResponses([calls, [say("done")]])
    try:
        h = make_session(tmp_path, srv.url, **config)
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    items = transcript(h)
    start = next(i for i, item in enumerate(items)
                 if item.get("type") in ("function_call", "function_call_output")
                 or (item.get("role") == "user" and image_parts(item)))
    batch = items[start:start + call_count * 2 + image_count]
    assert [item.get("name") for item in batch[:call_count]] == call_names
    assert all(item.get("type") == "function_call" for item in batch[:call_count])
    outputs = batch[call_count:call_count * 2]
    assert all(item.get("type") == "function_call_output" for item in outputs)
    assert [item["call_id"] for item in outputs] == [
        f"call_{name}_{n}" for n, name in enumerate(call_names, 1)
    ]
    pictures = batch[call_count * 2:]
    assert len(pictures) == image_count
    assert all(item.get("role") == "user" and image_parts(item) for item in pictures)
    if scenario == "view-and-write":
        assert (work / "note.txt").read_text() == "written"
    assert INCLUDED in outputs[0]["output"]
    if scenario == "error-middle":
        assert outputs[1]["output"].startswith("view_image:")
        assert INCLUDED not in outputs[1]["output"]

    expected_by_scenario = {
        "single": [("one.png", one)],
        "two-view": [("one.png", one), ("two.png", two)],
        "view-and-write": [("one.png", one)],
        "error-middle": [("one.png", one), ("two.png", two)],
    }
    expected_images = [(f"[harness] view_image {path}", data)
                       for path, data in expected_by_scenario[scenario]]
    assert len(expected_images) == image_count
    for item, (caption, data) in zip(pictures, expected_images):
        assert item["content"][0]["text"] == caption
        assert item["content"][1]["image_url"] == "data:image/png;base64," + base64.b64encode(data).decode()

    # Chat Completions conversion: assistant tool_calls, every tool result, then the image messages.
    chat = providers.convert(items, providers.RESPONSES, providers.CHAT)
    assistant_i = next(i for i, m in enumerate(chat) if m.get("role") == "assistant" and m.get("tool_calls"))
    tool_ids = [c["id"] for c in chat[assistant_i]["tool_calls"]]
    assert [c["function"]["name"] for c in chat[assistant_i]["tool_calls"]] == call_names
    tool_indices = [i for i, m in enumerate(chat) if m.get("role") == "tool"]
    assert [chat[i]["tool_call_id"] for i in tool_indices] == tool_ids
    assert all(i > assistant_i for i in tool_indices)
    chat_images = [(i, m) for i, m in enumerate(chat) if m.get("role") == "user"
                   and any(p.get("type") == "image_url" for p in m.get("content", [])
                           if isinstance(p, dict))]
    assert len(chat_images) == image_count
    assert all(i > max(tool_indices) for i, _ in chat_images)
    for (_, message), (caption, data) in zip(chat_images, expected_images):
        assert message["content"][0] == {"type": "text", "text": caption}
        assert message["content"][1] == {
            "type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(data).decode()}}

    # chat_to_responses keeps the same barrier and image captions.
    back = providers.chat_to_responses(chat)
    back_outputs = [i for i, it in enumerate(back) if it.get("type") == "function_call_output"]
    back_images = [i for i, it in enumerate(back) if it.get("role") == "user" and image_parts(it)]
    assert len(back_outputs) == call_count and len(back_images) == image_count
    assert max(back_outputs) < min(back_images)
    assert back_images == list(range(min(back_images), min(back_images) + image_count))

    # Anthropic conversion: tool_result blocks stay contiguous before the multimodal user message.
    anthropic = providers.convert(items, providers.RESPONSES, providers.ANTHROPIC)
    uses = [b for m in anthropic if m.get("role") == "assistant" for b in m.get("content", [])
            if isinstance(b, dict) and b.get("type") == "tool_use"]
    assert [u["name"] for u in uses] == call_names
    results = [(mi, b) for mi, m in enumerate(anthropic)
               for b in (m.get("content") if isinstance(m.get("content"), list) else [])
               if isinstance(b, dict) and b.get("type") == "tool_result"]
    assert len(results) == call_count
    last_result = max(mi for mi, _ in results)
    image_blocks = [(mi, b) for mi, m in enumerate(anthropic)
                    for b in (m.get("content") if isinstance(m.get("content"), list) else [])
                    if isinstance(b, dict) and b.get("type") == "image"]
    assert len(image_blocks) == image_count and all(mi > last_result for mi, _ in image_blocks)
    for (_, block), (_, data) in zip(image_blocks, expected_images):
        assert block["source"] == {"type": "base64", "media_type": "image/png",
                                   "data": base64.b64encode(data).decode()}

    # Copilot's Chat-shaped bridge imports every tool completion before any image-bearing user message.
    from freehand import copilot_bridge
    copilot_items = providers.convert(items, providers.RESPONSES, providers.COPILOT)
    events = copilot_bridge.history(copilot_items)
    completes = [i for i, ev in enumerate(events) if ev["type"] == "tool.execution_complete"]
    user_images = [(i, ev) for i, ev in enumerate(events)
                   if ev["type"] == "user.message" and ev["data"].get("attachments")]
    assert len(completes) == call_count and len(user_images) == image_count
    assert all(i > max(completes) for i, _ in user_images)
    for (_, ev), (caption, data) in zip(user_images, expected_images):
        assert ev["data"]["content"] == caption
        assert [a["data"] for a in ev["data"]["attachments"]] == [base64.b64encode(data).decode()]


@pytest.mark.parametrize("provider", ["openai-chat", "anthropic"])
def test_view_image_wire_order_for_chat_and_anthropic_servers(tmp_path, monkeypatch, provider):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    data = png_bytes(7, 5)
    (work / "one.png").write_bytes(data)
    encoded = base64.b64encode(data).decode()
    if provider == "anthropic":
        monkeypatch.setenv("FH_VIEW_KEY", "sk-ant-test")
        srv = FakeAnthropic([[tool_use("view_image", 1, path="one.png"),
                              tool_use("view_image", 2, path="missing.png")], [text("done")]])
        config = {"provider": "anthropic", "api_key_env": "FH_VIEW_KEY", "model": "claude-opus-5-5",
                  "pricing_per_token": None}
        url = srv.url
    else:
        srv = FakeChat([{"tool_calls": [("view_image", {"path": "one.png"}),
                                        ("view_image", {"path": "missing.png"})]}, {"content": "done"}])
        config = {"provider": "openai-chat", "model": "some/model"}
        url = srv.url + "/v1"
    try:
        h = make_session(tmp_path, url, **config)
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    request = srv.requests[1]
    if provider == "openai-chat":
        messages = request["messages"]
        assert messages[0]["role"] == "system" and "view_image" in messages[0]["content"]
        assert [t["function"]["name"] for t in request["tools"]] == default_tool_names()
        assistant_i = next(i for i, m in enumerate(messages)
                           if m.get("role") == "assistant" and m.get("tool_calls"))
        assert [c["function"]["name"] for c in messages[assistant_i]["tool_calls"]] == [
            "view_image", "view_image"]
        tool_indices = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
        image_indices = [i for i, m in enumerate(messages) if m.get("role") == "user"
                         and any(p.get("type") == "image_url" for p in m.get("content", [])
                                 if isinstance(p, dict))]
        assert len(tool_indices) == 2 and len(image_indices) == 1
        assert all(i > assistant_i for i in tool_indices)
        assert image_indices[0] == max(tool_indices) + 1
        tools = [messages[i] for i in tool_indices]
        assert INCLUDED in tools[0]["content"] and tools[1]["content"].startswith("view_image:")
        assert INCLUDED not in tools[1]["content"]
        image = messages[image_indices[0]]
        assert image["content"][0] == {"type": "text", "text": "[harness] view_image one.png"}
        assert image["content"][1] == {"type": "image_url",
                                       "image_url": {"url": "data:image/png;base64," + encoded}}
    else:
        assert "view_image" in request["system"]
        assert [t["name"] for t in request["tools"]] == default_tool_names()
        messages = request["messages"]
        assistant_i = next(i for i, m in enumerate(messages) if m.get("role") == "assistant")
        uses = [b for b in messages[assistant_i]["content"] if b.get("type") == "tool_use"]
        assert [u["name"] for u in uses] == ["view_image", "view_image"]
        results = [(i, b) for i, m in enumerate(messages)
                   for b in (m.get("content") if isinstance(m.get("content"), list) else [])
                   if isinstance(b, dict) and b.get("type") == "tool_result"]
        assert len(results) == 2
        last_result = max(i for i, _ in results)
        images = [(i, m) for i, m in enumerate(messages) if i > last_result
                  and any(b.get("type") == "image" for b in m.get("content", [])
                          if isinstance(b, dict))]
        assert len(images) == 1 and images[0][0] == last_result + 1
        blocks = images[0][1]["content"]
        assert {"type": "text", "text": "[harness] view_image one.png"} in blocks
        image_block = next(b for b in blocks if b.get("type") == "image")
        assert image_block["source"] == {"type": "base64", "media_type": "image/png", "data": encoded}
        assert INCLUDED in results[0][1]["content"] and results[1][1]["content"].startswith("view_image:")
        assert INCLUDED not in results[1][1]["content"]


# ---- P0: UI, control and export --------------------------------------------------------------------- #
def test_control_history_and_html_export_render_view_image_success_and_failure(tmp_path):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    data = png_bytes(7, 5)
    (work / "pic.png").write_bytes(data)
    big = data + b"\x00" * 10
    (work / "big.png").write_bytes(big)
    bad_path = "<img src=x>.png"
    srv = FakeResponses([[call("view_image", 1, path="pic.png"),
                          call("view_image", 2, path="big.png"),
                          call("view_image", 3, path=bad_path)], [say("done")]])
    try:
        h = make_session(tmp_path, srv.url, image_max_bytes=len(data))
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    entries = [e for e in control.history(h) if e.get("type") == "tool" and e.get("name") == "view_image"]
    assert len(entries) == 3
    good, too_big, missing = entries
    assert good["ok"] is True and good["status"] == "" and good["done"] is True
    assert "pic.png" in good["output"]
    for failed in (too_big, missing):
        assert failed["ok"] is False and failed["status"] == "failed" and failed["done"] is True
        assert failed["output"].startswith("view_image:") and INCLUDED not in failed["output"]
    assert "limit" in too_big["output"] and bad_path in missing["output"]

    document = export.export_html(h)
    encoded = base64.b64encode(data).decode()
    assert f'src="data:image/png;base64,{encoded}"' in document
    assert base64.b64encode(big).decode() not in document
    blocks = re.findall(r'<details class="tool bad">.*?</details>', document, re.S)
    assert len(blocks) == 2
    big_block = next(block for block in blocks if "big.png" in block)
    missing_block = next(block for block in blocks if html.escape(bad_path) in block)
    assert all("<img" not in block and "view_image:" in block for block in (big_block, missing_block))
    assert "<img src=x>" not in missing_block


def test_controller_live_tool_end_reports_view_image_success_and_failure(tmp_path, isolated_home):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "pic.png").write_bytes(png_bytes(7, 5))
    session._atomic_write_json(isolated_home / "models.json", {"models": {
        "fake": {"input_modalities": ["image", "text"]}}})
    srv = FakeResponses([[call("view_image", 1, path="pic.png"),
                          call("view_image", 2, path="missing.png")], [say("done")]])
    try:
        session.save_setting("api_base", srv.url)
        session.save_setting("model", "fake")
        session.save_setting("auth", "none")
        session.save_setting("session_titles", "off")
        session.set_trust(work, False)
        directory = session.create(work, interactive=True, web=True)
        ctl = control.Controller(directory, work)
        try:
            assert ctl.send("look") == "started"
            ctl.worker.join(30)
            assert not ctl.worker.is_alive()
            events = list(ctl.buffer)
        finally:
            ctl.close()
    finally:
        srv.close()
    ends = {e["call_id"]: e for e in events if e.get("type") == "tool_end" and e.get("name") == "view_image"}
    assert set(ends) == {"call_view_image_1", "call_view_image_2"}
    assert ends["call_view_image_1"]["ok"] is True and ends["call_view_image_1"]["status"] == ""
    assert INCLUDED in ends["call_view_image_1"]["output"]
    assert ends["call_view_image_2"]["ok"] is False and ends["call_view_image_2"]["status"] == "failed"
    assert ends["call_view_image_2"]["output"].startswith("view_image:")
    first_message = srv.requests[0]["input"][0]["content"][0]["text"]
    assert "Input modalities (model catalog, session start): text, image" in first_message


# ---- P0: cancellation and interruption -------------------------------------------------------------- #
@pytest.mark.parametrize("kind", ["cancelled", "keyboard-interrupt"])
def test_view_image_then_stop_closes_open_call_before_the_image(tmp_path, kind):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    data = png_bytes(7, 5)
    (work / "pic.png").write_bytes(data)
    second = (call("bash", 2, command="sleep 30") if kind == "cancelled" else
              call("write_file", 2, description="Note", path="note.txt", content="x"))
    srv = FakeResponses([[call("view_image", 1, path="pic.png"), second], [say("continued")]])
    config = {"file_tools": {"enabled": True}} if kind == "keyboard-interrupt" else {}
    try:
        h = make_session(tmp_path, srv.url, **config)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.log_to_stderr = False
        agent.start()
        if kind == "cancelled":
            def cancel_tool(args, number):
                raise mod.Cancelled()
            agent.tool_bash = cancel_tool
            error_type = mod.Cancelled
        else:
            def stop_on_second(kind_, payload):
                if kind_ == "tool_start" and payload.get("name") == "write_file":
                    raise KeyboardInterrupt
            agent.observer = stop_on_second
            error_type = KeyboardInterrupt
        with pytest.raises(error_type):
            agent.submit("look")
        assert agent.submit("continue") == ("replied", "continued")
    finally:
        srv.close()

    items = transcript(h)
    second_id = "call_bash_2" if kind == "cancelled" else "call_write_file_2"
    call_indices = [i for i, item in enumerate(items) if item.get("type") == "function_call"]
    output_indices = [i for i, item in enumerate(items) if item.get("type") == "function_call_output"]
    picture_indices = [i for i, item in enumerate(items) if item.get("role") == "user" and image_parts(item)]
    assert len(call_indices) == 2 and len(output_indices) == 2 and len(picture_indices) == 1
    assert max(call_indices) < min(output_indices)
    assert output_indices[-1] + 1 == picture_indices[0]
    outputs = {item["call_id"]: item["output"] for item in items if item.get("type") == "function_call_output"}
    assert INCLUDED in outputs["call_view_image_1"]
    assert "[interrupted by the user before this finished]" in outputs[second_id]
    note_indices = [i for i, item in enumerate(items) if "interrupted your previous turn" in item_text(item)]
    assert len(note_indices) == 1 and note_indices[0] > picture_indices[0]
    assert not providers.Responses().open_calls(items)
    saved = json.loads((h / "transcript.json").read_text())["items"]
    assert not providers.Responses().open_calls(saved)
    reloaded = mod.Agent(h)
    reloaded.log_to_stderr = False
    reloaded.start()
    assert not providers.Responses().open_calls(reloaded.items)
    assert not (work / "note.txt").exists()


# ---- P1: context, compaction, rewinds and modalities ------------------------------------------------- #
def _view_image_message(path, data):
    encoded = base64.b64encode(data).decode()
    return {"type": "message", "role": "user", "content": [
        {"type": "input_text", "text": f"[harness] view_image {path}"},
        {"type": "input_image", "image_url": "data:image/png;base64," + encoded}]}


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT, providers.ANTHROPIC])
def test_compaction_protects_pending_view_image_until_the_next_assistant_output(provider):
    data = png_bytes(7, 5)
    responses_items = [
        {"type": "message", "role": "user",
         "content": [{"type": "input_text", "text": "old request " + "x" * 12000}]},
        say("old answer " + "y" * 6000),
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "current task"}]},
        call("view_image", 1, path="pic.png"),
        {"type": "function_call_output", "call_id": "call_view_image_1",
         "output": "Image: pic.png\n" + "metadata " * 600},
        _view_image_message("pic.png", data),
        {"type": "message", "role": "user",
         "content": [{"type": "input_text", "text": "queued follow-up " + "z" * 1200}]},
    ]
    native = providers.convert(responses_items, providers.RESPONSES, provider)
    planner = providers.get(provider)
    result = compaction.prepare(native, 0)
    assert result is not None
    assert result["kept"] == native[result["cut"]:]
    assert any(ui.is_view_image_item(item) for item in result["kept"])
    assert "queued follow-up" in compaction.serialize(result["kept"], planner)
    assert not providers.get(provider).open_calls(result["kept"])
    summarized = compaction.serialize(result["history"], planner) + compaction.serialize(result["prefix"], planner)
    assert "[harness] view_image" not in summarized and "queued follow-up" not in summarized

    ended_items = providers.convert(responses_items[:6] + [say("I saw the image. " + "q" * 4000)]
                                    + responses_items[6:], providers.RESPONSES, provider)
    ended = compaction.prepare(ended_items, 0)
    assert ended is not None
    assert not any(ui.is_view_image_item(item) for item in ended["kept"])
    assert "[harness] view_image" in (compaction.serialize(ended["history"], planner)
                                      + compaction.serialize(ended["prefix"], planner))


def test_agent_compaction_keeps_pending_view_image_out_of_the_summary_request(tmp_path):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    data = png_bytes(7, 5)
    (work / "pic.png").write_bytes(data)
    srv = FakeResponses([[call("view_image", 1, path="pic.png")], [say("checkpoint")], [say("finished")]])
    try:
        h = make_session(tmp_path, srv.url,
                         compaction={"enabled": True, "threshold_tokens": 500, "keep_recent_tokens": 0})
        (h / "task.md").write_text("Create hello.txt containing hello.\n" + "context detail " * 2500,
                                   encoding="utf-8")
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.log_to_stderr = False

        def queue_after_image(kind, payload):
            if kind == "tool_end" and payload.get("name") == "view_image":
                agent.queue_message("queued follow-up")
        agent.observer = queue_after_image
        assert agent.run() == 0
    finally:
        srv.close()
    assert len(srv.requests) == 3
    summary_input = srv.requests[1]["input"]
    assert not [part for item in summary_input for part in image_parts(item)]
    summary_text = json.dumps(summary_input)
    assert "[harness] view_image" not in summary_text and "queued follow-up" not in summary_text
    final_input = srv.requests[2]["input"]
    pictures = [i for i, item in enumerate(final_input) if item.get("role") == "user" and image_parts(item)]
    queued = [i for i, item in enumerate(final_input) if "queued follow-up" in item_text(item)]
    assert len(pictures) == 1 and queued and queued[0] > pictures[0]
    assert "checkpoint" in json.dumps(final_input)


def human(text):
    return {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}


def view_item(path="foo.png", part_type="input_image"):
    part = ({"type": "input_image", "image_url": "data:image/png;base64,AAAA"}
            if part_type == "input_image" else {"type": "image_url", "image_url": {"url": "data:..."}})
    return {"type": "message", "role": "user", "content": [
        {"type": "input_text", "text": f"[harness] view_image {path}"}, part]}


VIEW_IMAGE_ITEMS = [
    pytest.param(view_item(), True, id="caption-plus-input-image"),
    pytest.param({"role": "user", "content": [
        {"type": "text", "text": "[harness] view_image foo.png"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}, True, id="chat-image-url"),
    pytest.param({"role": "user", "content": [
        {"type": "text", "text": "[harness] view_image foo.png"},
        {"type": "text", "text": providers.IMAGE_REMOVED}]}, True, id="caption-plus-removed-marker"),
    pytest.param({"role": "user", "content":
                  "[harness] view_image foo.png" + providers.IMAGE_REMOVED}, True, id="merged-string"),
    pytest.param({"role": "user", "content": [
        {"type": "input_text", "text": "[harness] view_image foo.png" + providers.IMAGE_REMOVED}]},
        True, id="merged-single-block"),
    pytest.param({"role": "user", "content": "[harness] view_image foo.png"}, False, id="human-text-only"),
    pytest.param({"role": "user", "content": [
        {"type": "input_text", "text": "[harness] view_image foo.png"}]}, False, id="caption-only-block"),
    pytest.param({"role": "user", "content": [
        {"type": "input_text", "text": "[harness] view_image foo.png"},
        {"type": "text", "text": "something else"}]}, False, id="caption-plus-other-text"),
    pytest.param({"role": "user", "content": [
        {"type": "input_text", "text": "[harness] view_image "},
        {"type": "input_image", "image_url": "data:..."}]}, False, id="empty-path"),
    pytest.param({"role": "user", "content": [
        {"type": "input_text", "text": "not a caption"},
        {"type": "input_image", "image_url": "data:..."}]}, False, id="no-caption"),
    pytest.param({"role": "assistant", "content": [
        {"type": "input_text", "text": "[harness] view_image foo.png"},
        {"type": "input_image", "image_url": "data:..."}]}, False, id="assistant-role"),
    pytest.param({"role": "user", "content": [
        {"type": "input_text", "text": "[harness] view_image foo.png"},
        {"type": "input_image", "image_url": "data:..."},
        {"type": "text", "text": "extra"}]}, False, id="three-parts"),
]


@pytest.mark.parametrize(("item", "expected"), VIEW_IMAGE_ITEMS)
def test_is_view_image_item_recognizes_only_caption_with_attachment_or_marker(item, expected):
    assert ui.is_view_image_item(item) is expected


@pytest.mark.parametrize("note", [
    {"role": "developer", "content": [{"type": "input_text", "text": "[harness] status"}]},
    {"role": "system", "content": "[harness] status"},
    {"role": "user", "content": [{"type": "input_text", "text": "[harness] status"}]},
], ids=["developer", "system", "user-text"])
def test_rewind_cut_point_returns_the_checkpoint_before_harness_notes(note):
    target = "target message"
    items = [human("earlier"), note, note, human(target)]
    assert ui.rewind_cut_point(items, {"items": 1}, target, 0) == 1
    direct = [human("earlier"), human(target)]
    assert ui.rewind_cut_point(direct, {"items": 1}, target, 0) == 1


@pytest.mark.parametrize("barrier", [
    pytest.param(view_item(), id="image"),
    pytest.param({"type": "message", "role": "assistant",
                  "content": [{"type": "output_text", "text": "working"}]}, id="assistant"),
    pytest.param({"type": "function_call_output", "call_id": "call_1", "output": "done"}, id="tool-result"),
])
def test_rewind_cut_point_returns_the_human_after_a_barrier(barrier):
    items = [human("earlier"), barrier, human("target message")]
    assert ui.rewind_cut_point(items, {"items": 1}, "target message", 0) == 2


def test_rewind_cut_point_fallbacks_skip_service_captions_and_match_literal_copies():
    caption = "[harness] view_image repeated.png"
    service = {"type": "message", "role": "user", "content": [
        {"type": "input_text", "text": caption},
        {"type": "input_image", "image_url": "data:image/png;base64,AAAA"}]}
    items = [human("start"), service, human("first repeated"), human("second repeated")]
    assert ui.rewind_cut_point(items, None, "repeated", 0) == 2
    assert ui.rewind_cut_point(items, None, "repeated", 1) == 3
    assert ui.rewind_cut_point(items, None, "repeated", 9) == 3
    assert ui.rewind_cut_point(items, {"items": 99}, "repeated", 1) == 3
    assert ui.rewind_cut_point(items, {"items": 1}, "repeated", 0) == 2
    merged = caption + providers.IMAGE_REMOVED
    copied = [human("start"), {"type": "message", "role": "user", "content": [
        {"type": "input_text", "text": merged}]}]
    assert ui.is_view_image_item(copied[1]) is True
    assert ui.rewind_cut_point(copied, {"items": 1}, merged, 0) == 1
    assert ui.rewind_cut_point(copied, {"items": 1}, "not present", 0) is None
    assert ui.rewind_cut_point(copied, None, merged, 0) is None
    assert ui.rewind_cut_point(items, None, "   ", 0) is None


@pytest.mark.parametrize("status_line", [False, True], ids=["no-status-line", "status-line"])
def test_rewind_cut_point_survives_chat_to_responses_shift(status_line):
    def chat_image(name):
        return {"role": "user", "content": [
            {"type": "text", "text": f"[harness] view_image {name}"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}

    call_a = {"id": "call_a", "type": "function", "function": {"name": "write_file", "arguments": "{}"}}
    call_b = {"id": "call_b", "type": "function", "function": {"name": "write_file", "arguments": "{}"}}
    chat = [
        {"role": "user", "content": "first task"},
        {"role": "assistant", "content": "Looking.", "tool_calls": [call_a, call_b]},
        {"role": "tool", "tool_call_id": "call_a", "content": "ok"},
        {"role": "tool", "tool_call_id": "call_b", "content": "ok"},
        chat_image("one.png"), chat_image("two.png"), chat_image("three.png"),
    ]
    if status_line:
        chat.append({"role": "user", "content": "[harness] turn 2 | context 1 tokens"})
    chat.extend([{"role": "assistant", "content": "Assistant reply."},
                 {"role": "user", "content": "[harness] queued note"},
                 {"role": "user", "content": "next request"}])
    at = len(chat) - 1
    assert at == (10 if status_line else 9)
    converted = providers.chat_to_responses(chat)
    human_index = next(i for i, item in enumerate(converted)
                       if item.get("role") == "user" and "next request" in item_text(item))
    assert human_index == (12 if status_line else 11)
    cut = ui.rewind_cut_point(converted, {"items": at}, "next request", 0)
    assert cut == human_index
    kept = converted[:cut]
    assert len([item for item in kept if ui.is_view_image_item(item)]) == 3
    assert any(item.get("role") == "assistant" and "Assistant reply." in item_text(item) for item in kept)


def test_rewind_cut_point_control_and_interactive_delegate():
    target = "target message"
    items = [human("earlier"), {"role": "developer", "content": "[harness] status"}, human(target)]
    record = {"items": 1}
    expected = ui.rewind_cut_point(items, record, target, 0)
    assert expected == 1
    ctl = object.__new__(control.Controller)
    ctl.agent = SimpleNamespace(items=items)
    assert control.Controller.cut_point(ctl, record, target, 0) == expected
    assert control.Controller.cut_point(ctl, None, "absent", 0) is None
    interactive = object.__new__(ui.Interactive)
    interactive.agent = SimpleNamespace(items=items)
    assert ui.Interactive.cut_point(interactive, record, target, 0) == expected


# ---- P1: input modalities and prompt updates --------------------------------------------------------- #
def test_environment_reports_known_model_input_modalities_offline(tmp_path, isolated_home):
    session._atomic_write_json(isolated_home / "models.json", {"models": {
        "vision-extra": {"input_modalities": ["image", "text"]}}})
    env = session.environment(tmp_path, model="vision-extra")
    assert "Input modalities (model catalog, session start): text, image" in env.splitlines()
    assert "Input modalities (model catalog, session start): text, image" in session.context_block(
        tmp_path, model="vision-extra")
    assert "Input modalities (model catalog, session start): text, image" in session.environment(
        tmp_path, model="gemini-4-neon")


def test_environment_sanitizes_input_modalities(tmp_path, isolated_home):
    session._atomic_write_json(isolated_home / "models.json", {"models": {"sanitize-model": {
        "input_modalities": [" Text ", "IMAGE", "image", "Audio", "video", "x", "y", "z", "w", "v", "u",
                             "bad name", "<script>", "-leading", "a" * 33, "toolong-ok"]}}})
    line = "Input modalities (model catalog, session start): text, audio, image, toolong-ok, u, v, video, w"
    assert line in session.environment(tmp_path, model="sanitize-model").splitlines()
    for rejected in ("bad name", "<script>", "-leading", "a" * 33):
        assert rejected not in line


@pytest.mark.parametrize("modalities", [[], [" "], ["", "text"], "text", None], ids=[
    "empty", "blank", "empty-entry", "not-list", "missing"])
def test_environment_omits_modalities_for_empty_or_invalid_values(tmp_path, isolated_home, modalities):
    entry = {"input_modalities": modalities} if modalities is not None else {}
    session._atomic_write_json(isolated_home / "models.json", {"models": {"empty-modalities": entry}})
    assert "Input modalities" not in session.environment(tmp_path, model="empty-modalities")


@pytest.mark.parametrize("model", [None, "", "unknown-model-xyz"])
def test_environment_and_context_block_remain_model_optional(tmp_path, model):
    assert "Input modalities" not in session.environment(tmp_path, model=model)
    assert "Input modalities" not in session.context_block(tmp_path, model=model)
    assert "Input modalities" not in session.environment(tmp_path)


def test_cli_print_context_includes_model_modalities(tmp_path, isolated_home, monkeypatch):
    from freehand import cli
    session._atomic_write_json(isolated_home / "models.json", {"models": {
        "vision-extra": {"input_modalities": ["image", "text"]}}})
    srv = FakeResponses([[say("ok")]])
    monkeypatch.setenv(shellenv.ENV_DISABLE_TOOLS, "1")
    monkeypatch.chdir(tmp_path)
    try:
        session.save_setting("api_base", srv.url)
        session.save_setting("model", "vision-extra")
        session.save_setting("auth", "none")
        assert cli.main(["-p", "hi"]) == 0
    finally:
        srv.close()
    first = srv.requests[0]["input"][0]["content"][0]["text"]
    assert "Input modalities (model catalog, session start): text, image" in first


def test_legacy_prompt_tool_line_is_rewritten_for_view_image(tmp_path):
    h = make_session(tmp_path, "http://127.0.0.1:1")
    (h / "prompt.md").write_text("Legacy prompt.\nTool: bash.\n", encoding="utf-8")
    agent = load_runtime(h).Agent(h)
    agent.log_to_stderr = False
    agent.start()
    assert "Tools: bash, view_image." in agent.prompt and "Tool: bash." not in agent.prompt
    assert [tool["name"] for tool in agent.tools] == default_tool_names()


@pytest.mark.skipif(os.name != "nt", reason="native command shells are Windows-only")
@pytest.mark.parametrize("shell", ["powershell", "cmd"])
def test_command_shell_prompt_line_includes_view_image(tmp_path, shell):
    h = make_session(tmp_path, "http://127.0.0.1:1", command_shell=shell)
    (h / "prompt.md").write_text("Legacy prompt.\nTool: bash.\n", encoding="utf-8")
    agent = load_runtime(h).Agent(h)
    agent.log_to_stderr = False
    agent.start()
    assert f"Tools: {shell}, view_image." in agent.prompt and "Tool: bash." not in agent.prompt
    assert [tool["name"] for tool in agent.tools] == default_tool_names(shell)


def test_display_note_mentions_view_image_and_interactive_note_is_unchanged():
    assert "view_image" in session.DISPLAY_NOTE and "inspect" in session.DISPLAY_NOTE
    assert "view_image" not in session.INTERACTIVE_NOTE
    assert "Displaying images" not in session.INTERACTIVE_NOTE


# ---- MC4a: behavioral regressions across entry points and providers --------------------------------- #
@pytest.mark.parametrize(("png", "expected"), [
    pytest.param(PNG_SIG + b"\x00" * 16, [{"kb": 0}], id="damaged"),
    pytest.param(png_bytes(2, 3), [{"kb": 0, "w": 2, "h": 3}], id="valid"),
])
def test_write_file_manual_transcript_edit_keeps_image_and_viewed_journal(tmp_path, png, expected):
    """A model edit through write_file carrying an image keeps it in the next request and counts it as viewed."""
    srv = FakeResponses([[], [say("seen")]])
    try:
        h = make_session(tmp_path, srv.url, file_tools={"enabled": True})
        image = base64.b64encode(png).decode()

        def edit_transcript(body):
            path = h / "transcript.json"
            current = json.loads(path.read_text(encoding="utf-8"))
            current["items"].append({"type": "message", "role": "user", "content": [
                {"type": "input_text", "text": "[harness] view_image img.png"},
                {"type": "input_image", "image_url": "data:image/png;base64," + image}]})
            return [call("write_file", 1, description="Add the image to the transcript",
                         path=str(path), content=json.dumps(current))]

        srv.script[0] = edit_transcript
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    sent = srv.requests[1]["input"]
    assert any(part.get("type") == "input_image" and part["image_url"].endswith(image)
               for item in sent for part in image_parts(item))
    assert meta(h)["transcript_edits"] == 1 and meta(h)["status"] == "done"
    edits = [json.loads(line) for line in (h / "log" / "journal.jsonl").read_text().splitlines()
             if '"transcript_edit"' in line]
    assert [entry["viewed"] for entry in edits] == [expected]


def test_renderer_live_and_replay_show_view_image_ok_and_error(tmp_path):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "pic.png").write_bytes(png_bytes(7, 5))
    srv = FakeResponses([[call("view_image", 1, path="pic.png"), call("view_image", 2, path="missing.png")],
                         [say("done")]])
    events = []
    try:
        h = make_session(tmp_path, srv.url)
        agent = load_runtime(h).Agent(h)
        agent.log_to_stderr = False
        agent.observer = lambda kind, data: events.append((kind, data))
        assert agent.run() == 0
    finally:
        srv.close()
    starts = {data["call_id"]: data for kind, data in events
              if kind == "tool_start" and data.get("name") == "view_image"}
    ends = {data["call_id"]: data for kind, data in events
            if kind == "tool_end" and data.get("name") == "view_image"}
    assert set(starts) == set(ends) == {"call_view_image_1", "call_view_image_2"}
    for live in (True, False):
        success = io.StringIO()
        renderer = ui.Renderer(Console(file=success, force_terminal=False, width=120),
                               live=live, draw_spinner=False)
        renderer("tool_start", starts["call_view_image_1"])
        renderer("tool_end", ends["call_view_image_1"])
        text = success.getvalue()
        assert "pic.png" in text and "PNG" in text and "7x5" in text
        assert "failed" not in text.lower()

        error = io.StringIO()
        renderer = ui.Renderer(Console(file=error, force_terminal=False, width=120),
                               live=live, draw_spinner=False)
        renderer("tool_start", starts["call_view_image_2"])
        renderer("tool_end", ends["call_view_image_2"])
        text = error.getvalue()
        assert "view_image:" in text and "Dimensions" not in text
        if live:
            assert "failed" in text.lower()

    entries = [entry for entry in export.timeline(h) if entry["kind"] == "view_image"]
    assert len(entries) == 2
    success_entry = next(entry for entry in entries if entry["result"]["ok"] is True)
    error_entry = next(entry for entry in entries if entry["result"]["ok"] is False)
    assert success_entry["args"] == {"path": "pic.png"}
    assert error_entry["args"] == {"path": "missing.png"}
    for entry, ok in ((success_entry, True), (error_entry, False)):
        output = io.StringIO()
        renderer = ui.Renderer(Console(file=output, force_terminal=False, width=120),
                               live=False, draw_spinner=False)
        renderer.replay(entry)
        text = output.getvalue()
        if ok:
            assert "failed" not in text.lower() and "pic.png" in text
        else:
            assert "failed" in text.lower() and "view_image" in text


@pytest.mark.parametrize("cancelled", [False, True], ids=["completed", "stopped-third-call"])
def test_view_image_with_mid_turn_transcript_edit_keeps_results_before_image(tmp_path, cancelled):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "pic.png").write_bytes(png_bytes(7, 5))
    task_text = "Create hello.txt containing hello.\n"
    edited_items = [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": task_text}]},
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "edited context marker"}]},
    ]
    srv = FakeResponses([[], [say("done")]])
    gate = None
    try:
        h = make_session(tmp_path, srv.url, file_tools={"enabled": True}, keep_reasoning_items=False)
        srv.script[0] = [
            call("view_image", 1, path="pic.png"),
            call("write_file", 2, description="Edit the transcript", path=str(h / "transcript.json"),
                 content=json.dumps({"items": edited_items})),
        ]
        if cancelled:
            srv.script[0].append(call("write_file", 3, description="Write a note", path="note.txt", content="x"))
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.log_to_stderr = False
        if cancelled:
            gate = _SecondCallGate()
            agent.tools_gate = gate
            with ThreadPoolExecutor(max_workers=1) as pool:
                running = pool.submit(agent.run)
                assert gate.waiting.wait(10)
                agent.cancel()
                gate.set()
                with pytest.raises(mod.Cancelled):
                    running.result(timeout=20)
            resumed = mod.Agent(h)
            resumed.log_to_stderr = False
            assert resumed.run() == 0
            assert not (work / "note.txt").exists()
        else:
            assert agent.run() == 0
    finally:
        if gate is not None:
            gate.set()
        srv.close()
    sent = srv.requests[1]["input"]
    assert item_text(sent[0]) == task_text
    assert item_text(sent[1]) == "edited context marker"
    expected_calls = ["call_view_image_1", "call_write_file_2"]
    if cancelled:
        expected_calls.append("call_write_file_3")
    body = sent[2:]
    count = len(expected_calls)
    call_items = body[:count]
    output_items = body[count:2 * count]
    assert all(item.get("type") == "function_call" for item in call_items)
    assert [item["name"] for item in call_items] == [
        "view_image" if n == 1 else "write_file" for n in range(1, count + 1)]
    assert all(item.get("type") == "function_call_output" for item in output_items)
    assert [item["call_id"] for item in output_items] == expected_calls
    picture = body[2 * count]
    assert picture.get("role") == "user" and image_parts(picture)
    assert picture["content"][0]["text"] == "[harness] view_image pic.png"
    assert all(_is_note(item) for item in body[2 * count + 1:])
    saved = transcript(h)
    assert saved[:2] == edited_items
    saved_calls, saved_outputs, saved_images = _layout(providers.RESPONSES, saved)
    assert [cid for _, cid in saved_calls] == expected_calls
    assert [cid for _, cid, _ in saved_outputs] == expected_calls
    assert len(saved_images) == 1
    assert max(i for i, _, _ in saved_outputs) < saved_images[0]
    assert not [item for item in saved[saved_images[0] + 1:]
                if item.get("type") in ("function_call", "function_call_output") or image_parts(item)]
    assert not providers.Responses().open_calls(saved)
    assert meta(h)["transcript_edits"] == 1 and meta(h)["status"] == "done"


def test_view_image_then_parallel_subagent_wave_inserts_results_before_image(tmp_path, relay):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "pic.png").write_bytes(png_bytes(7, 5))
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    srv = FakeResponses([[
        call("view_image", 1, path="pic.png"),
        call("subagent", 2, description="One", prompt="first task", model="route", execution="parallel"),
        call("subagent", 3, description="Two", prompt="second task", model="route", execution="parallel"),
    ], [say("finished")]])
    try:
        h = make_session(tmp_path, srv.url, subagent=relay_config(relay.script, models, audit="off"),
                         keep_reasoning_items=False)
        agent = load_runtime(h).Agent(h)
        agent.log_to_stderr = False
        assert agent.run() == 0
    finally:
        srv.close()
    sent = srv.requests[1]["input"]
    calls_in, outputs, images = _layout(providers.RESPONSES, sent)
    expected = ["call_view_image_1", "call_subagent_2", "call_subagent_3"]
    assert [cid for _, cid in calls_in] == expected
    assert _call_names(providers.RESPONSES, sent) == ["view_image", "subagent", "subagent"]
    assert [cid for _, cid, _ in outputs] == expected
    assert len(images) == 1
    output_indices = [i for i, _, _ in outputs]
    assert _contiguous(output_indices) and max(output_indices) < images[0]
    assert all(json.loads(output)["status"] == "ok" for _, _, output in outputs[1:])
    assert sent[images[0]]["content"][0]["text"] == "[harness] view_image pic.png"


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT, providers.ANTHROPIC])
def test_file_tool_cancel_closes_third_call_before_image_for_all_providers(tmp_path, monkeypatch, provider):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "pic.png").write_bytes(png_bytes(7, 5))
    (work / "two.png").write_bytes(png_bytes(9, 4))
    turns = [
        {"calls": [("view_image", {"path": "pic.png"}),
                   ("write_file", {"description": "Note", "path": "note.txt", "content": "x"}),
                   ("view_image", {"path": "two.png"})]},
        {"text": "continued"},
    ]
    srv, url, config = _provider_setup(provider, monkeypatch, turns)
    try:
        h = make_session(tmp_path, url, file_tools={"enabled": True}, **config)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.log_to_stderr = False
        agent.start()
        gate = _BlockingGate()
        agent.tools_gate = gate
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(agent.submit, "look")
            assert gate.waiting.wait(10)
            agent.cancel()
            gate.set()
            with pytest.raises(mod.Cancelled):
                running.result(timeout=20)
        assert agent.submit("continue") == ("replied", "continued")
    finally:
        srv.close()
    sent = _wire_for(provider, srv.requests[1])
    calls_in, outputs, images = _layout(provider, sent)
    expected = [cid for _, cid in calls_in]
    assert len(expected) == 3
    assert _call_names(provider, sent) == ["view_image", "write_file", "view_image"]
    assert len(outputs) == 3 and {cid for _, cid, _ in outputs} == set(expected)
    assert len(images) == 1
    output_indices = [i for i, _, _ in outputs]
    assert _contiguous(output_indices) and max(output_indices) < images[0]
    by_id = {cid: output for _, cid, output in outputs}
    assert INCLUDED in by_id[expected[0]]
    assert "write_file: interrupted" in by_id[expected[1]]
    assert "[interrupted by the user before this finished]" in by_id[expected[2]]
    saved = transcript(h)
    assert not providers.get(provider).open_calls(saved)
    assert not providers.get(provider).open_calls(sent)
    assert not (work / "note.txt").exists()


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT, providers.ANTHROPIC])
def test_crash_after_view_image_repairs_missing_result_before_image(tmp_path, monkeypatch, provider):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    for name in ("pic.png", "two.png", "three.png"):
        (work / name).write_bytes(png_bytes(7, 5))
    if provider == providers.CHAT:
        first_call = ("view_image", {"path": "pic.png"}, "call_0")
        next_calls = [("view_image", {"path": "two.png"}, "call_x"),
                      ("view_image", {"path": "three.png"}, "call_0")]
    else:
        first_call = ("view_image", {"path": "pic.png"})
        next_calls = [("view_image", {"path": "two.png"}), ("view_image", {"path": "three.png"})]
    turns = [{"calls": [first_call]}, {"calls": next_calls}, {"text": "recovered"}]
    srv, url, config = _provider_setup(provider, monkeypatch, turns)
    try:
        h = make_session(tmp_path, url, **config)
        mod = load_runtime(h)
        original_read = mod._imagetool.read

        def crashing_read(path, limit):
            if Path(path).name == "three.png":
                raise RuntimeError("fixture image read crash")
            return original_read(path, limit)

        monkeypatch.setattr(mod._imagetool, "read", crashing_read)
        agent = mod.Agent(h)
        agent.log_to_stderr = False
        with pytest.raises(RuntimeError, match="fixture image read crash"):
            agent.run()
        saved = transcript(h)
        saved_calls, _, saved_images = _layout(provider, saved)
        expected_open = ["call_0"] if provider == providers.CHAT else [saved_calls[-1][1]]
        assert providers.get(provider).open_calls(saved) == expected_open
        assert len(saved_images) == 2
        last_good = json.loads((h / ".state" / "transcript.last_good.json").read_text())["items"]
        assert not providers.get(provider).open_calls(last_good)
        resumed = mod.Agent(h)
        resumed.log_to_stderr = False
        assert resumed.run() == 0
    finally:
        srv.close()
    sent = _wire_for(provider, srv.requests[2])
    calls_in, outputs, images = _layout(provider, sent)
    assert not providers.get(provider).open_calls(sent)
    last_group_ids = [cid for _, cid in calls_in[-2:]]
    last_call_indices = [i for i, _ in calls_in[-2:]]
    group_outputs = [(i, cid, output) for i, cid, output in outputs if i > min(last_call_indices)]
    assert len(group_outputs) == 2
    assert {cid for _, cid, _ in group_outputs} == set(last_group_ids)
    assert _contiguous([i for i, _, _ in group_outputs])
    assert max(i for i, _, _ in group_outputs) < images[-1]
    assert any(output.startswith("[harness] this tool call has no result")
               for _, _, output in group_outputs)
    final_items = transcript(h)
    assert not providers.get(provider).open_calls(final_items)


def test_chat_cancel_after_view_image_closes_repeated_open_call_before_image(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "pic.png").write_bytes(png_bytes(7, 5))
    (work / "two.png").write_bytes(png_bytes(9, 4))
    turns = [
        {"calls": [("view_image", {"path": "pic.png"}, "call_0")]},
        {"calls": [("view_image", {"path": "two.png"}, "call_x"),
                   ("bash", {"command": "true"}, "call_0")]},
        {"text": "continued"},
    ]
    srv, url, config = _provider_setup(providers.CHAT, monkeypatch, turns)
    try:
        h = make_session(tmp_path, url, **config)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.log_to_stderr = False
        agent.start()

        def cancel_bash(args, number):
            raise mod.Cancelled()

        agent.tool_bash = cancel_bash
        with pytest.raises(mod.Cancelled):
            agent.submit("look")
        assert agent.submit("continue") == ("replied", "continued")
    finally:
        srv.close()
    wire = srv.requests[2]["messages"]
    _, outputs, images = _layout(providers.CHAT, wire)
    assert len(images) == 2
    last_assistant = max(i for i, m in enumerate(wire)
                         if m.get("role") == "assistant" and m.get("tool_calls"))
    later = [(i, cid, output) for i, cid, output in outputs if i > last_assistant]
    assert len(later) == 2 and {cid for _, cid, _ in later} == {"call_x", "call_0"}
    assert _contiguous([i for i, _, _ in later]) and max(i for i, _, _ in later) < images[-1]
    by_id = {cid: output for _, cid, output in later}
    assert "[interrupted by the user before this finished]" in by_id["call_0"]
    assert INCLUDED in by_id["call_x"]
    assert not providers.Chat().open_calls(transcript(h))
    assert not providers.Chat().open_calls(wire)


def test_anthropic_cancel_after_view_image_joins_results_before_image(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "pic.png").write_bytes(png_bytes(7, 5))
    turns = [
        {"calls": [("view_image", {"path": "pic.png"}), ("bash", {"command": "true"})]},
        {"text": "continued"},
    ]
    srv, url, config = _provider_setup(providers.ANTHROPIC, monkeypatch, turns)
    try:
        h = make_session(tmp_path, url, **config)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.log_to_stderr = False
        agent.start()

        def cancel_bash(args, number):
            raise mod.Cancelled()

        agent.tool_bash = cancel_bash
        with pytest.raises(mod.Cancelled):
            agent.submit("look")
        assert agent.submit("continue") == ("replied", "continued")
    finally:
        srv.close()
    wire = srv.requests[1]["messages"]
    calls_in, outputs, images = _layout(providers.ANTHROPIC, wire)
    assert _call_names(providers.ANTHROPIC, wire) == ["view_image", "bash"]
    assert len(images) == 1 and len(outputs) == 2 and len(calls_in) == 2
    assert {cid for _, cid, _ in outputs} == {cid for _, cid in calls_in}
    result_indices = {i for i, _, _ in outputs}
    assert len(result_indices) == 1
    joined = result_indices.pop()
    assert joined == images[0] - 1
    assert [block.get("type") for block in wire[joined]["content"]] == ["tool_result", "tool_result"]
    by_id = {cid: output for _, cid, output in outputs}
    first_id, second_id = [cid for _, cid in calls_in]
    assert INCLUDED in by_id[first_id]
    assert "[interrupted by the user before this finished]" in by_id[second_id]
    assert not providers.Anthropic().open_calls(transcript(h))
    assert not providers.Anthropic().open_calls(wire)


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT, providers.ANTHROPIC])
def test_api_image_rejection_strips_image_and_rewind_skips_view_image_caption(tmp_path, monkeypatch, provider):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "pic.png").write_bytes(png_bytes(7, 5))
    turns = [
        {"calls": [("view_image", {"path": "pic.png"})]},
        {"error": (400, {"error": {"message": "This model does not support image input"}})},
        {"text": "recovered"},
        {"text": "second"},
    ]
    srv, url, config = _provider_setup(provider, monkeypatch, turns)
    try:
        h = make_session(tmp_path, url, **config)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.log_to_stderr = False
        agent.start()
        assert agent.submit("first task") == ("replied", "recovered")
        assert agent.submit("next request") == ("replied", "second")
    finally:
        srv.close()
    items = transcript(h)
    removed = [item for item in items if ui.is_view_image_item(item)]
    assert len(removed) == 1
    assert providers.IMAGE_REMOVED in item_text(removed[0])
    assert not [part for item in items for part in image_parts(item)]
    retry_wire = _wire_for(provider, srv.requests[2])
    assert not [part for item in retry_wire for part in image_parts(item)]
    assert any(providers.IMAGE_REMOVED in item_text(item) for item in retry_wire)
    journal = [json.loads(line) for line in (h / "log" / "journal.jsonl").read_text().splitlines()]
    assert any(entry.get("kind") == "image_strip" for entry in journal)
    next_index = next(i for i, item in enumerate(items)
                      if item.get("role") == "user" and item_text(item).strip() == "next request"
                      and not ui.is_view_image_item(item))
    assert ui.rewind_cut_point(items, None, "next request", 0) == next_index
    assert ui.rewind_cut_point(items, {"items": next_index}, "next request", 0) == next_index
    assert ui.rewind_cut_point(items, None, "[harness] view_image pic.png", 0) is None
    removed_index = items.index(removed[0])
    assert ui.rewind_cut_point(items, {"items": removed_index},
                               "[harness] view_image pic.png", 0) is None
    assert meta(h)["status"] == "idle"


@pytest.mark.parametrize("args", [
    {"path": "pic.png", "max_width": 100}, {},
], ids=["extra-field", "missing-path"])
def test_invalid_view_image_arguments_render_without_crash_or_marker(tmp_path, args):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "pic.png").write_bytes(png_bytes(7, 5))
    srv = FakeResponses([[call("view_image", 1, **args)], [say("done")]])
    events = []
    try:
        h = make_session(tmp_path, srv.url)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.log_to_stderr = False
        agent.observer = lambda kind, data: events.append((kind, data))
        assert agent.run() == 0
    finally:
        srv.close()
    entries = [entry for entry in control.history(h)
               if entry.get("type") == "tool" and entry.get("name") == "view_image"]
    assert len(entries) == 1
    entry = entries[0]
    assert entry["args"] == {} and entry["ok"] is False and entry["status"] == "failed"
    assert entry["done"] is True and entry["output"].startswith("view_image:")
    assert INCLUDED not in entry["output"]
    document = export.export_html(h)
    assert "<img" not in document and "None" not in document
    assert "view_image:" in document and INCLUDED not in document
    starts = [data for kind, data in events if kind == "tool_start" and data.get("name") == "view_image"]
    ends = [data for kind, data in events if kind == "tool_end" and data.get("name") == "view_image"]
    assert len(starts) == 1 and len(ends) == 1
    assert starts[0]["args"] == {} and ends[0]["ok"] is False
    for live in (True, False):
        output = io.StringIO()
        renderer = ui.Renderer(Console(file=output, force_terminal=False, width=120),
                               live=live, draw_spinner=False)
        renderer("tool_start", starts[0])
        renderer("tool_end", ends[0])
        text = output.getvalue()
        assert "view_image:" in text and "<img" not in text and "None" not in text
        if live:
            assert "failed" in text.lower()
    timeline_entries = [entry for entry in export.timeline(h) if entry["kind"] == "view_image"]
    assert len(timeline_entries) == 1 and timeline_entries[0]["args"] == {}
    output = io.StringIO()
    renderer = ui.Renderer(Console(file=output, force_terminal=False, width=120),
                           live=False, draw_spinner=False)
    renderer.replay(timeline_entries[0])
    text = output.getvalue()
    assert "failed" in text.lower() and "<img" not in text and "None" not in text
