"""Missing-Pillow behavior for view_image tool calls and stored-image refit at the route boundary."""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

import pytest

from edit_helpers import image_for, journal_records, make_png, read_transcript
from fake_providers import FakeChat
from fakes import FakeResponses, call, make_session, meta, say
from freehand.runtime import checkpointtool, imagetool, providers
from freehand.runtime.agent import Agent

RESPONSES, CHAT = providers.RESPONSES, providers.CHAT


def _reply(provider: str, text: str):
    return [say(text)] if provider == RESPONSES else {"content": text}


def _view(provider: str, number: int):
    if provider == RESPONSES:
        return [call("view_image", number, path="pic.png")]
    return {"tool_calls": [("view_image", {"path": "pic.png"})]}


def _start(root, srv, provider: str, **extra) -> Agent:
    options = {"provider": provider, "model": "fake-codec", "auth": "none", "status_line": False}
    options.update(extra)
    h = make_session(root, srv.url, **options)
    agent = Agent(h)
    agent.log_to_stderr = False
    agent.start()
    return agent


def _tool_texts(provider: str, request: dict) -> list[str]:
    if provider == RESPONSES:
        return [item["output"] for item in request["input"]
                if item.get("type") == "function_call_output" and isinstance(item.get("output"), str)]
    return [item["content"] for item in request["messages"]
            if item.get("role") == "tool" and isinstance(item.get("content"), str)]


def _image_urls(items: list[dict]) -> list[str]:
    urls = []
    for item in items:
        content = item.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                continue
            raw = part.get("image_url")
            url = raw if isinstance(raw, str) else raw.get("url") if isinstance(raw, dict) else None
            if isinstance(url, str) and url.startswith("data:image/webp;base64,"):
                urls.append(url)
    return urls


def _assert_valid_pairs(items: list[dict], provider: str) -> None:
    checkpointtool.validate_pairs(items)
    assert providers.get(provider).open_calls(items) == []


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_view_image_missing_pillow_pairs_diagnostic_error_and_recovers(tmp_path, monkeypatch, provider):
    """view_image with unavailable PIL returns a paired tool error without raw fallback or process crash."""
    png = make_png(16, 12, b"missing-pillow")
    png_b64 = base64.b64encode(png).decode("ascii")
    script = [_view(provider, 1), _reply(provider, "survived missing pillow"),
              _view(provider, 2), _reply(provider, "seen with pillow")]
    srv = (FakeResponses if provider == RESPONSES else FakeChat)(script)
    try:
        agent = _start(tmp_path, srv, provider)
        pic = Path(agent.cfg["workdir"]) / "pic.png"
        pic.write_bytes(png)

        with monkeypatch.context() as mp:
            mp.setitem(sys.modules, "PIL", None)
            mp.delitem(sys.modules, "freehand.images", raising=False)
            assert agent.submit("view without pillow") == ("replied", "survived missing pillow")
            second_request = srv.requests[1]
            assert png_b64 not in json.dumps(second_request)
            tool_texts = _tool_texts(provider, second_request)
            assert any("pillow" in text.lower() for text in tool_texts)
            _assert_valid_pairs(agent.items, provider)

        # * Restoring Pillow on the same live agent restores the normal encoded attachment path.
        assert agent.submit("view again with pillow") == ("replied", "seen with pillow")
        transcript = read_transcript(agent.h)
        _assert_valid_pairs(transcript, provider)
        assert [e["text"] for e in journal_records(agent.h, "assistant")[-2:]] == [
            "survived missing pillow", "seen with pillow",
        ]
        assert meta(agent.h)["model_calls"] == 4
    finally:
        srv.close()

    ok_views = [row for row in journal_records(agent.h, "tool_result")
                if row.get("tool") == "view_image" and row.get("ok") is True]
    errors = [row for row in journal_records(agent.h, "tool_error") if row.get("tool") == "view_image"]
    assert len(ok_views) == 1 and ok_views[0].get("attachments")
    assert len(errors) == 1 and "pillow" in errors[0]["error"].lower()
    stored = list((agent.h / "images").glob("*.webp"))
    assert len(stored) == 1 and stored[0].name == "0001.webp"
    assert len(srv.requests) == 4


@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_stored_image_refit_codec_failure_is_controlled_and_retryable(tmp_path, monkeypatch, provider):
    """fit_request on an oversized stored WebP with broken codec returns a controlled turn error, not a crash."""
    png = make_png(300, 200, b"refit-codec")
    script = [_reply(provider, "stored"), _reply(provider, "fitted ok")]
    srv = (FakeResponses if provider == RESPONSES else FakeChat)(script)
    try:
        agent = _start(tmp_path, srv, provider)
        assert agent.submit("attach", [image_for(provider, png)]) == ("replied", "stored")
        stored_urls = _image_urls(read_transcript(agent.h))
        assert len(stored_urls) == 1
        origins = meta(agent.h)["user_origins"]["digests"]
        agent.cfg["image_limits"] = {"max_side": 40}

        with monkeypatch.context() as mp:
            mp.setitem(sys.modules, "PIL", None)
            mp.delitem(sys.modules, "freehand.images", raising=False)
            status, summary = agent.submit("refit while codec missing")
            assert status == "error" and summary
            # * Request construction failed before any HTTP call or raw-byte fallback reached the provider.
            assert len(srv.requests) == 1
            assert stored_urls[0] in json.dumps(read_transcript(agent.h))
            _assert_valid_pairs(agent.items, provider)

        # * With the codec available again the next turn refits only the outgoing copy and succeeds.
        assert agent.submit("retry refit") == ("replied", "fitted ok")
    finally:
        srv.close()

    sent_urls = _image_urls(srv.requests[1]["input"] if provider == RESPONSES else srv.requests[1]["messages"])
    assert len(sent_urls) == 1
    raw = base64.b64decode(sent_urls[0].split(",", 1)[1])
    size = imagetool.dimensions(raw)
    assert size and max(size.values()) <= 40
    assert stored_urls[0] in json.dumps(read_transcript(agent.h))
    assert origins[0] in meta(agent.h)["user_origins"]["digests"]
