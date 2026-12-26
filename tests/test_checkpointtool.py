"""Behavioral and regression tests for the model-requested checkpoint tool (MC2 3.11)."""
from __future__ import annotations

import ast
import copy
import html
import json
import sys
from pathlib import Path

import pytest

from edit_helpers import (decoded_image_bytes, edit_transcript, expected_webp, image_data_url, journal_records,
                          make_png, read_transcript, request_notes, user_item)
from fake_providers import FakeChat
from fakes import FakeResponses, call, make_session, meta, say, send_json, send_sse
from freehand import control, export, session
from freehand.runtime import agent as agent_module
from freehand.runtime import atomicfile, checkpointtool, compaction, providers, shellenv
from freehand.runtime.agent import Agent
from test_providers import cutoff_server

RESPONSES, CHAT = providers.RESPONSES, providers.CHAT
PROVIDER_LIST = (RESPONSES, CHAT)
PREFIX = "[harness] checkpoint "
SERVERS = {RESPONSES: FakeResponses, CHAT: FakeChat}


# ---- shared helpers ------------------------------------------------------------------------------------------------ #
def reply(provider: str, text: str):
    if provider == RESPONSES:
        return [say(text)]
    return {"content": text}


def tool_call(provider: str, name: str, number: int = 1, **args):
    if provider == RESPONSES:
        return [call(name, number, **args)]
    return {"tool_calls": [(name, args)]}


def multi_call(provider: str, *calls):
    pairs = [(name, args) for name, args in calls]
    if provider == RESPONSES:
        return [call(name, index + 1, **args) for index, (name, args) in enumerate(pairs)]
    return {"tool_calls": pairs}


def session_for(root: Path, provider: str, srv, monkeypatch, **config):
    opts = {"auth": "none", "status_line": False, "model": "deepseek-v4-pro" if provider == CHAT else "fake"}
    opts.update(config)
    if "checkpoint_tool" not in opts:
        opts["checkpoint_tool"] = {"enabled": True}
    return make_session(root, srv.url, provider=provider, **opts)


def start_session(root: Path, provider: str, srv, monkeypatch, **config):
    h = session_for(root, provider, srv, monkeypatch, **config)
    agent = Agent(h)
    agent.log_to_stderr = False
    agent.start()
    return h, agent


def seeded_session(root: Path, provider: str, srv, monkeypatch, items, *, complete: bool = True,
                   digests=(), bare: bool = False, extra_meta=None, **config):
    h = session_for(root, provider, srv, monkeypatch, **config)
    payload = items if bare else {"items": items}
    (h / "transcript.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    state = h / ".state"
    state.mkdir(parents=True, exist_ok=True)
    meta_data = {"user_origins": {"version": 1, "complete": complete, "digests": list(digests)}}
    if extra_meta:
        meta_data.update(extra_meta)
    (state / "meta.json").write_text(json.dumps(meta_data), encoding="utf-8")
    agent = Agent(h)
    agent.log_to_stderr = False
    agent.start()
    return h, agent


def item_text(item) -> str:
    if not isinstance(item, dict):
        return ""
    content = item.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(block.get("text", "")) for block in content
                       if isinstance(block, dict)
                       and block.get("type") in ("text", "input_text", "output_text"))
    return ""


def request_items(provider: str, request: dict) -> list[dict]:
    if provider == RESPONSES:
        return request.get("input", [])
    messages = request.get("messages", [])
    return messages[1:] if messages and messages[0].get("role") == "system" else messages


def wire_prompt(provider: str, request: dict) -> str:
    if provider == RESPONSES:
        return request.get("instructions", "")
    return request["messages"][0]["content"]


def parse_call_args(raw) -> dict:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {"_invalid_json": str(raw)[:200]}
    return value if isinstance(value, dict) else {"_non_object": value}


def checkpoint_calls_in_items(provider: str, items: list[dict]) -> list[tuple]:
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if provider == RESPONSES:
            if item.get("type") == "function_call" and item.get("name") == "checkpoint":
                out.append((item.get("call_id"), parse_call_args(item.get("arguments"))))
        elif provider == CHAT:
            if item.get("role") == "assistant":
                for tool in item.get("tool_calls") or []:
                    function = tool.get("function") or {}
                    if function.get("name") == "checkpoint":
                        out.append((tool.get("id"), parse_call_args(function.get("arguments"))))
    return out


def tool_result_map(provider: str, items: list[dict]) -> dict:
    results = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        if provider == RESPONSES:
            if item.get("type") == "function_call_output":
                results[item.get("call_id")] = item.get("output")
        elif provider == CHAT:
            if item.get("role") == "tool":
                results[item.get("tool_call_id")] = item.get("content")
    return results


def parse_receipt(text) -> dict:
    assert isinstance(text, str) and text.startswith(PREFIX)
    payload = json.loads(text[len(PREFIX):])
    assert isinstance(payload, dict)
    assert set(payload) >= {"status", "compacted_items"}
    assert payload["status"] in ("ok", "noop", "error")
    return payload


def checkpoint_receipts(provider: str, items: list[dict]) -> list[tuple]:
    results = tool_result_map(provider, items)
    found = []
    for call_id, args in checkpoint_calls_in_items(provider, items):
        assert call_id in results, f"checkpoint call {call_id} has no paired result"
        found.append((args, parse_receipt(results[call_id])))
    return found


def assert_paired(provider: str, items: list[dict]) -> None:
    checkpointtool.validate_pairs(items)
    adapter = providers.get(provider)
    assert adapter.open_calls(items) == []
    assert adapter.pair_calls(copy.deepcopy(items), "repair") == 0


def assert_prompt_advertised(provider: str, request: dict, agent: Agent) -> None:
    assert checkpointtool.PROMPT_NOTE in agent.prompt
    assert checkpointtool.PROMPT_NOTE in wire_prompt(provider, request)


def human_indices(items: list[dict], texts: tuple[str, ...]) -> list[int]:
    return [index for index, item in enumerate(items)
            if isinstance(item, dict) and item.get("role") == "user" and item_text(item) in texts]


def all_item_texts(items: list[dict]) -> list[str]:
    return [item_text(item) for item in items if isinstance(item, dict)]


def responses_checkpoint_call(summary: str, keep: int = 0, number: int = 1):
    return call("checkpoint", number, summary=summary, keep_recent_turns=keep)


# ---- T01: end-to-end checkpoint across providers ------------------------------------------------------------------- #
@pytest.mark.parametrize("provider", PROVIDER_LIST)
def test_t01_checkpoint_end_to_end_across_providers(tmp_path, monkeypatch, provider):
    summary = "Decisions: keep alpha=1. Next: verify beta."
    root = tmp_path / "s"
    holder, pre, marks = {}, {}, []
    png = make_png(2, 3, b"t01")

    def capture_checkpoint_request(body):
        h = holder["h"]
        pre["items"] = read_transcript(h)
        pre["origins"] = meta(h)["user_origins"]["digests"]
        pre["first_user"] = session.first_user_text(h)
        good = json.loads((h / ".state" / "transcript.last_good.json").read_text(encoding="utf-8"))["items"]
        assert good == pre["items"]
        return tool_call(provider, "checkpoint", summary=summary, keep_recent_turns=0)

    def send_time_and_reply(body):
        h = holder["h"]
        saved_meta = meta(h)
        assert saved_meta["transcript_edit_pending"] is True
        assert "rollback_user_origins" in saved_meta
        assert saved_meta["rollback_user_origins"]["digests"] == pre["origins"]
        good = json.loads((h / ".state" / "transcript.last_good.json").read_text(encoding="utf-8"))["items"]
        assert good == pre["items"]
        saved = json.loads((h / "transcript.json").read_text(encoding="utf-8"))
        assert isinstance(saved, dict) and set(saved) == {"items"}
        marks.append("send-time")
        return reply(provider, "after checkpoint")

    script = [reply(provider, "first reply"),
              tool_call(provider, "view_image", 2, path="pic.png"),
              capture_checkpoint_request, send_time_and_reply]
    srv = SERVERS[provider](script)
    try:
        h, agent = start_session(root, provider, srv, monkeypatch)
        holder["h"] = h
        (root / "work" / "pic.png").write_bytes(png)
        assert agent.cfg["checkpoint_tool"] == {"enabled": True}
        assert "checkpoint" in [tool["name"] for tool in agent.tools]
        assert agent.submit("first human message") == ("replied", "first reply")
        assert agent.submit("second human message") == ("replied", "after checkpoint")
        assert marks == ["send-time"]
    finally:
        srv.close()

    assert agent.edited_pending is False
    assert meta(h)["transcript_edit_pending"] is False
    assert "rollback_user_origins" not in meta(h)
    assert meta(h)["user_origins"]["digests"] == pre["origins"]
    assert meta(h)["user_origins"]["complete"] is True
    final_items = read_transcript(h)
    assert_paired(provider, final_items)
    expected_humans = [item for item in pre["items"]
                       if item.get("role") == "user"
                       and item_text(item) in ("first human message", "second human message")]
    assert [item_text(item) for item in expected_humans] == ["first human message", "second human message"]
    assert final_items[:2] == expected_humans
    last_good = json.loads((h / ".state" / "transcript.last_good.json").read_text(encoding="utf-8"))["items"]
    assert last_good == final_items and last_good != pre["items"]

    first_request, after_request = srv.requests[0], srv.requests[3]
    assert_prompt_advertised(provider, first_request, agent)
    after_items = request_items(provider, after_request)
    assert_paired(provider, after_items)
    after_json = json.dumps(after_items, ensure_ascii=False)
    assert "first human message" in after_json and "second human message" in after_json
    assert "first reply" not in after_json and "pic.png" not in after_json and "view_image" not in after_json
    calls = checkpoint_calls_in_items(provider, after_items)
    assert len(calls) == 1
    call_id, args = calls[0]
    assert args["summary"] == summary and args["keep_recent_turns"] == 0
    receipt = parse_receipt(tool_result_map(provider, after_items)[call_id])
    assert receipt["status"] == "ok"
    view = next(e for e in journal_records(h, "tool_result") if e.get("tool") == "view_image")
    assert view["msg_id"] in item_text(after_items[2]) and "images/0001.webp" in item_text(after_items[2])
    assert receipt["compacted_items"] == len(pre["items"]) - 3
    native_calls = checkpoint_calls_in_items(provider, final_items)
    assert any(native_args["summary"] == summary for _, native_args in native_calls)

    entries = list(export.timeline(h))
    checkpoints = [entry for entry in entries if entry["kind"] == "checkpoint"]
    assert len(checkpoints) == 1
    assert checkpoints[0]["result"] is not None
    assert checkpoints[0]["result"]["status"] == "ok" and checkpoints[0]["result"]["ok"] is True
    assert checkpoints[0]["args"] == {"keep_recent_turns": 0}
    assert summary not in json.dumps(checkpoints[0]["args"], ensure_ascii=False)
    user_entries = [entry for entry in entries if entry["kind"] == "user"]
    assert [entry["text"] for entry in user_entries] == ["first human message", "second human message"]
    assert session.first_user_text(h) == pre["first_user"] == "first human message"


# ---- T02: keep_recent_turns retention and reasoning groups --------------------------------------------------------- #
@pytest.mark.parametrize("keep", [0, 1, 2, 99])
@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_t02_keep_recent_turns_retains_exact_model_groups(tmp_path, monkeypatch, provider, keep):
    root = tmp_path / "s"
    holder, pre = {}, {}
    summary = f"keep {keep} summary"
    png = make_png(2, 3, b"t02")

    def respond_checkpoint(body):
        h = holder["h"]
        pre["items"] = read_transcript(h)
        pre["origins"] = meta(h)["user_origins"]["digests"]
        return tool_call(provider, "checkpoint", summary=summary, keep_recent_turns=keep)

    def respond_done(body):
        marks.append(True)
        return reply(provider, "done")

    marks = []
    script = [reply(provider, "a1"),
              tool_call(provider, "view_image", 2, path="pic.png"),
              reply(provider, "a2"),
              tool_call(provider, "view_image", 3, path="pic.png"),
              respond_checkpoint, respond_done]
    srv = SERVERS[provider](script)
    try:
        h, agent = start_session(root, provider, srv, monkeypatch)
        holder["h"] = h
        (root / "work" / "pic.png").write_bytes(png)
        assert agent.submit("human one")[0] == "replied"
        assert agent.submit("human two")[0] == "replied"
        assert agent.submit("human three")[0] == "replied"
        assert marks == [True]
    finally:
        srv.close()

    pre_items = pre["items"]
    human_texts = ("human one", "human two", "human three")
    starts = human_indices(pre_items, human_texts)
    assert [item_text(pre_items[index]) for index in starts] == list(human_texts)
    protected = set(starts)
    # * In a1, view_image 2, a2, view_image 3, the first image immediately precedes a2 (including its reasoning).
    first_image = next(i for i, item in enumerate(pre_items) if item_text(item).startswith("[harness] view_image "))
    cut = {0: len(pre_items), 1: starts[-1] + 1, 2: first_image + 1, 99: 0}[keep]
    # * Processed views keep their anchor, with bytes only in the retained turns. The last view is pending.
    views = iter(e for e in journal_records(h, "tool_result") if e.get("tool") == "view_image")
    expected_kept = []
    final_items = read_transcript(h)
    for index, item in enumerate(pre_items):
        # * Arrival notices expire at compaction even inside the retained reply window.
        if index - 1 in protected and item_text(item).startswith("[harness]"):
            continue
        if item_text(item).startswith("[harness] view_image "):
            event = next(views)
            if index < cut or index < starts[-1]:
                anchor = final_items[len(expected_kept)]
                assert anchor["role"] == "user" and event["msg_id"] in item_text(anchor)
                assert event["attachments"][0]["path"] in item_text(anchor)
                assert "[harness]" not in item_text(anchor)
                if index < cut:
                    assert "data:image" not in json.dumps(anchor)
                else:
                    assert anchor["content"][1:] == item["content"][1:]
                expected_kept.append(anchor)
                continue
        if index in protected or index >= cut:
            expected_kept.append(item)
    assert final_items[:len(expected_kept)] == expected_kept
    assert_paired(provider, expected_kept)
    assert_paired(provider, final_items)
    receipts = checkpoint_receipts(provider, request_items(provider, srv.requests[5]))
    args, receipt = receipts[0]
    assert args["keep_recent_turns"] == keep
    expected_removed = len(pre_items) - len(expected_kept)
    assert receipt["compacted_items"] == expected_removed
    assert receipt["status"] == "ok"
    assert meta(h)["user_origins"]["digests"] == pre["origins"]
    if provider == RESPONSES:
        kept_reasoning = {item.get("encrypted_content") for item in expected_kept
                          if isinstance(item, dict) and item.get("type") == "reasoning"}
        final_reasoning = {item.get("encrypted_content") for item in final_items[:len(expected_kept)]
                           if isinstance(item, dict) and item.get("type") == "reasoning"}
        assert final_reasoning == kept_reasoning
        if keep == 0:
            assert kept_reasoning == set()
        else:
            assert "enc3" in kept_reasoning
    if keep == 0:
        assert "view_image" not in json.dumps(expected_kept, ensure_ascii=False)
    if keep == 1:
        kept_json = json.dumps(expected_kept, ensure_ascii=False)
        assert "[harness] view_image" in kept_json or provider == CHAT
    if keep == 99:
        assert "view_image" in json.dumps(final_items[:len(pre_items)], ensure_ascii=False)


# ---- T03: duplicate, image, harness-like humans and harness notes -------------------------------------------------- #
@pytest.mark.parametrize("provider", PROVIDER_LIST)
def test_t03_special_human_messages_and_multiplicity_survive(tmp_path, monkeypatch, provider):
    root = tmp_path / "s"
    holder, pre = {}, {}
    png = make_png(2, 3, b"t03")
    image_part = {"type": "input_image", "image_url": image_data_url(png)}
    human_texts = ("same message", "same message", "look", "[harness] human text",
                   compaction.PREFIX + "human summary text" + compaction.SUFFIX, "trigger checkpoint")

    def respond_checkpoint(body):
        h = holder["h"]
        pre["items"] = read_transcript(h)
        pre["origins"] = meta(h)["user_origins"]["digests"]
        return tool_call(provider, "checkpoint", summary="dedupe", keep_recent_turns=0)

    script = [reply(provider, "a1"), reply(provider, "a2"), reply(provider, "a3"),
              reply(provider, "a4"), reply(provider, "a5"), respond_checkpoint, reply(provider, "after")]
    srv = SERVERS[provider](script)
    try:
        h, agent = start_session(root, provider, srv, monkeypatch)
        holder["h"] = h
        assert agent.submit("same message")[0] == "replied"
        agent.append_note("[harness] harness note marker")
        agent.save_transcript()
        agent.save_meta()
        assert agent.submit("same message")[0] == "replied"
        assert agent.submit("look", images=[image_part])[0] == "replied"
        assert agent.submit("[harness] human text")[0] == "replied"
        assert agent.submit(compaction.PREFIX + "human summary text" + compaction.SUFFIX)[0] == "replied"
        agent.append_note("[harness] second harness note")
        agent.save_transcript()
        agent.save_meta()
        assert agent.submit("trigger checkpoint")[0] == "replied"
    finally:
        srv.close()

    pre_items = pre["items"]
    assert len(pre["origins"]) == len(human_texts) == 6
    expected_kept = [item for item in pre_items
                     if item.get("role") == "user" and item_text(item) in human_texts]
    assert [item_text(item) for item in expected_kept] == list(human_texts)
    final_items = read_transcript(h)
    assert final_items[:2] == expected_kept[:2] and final_items[3:len(expected_kept)] == expected_kept[3:]
    anchor = final_items[2]
    assert item_text(anchor).startswith("look") and "data:image" not in json.dumps(anchor)
    assert_paired(provider, final_items)
    entries = meta(h)["user_origins"]["entries"]
    assert [e["original_digest"] for e in entries] == pre["origins"]
    assert entries[2]["msg_id"] in item_text(anchor) and "images/0001.webp" in item_text(anchor)
    assert meta(h)["user_origins"]["complete"] is True
    receipts = checkpoint_receipts(provider, request_items(provider, srv.requests[6]))
    _, receipt = receipts[0]
    assert receipt["status"] == "ok"
    assert receipt["compacted_items"] == len(pre_items) - len(expected_kept)
    kept_json = json.dumps(expected_kept, ensure_ascii=False)
    assert "harness note marker" not in kept_json and "second harness note" not in kept_json
    assert kept_json.count("same message") == 2
    decoded = []
    for item in expected_kept:
        if isinstance(item.get("content"), list):
            decoded.extend(decoded_image_bytes(item["content"]))
    assert expected_webp(png) in decoded


# ---- T04: complete flag and summary heuristics --------------------------------------------------------------------- #
@pytest.mark.parametrize("kind", ["clean", "attachment", "truncated"])
def test_t04_complete_history_drops_or_preserves_leading_summary(tmp_path, monkeypatch, kind):
    png = make_png(2, 3, b"t04")
    summary_text = compaction.PREFIX + "previous summary" + compaction.SUFFIX
    if kind == "clean":
        summary_item = user_item(RESPONSES, summary_text)
        expected_kept_count, removed = 1, 2
    elif kind == "attachment":
        summary_item = user_item(RESPONSES, summary_text, [png])
        expected_kept_count, removed = 2, 1
    else:
        summary_item = user_item(RESPONSES, compaction.PREFIX + "truncated summary")
        expected_kept_count, removed = 2, 1
    human = user_item(RESPONSES, "keep me")
    assistant = say("old answer")
    pre = [copy.deepcopy(summary_item), copy.deepcopy(human), assistant]
    srv = FakeResponses([[responses_checkpoint_call("compress")], [say("after")]])
    try:
        h, agent = seeded_session(tmp_path / "s", RESPONSES, srv, monkeypatch, pre, complete=True)
        status, text = agent.run_turn(interactive=True)
        assert (status, text) == ("replied", "after")
    finally:
        srv.close()

    final_items = read_transcript(h)
    assert_paired(RESPONSES, final_items)
    if kind == "clean":
        assert final_items[0] == human
        assert summary_text not in json.dumps(final_items, ensure_ascii=False)
    else:
        assert final_items[0] == summary_item
        assert final_items[1] == human
    _, receipt = checkpoint_receipts(RESPONSES, request_items(RESPONSES, srv.requests[1]))[0]
    assert receipt["status"] == "ok" and receipt["compacted_items"] == removed
    assert len(final_items) > expected_kept_count


def test_t04_incomplete_history_preserves_every_user_boundary(tmp_path, monkeypatch):
    png = make_png(3, 4, b"t04b")
    summary_item = user_item(RESPONSES, compaction.PREFIX + "legacy summary" + compaction.SUFFIX)
    image_only = {"type": "message", "role": "user",
                  "content": [{"type": "input_image", "image_url": image_data_url(png)}]}
    human = user_item(RESPONSES, "keep me")
    pre = [copy.deepcopy(summary_item), copy.deepcopy(image_only), copy.deepcopy(human), say("old answer")]
    srv = FakeResponses([[responses_checkpoint_call("legacy")], [say("after")]])
    try:
        h, _ = seeded_session(tmp_path / "s", RESPONSES, srv, monkeypatch, pre, complete=False)
        agent = Agent(h)
        agent.log_to_stderr = False
        agent.start()
        assert agent.run_turn(interactive=True) == ("replied", "after")
    finally:
        srv.close()

    final_items = read_transcript(h)
    assert final_items[:3] == [summary_item, image_only, human]
    _, receipt = checkpoint_receipts(RESPONSES, request_items(RESPONSES, srv.requests[1]))[0]
    # * The legacy warning is part of the first request even before it reaches the on-disk transcript.
    dropped = len(request_items(RESPONSES, srv.requests[0])) - 3
    assert receipt["status"] == "ok" and receipt["compacted_items"] == dropped
    assert "old answer" not in json.dumps(final_items, ensure_ascii=False)


# ---- T05: pair validation and checkpoint error receipts ------------------------------------------------------------ #
def test_t05_validate_pairs_rejects_malformed_groups_and_accepts_reused_ids():
    responses_open = [user_item(RESPONSES, "old"), call("view_image", 1, path="x")]
    with pytest.raises(ValueError):
        checkpointtool.validate_pairs(responses_open)
    chat_open = [user_item(CHAT, "old"), {"role": "assistant", "content": "",
                                          "tool_calls": [{"id": "c1", "type": "function",
                                                          "function": {"name": "view_image",
                                                                       "arguments": "{}"}}]}]
    with pytest.raises(ValueError):
        checkpointtool.validate_pairs(chat_open)
    mixed = [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"},
                                          {"type": "text", "text": "extra"}]}]
    with pytest.raises(ValueError):
        checkpointtool.validate_pairs(mixed)
    unmatched = [{"type": "function_call_output", "call_id": "missing", "output": "x"}]
    with pytest.raises(ValueError):
        checkpointtool.validate_pairs(unmatched)
    duplicate = [user_item(RESPONSES, "old"),
                 {"type": "function_call", "call_id": "dup", "name": "view_image", "arguments": "{}"},
                 {"type": "function_call", "call_id": "dup", "name": "view_image", "arguments": "{}"}]
    with pytest.raises(ValueError):
        checkpointtool.validate_pairs(duplicate)
    missing_id = [user_item(RESPONSES, "old"),
                  {"type": "function_call", "call_id": None, "name": "view_image", "arguments": "{}"}]
    with pytest.raises(ValueError):
        checkpointtool.validate_pairs(missing_id)
    non_string_id = [user_item(RESPONSES, "old"),
                     {"type": "function_call", "call_id": 7, "name": "view_image", "arguments": "{}"}]
    with pytest.raises(ValueError):
        checkpointtool.validate_pairs(non_string_id)
    with pytest.raises(ValueError):
        checkpointtool.validate_pairs(["not an item"])
    reused = [user_item(CHAT, "first"),
              {"role": "assistant", "content": "", "tool_calls": [{"id": "same", "type": "function",
                                                                   "function": {"name": "view_image",
                                                                                "arguments": "{}"}}]},
              {"role": "tool", "tool_call_id": "same", "content": "r1"},
              user_item(CHAT, "second"),
              {"role": "assistant", "content": "", "tool_calls": [{"id": "same", "type": "function",
                                                                   "function": {"name": "view_image",
                                                                                "arguments": "{}"}}]},
              {"role": "tool", "tool_call_id": "same", "content": "r2"}]
    assert checkpointtool.validate_pairs(reused) == [0, 3]


@pytest.mark.parametrize(("label", "provider", "items"), [
    ("responses-open-call", RESPONSES,
     lambda: [user_item(RESPONSES, "old"), call("view_image", 1, path="x")]),
    ("chat-open-tool-call", CHAT,
     lambda: [user_item(CHAT, "old"), {"role": "assistant", "content": "", "tool_calls": [
         {"id": "c1", "type": "function", "function": {"name": "view_image", "arguments": "{}"}}]}]),
    ("mixed-result-text", CHAT,
     lambda: [user_item(CHAT, "old"),
              {"role": "assistant", "content": "", "tool_calls": [
                  {"id": "t1", "type": "function", "function": {"name": "view_image", "arguments": '{"path":"x"}'}}]},
              {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"},
                                           {"type": "text", "text": "extra"}]}]),
    ("unmatched-result", RESPONSES,
     lambda: [user_item(RESPONSES, "old"),
              {"type": "function_call_output", "call_id": "missing", "output": "x"}]),
    ("duplicate-open-call", RESPONSES,
     lambda: [user_item(RESPONSES, "old"),
              {"type": "function_call", "call_id": "dup", "name": "view_image", "arguments": "{}"},
              {"type": "function_call", "call_id": "dup", "name": "view_image", "arguments": "{}"}]),
    ("missing-call-id", RESPONSES,
     lambda: [user_item(RESPONSES, "old"),
              {"type": "function_call", "call_id": None, "name": "view_image", "arguments": "{}"}]),
])
def test_t05_checkpoint_error_receipt_keeps_files_untouched(tmp_path, monkeypatch, label, provider, items):
    seeded = items()
    root = tmp_path / label
    holder = {}

    def respond_checkpoint(body):
        h = holder["h"]
        assert (h / "transcript.json").read_bytes() == holder["transcript_bytes"]
        assert (h / ".state" / "transcript.last_good.json").read_bytes() == holder["good_bytes"]
        return tool_call(provider, "checkpoint", summary="attempt", keep_recent_turns=0)

    def respond_done(body):
        h = holder["h"]
        assert (h / "transcript.json").read_bytes() == holder["transcript_bytes"]
        assert (h / ".state" / "transcript.last_good.json").read_bytes() == holder["good_bytes"]
        return reply(provider, "done")

    srv = SERVERS[provider]([respond_checkpoint, respond_done])
    try:
        h, agent = seeded_session(root, provider, srv, monkeypatch, seeded, complete=True)
        holder["h"] = h
        holder["transcript_bytes"] = (h / "transcript.json").read_bytes()
        good = h / ".state" / "transcript.last_good.json"
        good.write_bytes(b'{"items": []}\n')
        holder["good_bytes"] = good.read_bytes()
        assert agent.run_turn(interactive=True) == ("replied", "done")
    finally:
        srv.close()

    receipt_items = request_items(provider, srv.requests[1])
    _, receipt = checkpoint_receipts(provider, receipt_items)[0]
    assert receipt["status"] == "error" and receipt["compacted_items"] == 0
    assert receipt.get("error")
    final_items = read_transcript(h)
    assert final_items[:len(seeded)] == seeded
    assert "checkpoint" in json.dumps(final_items, ensure_ascii=False)


def test_t05_reused_gateway_tool_call_id_compacts_cleanly(tmp_path, monkeypatch):
    reused = [user_item(CHAT, "first"),
              {"role": "assistant", "content": "", "tool_calls": [{"id": "same", "type": "function",
                                                                   "function": {"name": "view_image",
                                                                                "arguments": "{}"}}]},
              {"role": "tool", "tool_call_id": "same", "content": "r1"},
              user_item(CHAT, "second"),
              {"role": "assistant", "content": "", "tool_calls": [{"id": "same", "type": "function",
                                                                   "function": {"name": "view_image",
                                                                                "arguments": "{}"}}]},
              {"role": "tool", "tool_call_id": "same", "content": "r2"}]
    srv = FakeChat([tool_call(CHAT, "checkpoint", summary="reuse", keep_recent_turns=0),
                    reply(CHAT, "after")])
    try:
        h, agent = seeded_session(tmp_path / "s", CHAT, srv, monkeypatch, reused, complete=True)
        assert agent.run_turn(interactive=True) == ("replied", "after")
    finally:
        srv.close()
    final_items = read_transcript(h)
    assert_paired(CHAT, final_items)
    assert final_items[:2] == [reused[0], reused[3]]
    _, receipt = checkpoint_receipts(CHAT, request_items(CHAT, srv.requests[1]))[0]
    assert receipt["status"] == "ok" and receipt["compacted_items"] == 4


# ---- T06: rejection paths and argument validation ------------------------------------------------------------------ #
@pytest.mark.parametrize("calls", [
    (("checkpoint", {"summary": "one", "keep_recent_turns": 0}),
     ("checkpoint", {"summary": "two", "keep_recent_turns": 0})),
    (("checkpoint", {"summary": "one", "keep_recent_turns": 0}), ("view_image", {"path": "pic.png"})),
    (("view_image", {"path": "pic.png"}), ("checkpoint", {"summary": "one", "keep_recent_turns": 0})),
])
@pytest.mark.parametrize("provider", [RESPONSES, CHAT])
def test_t06_checkpoint_must_be_the_only_tool_call(tmp_path, monkeypatch, provider, calls):
    png = make_png(2, 3, b"t06")
    srv = SERVERS[provider]([reply(provider, "assistant one"),
                             multi_call(provider, *calls),
                             reply(provider, "after")])
    try:
        h, agent = start_session(tmp_path / "s", provider, srv, monkeypatch)
        (tmp_path / "s" / "work" / "pic.png").write_bytes(png)
        assert agent.submit("first")[0] == "replied"
        assert agent.submit("second")[0] == "replied"
    finally:
        srv.close()
    final_items = read_transcript(h)
    receipts = checkpoint_receipts(provider, final_items)
    assert receipts and all(receipt["status"] == "error" for _, receipt in receipts)
    assert "assistant one" in json.dumps(final_items, ensure_ascii=False)


@pytest.mark.parametrize("arguments", [
    "{}",
    json.dumps({"summary": ""}),
    json.dumps({"summary": "  \n\t"}),
    json.dumps({"summary": 123}),
    json.dumps({"summary": "ok", "keep_recent_turns": -1}),
    json.dumps({"summary": "ok", "keep_recent_turns": True}),
    json.dumps({"summary": "ok", "keep_recent_turns": 1.5}),
    json.dumps({"summary": "ok", "keep_recent_turns": "1"}),
    json.dumps({"summary": "ok", "extra": 1}),
    json.dumps({"summary": "\ud800"}),
    '{"summary": "cut',
])
def test_t06_bad_checkpoint_arguments_produce_error_receipts(tmp_path, monkeypatch, arguments):
    summary = "never applied"
    bad_call = {"type": "function_call", "id": "fc_bad", "call_id": "call_bad",
                "name": "checkpoint", "arguments": arguments}
    srv = FakeResponses([[say("assistant one")], [bad_call], [say("after")]])
    try:
        h, agent = start_session(tmp_path / "s", RESPONSES, srv, monkeypatch)
        assert agent.submit("first")[0] == "replied"
        assert agent.submit("second")[0] == "replied"
    finally:
        srv.close()
    final_items = read_transcript(h)
    _, receipt = checkpoint_receipts(RESPONSES, final_items)[0]
    assert receipt["status"] == "error" and receipt["compacted_items"] == 0
    assert summary not in json.dumps(final_items, ensure_ascii=False)
    assert "assistant one" in json.dumps(final_items, ensure_ascii=False)


@pytest.mark.parametrize("provider", PROVIDER_LIST)
def test_t06_cut_checkpoint_call_is_invalid(tmp_path, monkeypatch, provider):
    srv = cutoff_server(["assistant one", [responses_checkpoint_call("cut")], "after"])
    try:
        h, agent = start_session(tmp_path / "s", provider, srv, monkeypatch)
        assert agent.submit("first")[0] == "replied"
        assert agent.submit("second")[0] == "replied"
    finally:
        srv.close()
    final_items = read_transcript(h)
    _, receipt = checkpoint_receipts(provider, final_items)[0]
    assert receipt["status"] == "error" and receipt["compacted_items"] == 0
    assert "assistant one" in json.dumps(final_items, ensure_ascii=False)


# ---- T07: direct _run_tool guard for pending edits ----------------------------------------------------------------- #
def test_t07_direct_run_tool_guard_blocks_pending_edit(tmp_path, monkeypatch):
    srv = FakeResponses([[say("assistant one")]])
    try:
        h, agent = start_session(tmp_path / "s", RESPONSES, srv, monkeypatch)
        assert agent.submit("first")[0] == "replied"
    finally:
        srv.close()
    edit_transcript(h, lambda items: [*items, user_item(RESPONSES, "pending edit")])
    agent.load_transcript_if_edited(when="between turns")
    assert agent.edited_pending is True
    transcript_bytes = (h / "transcript.json").read_bytes()
    good_bytes = (h / ".state" / "transcript.last_good.json").read_bytes()
    direct = agent_module._ToolCall(1, "call_direct", "checkpoint",
                                    {"summary": "direct", "keep_recent_turns": 0}, None)
    assert agent._run_tool(direct) is None
    assert agent.edited_pending is True
    assert (h / "transcript.json").read_bytes() == transcript_bytes
    assert (h / ".state" / "transcript.last_good.json").read_bytes() == good_bytes
    receipt_item = agent.items[-1]
    assert receipt_item["type"] == "function_call_output"
    receipt = parse_receipt(receipt_item["output"])
    assert receipt["status"] == "error" and receipt["compacted_items"] == 0
    errors = [record for record in journal_records(h, "tool_error") if record.get("tool") == "checkpoint"]
    assert len(errors) == 1 and errors[0]["status"] == "error"


# ---- T08: noop ---------------------------------------------------------------------------------------------------- #
def test_t08_noop_when_nothing_is_removable(tmp_path, monkeypatch):
    holder = {}

    def respond_noop(body):
        h = holder["h"]
        holder["transcript_before"] = (h / "transcript.json").read_bytes()
        holder["good_before"] = (h / ".state" / "transcript.last_good.json").read_bytes()
        return [call("checkpoint", 1, summary="nothing to drop", keep_recent_turns=0)]

    def respond_after(body):
        h = holder["h"]
        assert meta(h)["transcript_edit_pending"] is False
        assert (h / "transcript.json").read_bytes() == holder["transcript_before"]
        assert (h / ".state" / "transcript.last_good.json").read_bytes() == holder["good_before"]
        return [say("after noop")]

    srv = FakeResponses([respond_noop, respond_after])
    try:
        h, agent = start_session(tmp_path / "s", RESPONSES, srv, monkeypatch)
        holder["h"] = h
        assert agent.submit("only message") == ("replied", "after noop")
    finally:
        srv.close()
    assert agent.edited_pending is False
    saved = meta(h)
    assert saved["transcript_edit_pending"] is False
    assert "rollback_user_origins" not in saved
    _, receipt = checkpoint_receipts(RESPONSES, request_items(RESPONSES, srv.requests[1]))[0]
    assert receipt["status"] == "noop" and receipt["compacted_items"] == 0
    final_items = read_transcript(h)
    assert_paired(RESPONSES, final_items)
    assert final_items[0] == user_item(RESPONSES, "only message")


# ---- T09: disabled paths ------------------------------------------------------------------------------------------- #
def test_t09_disabled_config_hides_rejects_and_leaves_transcript(tmp_path, monkeypatch):
    holder = {}

    def hallucinated(body):
        h = holder["h"]
        holder["transcript_before"] = (h / "transcript.json").read_bytes()
        holder["good_before"] = (h / ".state" / "transcript.last_good.json").read_bytes()
        return [call("checkpoint", 1, summary="hallucinated", keep_recent_turns=0)]

    def after(body):
        h = holder["h"]
        assert (h / "transcript.json").read_bytes() == holder["transcript_before"]
        assert (h / ".state" / "transcript.last_good.json").read_bytes() == holder["good_before"]
        return [say("after")]

    srv = FakeResponses([hallucinated, after])
    try:
        h = make_session(tmp_path / "disabled", srv.url, provider=RESPONSES, model="fake", auth="none",
                         status_line=False, checkpoint_tool={"enabled": False})
        agent = Agent(h)
        agent.log_to_stderr = False
        agent.start()
        holder["h"] = h
        assert agent.cfg["checkpoint_tool"] == {"enabled": False}
        assert "checkpoint" not in [tool["name"] for tool in agent.tools]
        assert checkpointtool.PROMPT_NOTE not in agent.prompt
        assert agent.submit("hello") == ("replied", "after")
        assert srv.requests[0]["tools"]
        assert all(tool["name"] != "checkpoint" for tool in srv.requests[0]["tools"])
        assert checkpointtool.PROMPT_NOTE not in srv.requests[0]["instructions"]
        _, receipt = checkpoint_receipts(RESPONSES, request_items(RESPONSES, srv.requests[1]))[0]
        assert receipt["status"] == "error" and receipt["compacted_items"] == 0
    finally:
        srv.close()


def test_t09_env_disable_tools_overrides_enabled_setting(tmp_path, monkeypatch):
    monkeypatch.setenv(shellenv.ENV_DISABLE_TOOLS, "1")
    holder = {}

    def hallucinated(body):
        h = holder["h"]
        holder["transcript_before"] = (h / "transcript.json").read_bytes()
        holder["good_before"] = (h / ".state" / "transcript.last_good.json").read_bytes()
        return [call("checkpoint", 1, summary="disabled", keep_recent_turns=0)]

    def after(body):
        h = holder["h"]
        assert (h / "transcript.json").read_bytes() == holder["transcript_before"]
        assert (h / ".state" / "transcript.last_good.json").read_bytes() == holder["good_before"]
        return [say("after")]

    srv = FakeResponses([hallucinated, after])
    try:
        h, agent = start_session(tmp_path / "s", RESPONSES, srv, monkeypatch)
        holder["h"] = h
        assert agent.cfg["checkpoint_tool"] == {"enabled": True}
        assert agent.tools == []
        assert checkpointtool.PROMPT_NOTE not in agent.prompt
        assert agent.submit("hello") == ("replied", "after")
        assert srv.requests[0]["tools"] == []
        assert checkpointtool.PROMPT_NOTE not in srv.requests[0]["instructions"]
        _, receipt = checkpoint_receipts(RESPONSES, request_items(RESPONSES, srv.requests[1]))[0]
        assert receipt["status"] == "error" and receipt["compacted_items"] == 0
    finally:
        srv.close()


# ---- T10: settings validation and managed-session inheritance ------------------------------------------------------ #
def test_t10_settings_validation_read_settings(tmp_path, isolated_home):
    for invalid in ([], None, {"enabled": "yes"}, {"enabled": 1}, "true"):
        with pytest.raises(ValueError):
            checkpointtool.settings(invalid)
    assert checkpointtool.settings({}) == {"enabled": True}
    assert checkpointtool.settings({"enabled": False}) == {"enabled": False}
    assert checkpointtool.settings({"enabled": True}) == {"enabled": True}
    assert checkpointtool.settings({"enabled": True, "future_setting": {"keep": "value"}}) == {"enabled": True}
    for invalid in ([], None, {"enabled": "yes"}, {"enabled": 1}, "true"):
        isolated_home.mkdir(parents=True, exist_ok=True)
        (isolated_home / "config.json").write_text(json.dumps({"checkpoint_tool": invalid}), encoding="utf-8")
        with pytest.raises(session.SettingsError):
            session.read_settings()
    for valid in ({}, {"enabled": True}, {"enabled": False}, {"enabled": True, "future_setting": {"x": 1}}):
        (isolated_home / "config.json").write_text(json.dumps({"checkpoint_tool": valid}), encoding="utf-8")
        assert session.read_settings()["checkpoint_tool"] == valid
    (isolated_home / "config.json").unlink()


def test_t10_managed_session_inherits_refreshes_and_keeps_previous_on_invalid(tmp_path, isolated_home):
    srv = FakeResponses([[say("one")], [say("two")], [say("three")], [say("four")], [say("five")]])
    try:
        session.write_settings({"api_base": srv.url, "model": "fake", "auth": "none"})
        work = tmp_path / "work"
        work.mkdir()
        directory = session.create(work, interactive=False, overrides={"status_line": False})
        config_path = directory / "config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        assert "checkpoint_tool" not in config
        agent = Agent(directory)
        agent.log_to_stderr = False
        agent.start()
        try:
            assert agent.cfg["checkpoint_tool"] == {"enabled": True}
            assert "checkpoint" in [tool["name"] for tool in agent.tools]
            assert checkpointtool.PROMPT_NOTE in agent.prompt
            assert agent.submit("first")[0] == "replied"

            session.save_setting("checkpoint_tool", {"enabled": False})
            assert agent.submit("second")[0] == "replied"
            assert agent.cfg["checkpoint_tool"] == {"enabled": False}

            config = json.loads(config_path.read_text(encoding="utf-8"))
            config["checkpoint_tool"] = {"enabled": True}
            config_path.write_text(json.dumps(config), encoding="utf-8")
            assert agent.submit("third")[0] == "replied"
            assert agent.cfg["checkpoint_tool"] == {"enabled": True}

            del config["checkpoint_tool"]
            config_path.write_text(json.dumps(config), encoding="utf-8")
            assert agent.submit("fourth")[0] == "replied"
            assert agent.cfg["checkpoint_tool"] == {"enabled": False}

            config["checkpoint_tool"] = {"enabled": "yes"}
            config_path.write_text(json.dumps(config), encoding="utf-8")
            assert agent.submit("fifth")[0] == "replied"
            assert agent.cfg["checkpoint_tool"] == {"enabled": False}
            assert "checkpoint" not in [tool["name"] for tool in agent.tools]
            notes = request_notes(srv.requests[4], RESPONSES)
            assert any("checkpoint_tool" in note for note in notes)
        finally:
            agent.cancel()
    finally:
        srv.close()
    presence = [any(tool["name"] == "checkpoint" for tool in request["tools"])
                if "tools" in request else False for request in srv.requests]
    assert presence == [True, False, True, False, False]
    prompt_notes = [checkpointtool.PROMPT_NOTE in request["instructions"] for request in srv.requests]
    assert prompt_notes == [True, False, True, False, False]


# ---- T11: API rejection rolls back to pre-checkpoint history ------------------------------------------------------- #
def reject_checkpoint_request(srv, fail):
    """Reject the checkpoint draft on the wire, leaving the next scripted reply for recovery."""
    handler = srv.httpd.RequestHandlerClass
    scripted = handler.do_POST
    rejected = False

    def respond(self):
        nonlocal rejected
        if rejected or len(srv.requests) != 2:
            return scripted(self)
        rejected = True
        status, error = fail(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        if status == 200:
            send_sse(self, [{"type": "error", "error": error}])
        else:
            send_json(self, status, {"error": error})

    handler.do_POST = respond


@pytest.mark.parametrize(("mode", "reason"), [("400", "HTTP 400"), ("422", "HTTP 422"),
                                              ("stream", "stream validation")])
def test_t11_api_rejection_rolls_back_checkpoint_draft(tmp_path, monkeypatch, mode, reason):
    summary = "t11 summary"
    holder, pre = {}, {}

    def respond_checkpoint(body):
        h = holder["h"]
        pre["items"] = read_transcript(h)
        pre["origins"] = meta(h)["user_origins"]["digests"]
        pre["good_bytes"] = (h / ".state" / "transcript.last_good.json").read_bytes()
        return [responses_checkpoint_call(summary)]

    def recover(body):
        h = holder["h"]
        saved = json.loads((h / "transcript.json").read_text(encoding="utf-8"))
        assert saved["items"][:len(pre["items"])] == pre["items"]
        assert len(saved["items"]) == len(pre["items"]) + 1
        assert meta(h)["transcript_edit_pending"] is False
        assert "rollback_user_origins" not in meta(h)
        assert (h / ".state" / "transcript.last_good.json").read_bytes() == (h / "transcript.json").read_bytes()
        assert journal_records(h, "transcript_revert")
        assert "checkpoint" not in json.dumps(saved["items"], ensure_ascii=False)
        return [say("recovered")]

    srv = FakeResponses([[say("assistant one")], respond_checkpoint, recover])
    try:
        h, agent = start_session(tmp_path / "s", RESPONSES, srv, monkeypatch)
        holder["h"] = h

        def fail(body):
            items = body["input"]
            draft_json = json.dumps(items, ensure_ascii=False)
            assert "first human" in draft_json and "second human" in draft_json
            assert "assistant one" not in draft_json
            saved_meta = meta(h)
            assert saved_meta["transcript_edit_pending"] is True
            assert "rollback_user_origins" in saved_meta
            assert (h / ".state" / "transcript.last_good.json").read_bytes() == pre["good_bytes"]
            saved = json.loads((h / "transcript.json").read_text(encoding="utf-8"))
            assert isinstance(saved, dict) and set(saved) == {"items"}
            assert [item_text(item) for item in saved["items"][:2]] == ["first human", "second human"]
            assert "assistant one" not in json.dumps(saved["items"], ensure_ascii=False)
            assert checkpoint_receipts(RESPONSES, items)[0][1]["status"] == "ok"
            if mode == "400":
                return 400, {"message": "invalid request"}
            if mode == "422":
                return 422, {"message": "input[1].content: missing field `wrapped`"}
            return 200, {"code": "validation_error",
                         "message": "No tool call found for function call output with call_id call_checkpoint_1."}

        reject_checkpoint_request(srv, fail)
        assert agent.submit("first human") == ("replied", "assistant one")
        assert agent.submit("second human") == ("replied", "recovered")
    finally:
        srv.close()

    assert pre["origins"] == meta(h)["user_origins"]["digests"] and len(pre["origins"]) == 2
    final_items = read_transcript(h)
    assert final_items[:len(pre["items"])] == pre["items"]
    tail = final_items[len(pre["items"]):]
    assert tail and next(item for item in tail if item.get("role") == "developer")
    notice = next(item for item in tail if item.get("role") == "developer")
    assert item_text(notice).startswith("[harness]") and reason in item_text(notice)
    assert "checkpoint" not in json.dumps(final_items, ensure_ascii=False)
    assert agent.edited_pending is False
    saved_meta = meta(h)
    assert saved_meta["transcript_edit_pending"] is False
    assert "rollback_user_origins" not in saved_meta
    assert saved_meta["user_origins"]["digests"] == pre["origins"] and saved_meta["user_origins"]["complete"] is True
    reverts = journal_records(h, "transcript_revert")
    assert len(reverts) == 1 and reverts[0]["error"] == reason
    assert (h / ".state" / "transcript.last_good.json").read_bytes() == (h / "transcript.json").read_bytes()


# ---- T12: valid newer manual edit during the failing request ------------------------------------------------------- #
def test_t12_valid_newer_edit_during_400_is_kept_without_revert(tmp_path, monkeypatch):
    holder, pre = {}, {}

    def respond_checkpoint(body):
        h = holder["h"]
        pre["items"] = read_transcript(h)
        return [responses_checkpoint_call("t12 summary")]

    def accepted(body):
        items = body["input"]
        payload = json.dumps(items, ensure_ascii=False)
        assert "newer manual revision" in payload
        assert "newer manual revision" in payload and "checkpoint" in payload
        assert checkpoint_receipts(RESPONSES, items)[0][1]["status"] == "ok"
        assert not journal_records(holder["h"], "transcript_revert")
        return [say("accepted newer")]

    srv = FakeResponses([[say("assistant one")], respond_checkpoint, accepted])
    try:
        h, agent = start_session(tmp_path / "s", RESPONSES, srv, monkeypatch)
        holder["h"] = h

        def fail(body):
            items = read_transcript(h)
            assert "assistant one" not in json.dumps(items, ensure_ascii=False)
            edit_transcript(h, lambda current: [*current, user_item(RESPONSES, "newer manual revision")])
            return 400, {"message": "invalid request"}

        reject_checkpoint_request(srv, fail)
        assert agent.submit("first") == ("replied", "assistant one")
        assert agent.submit("second") == ("replied", "accepted newer")
    finally:
        srv.close()

    final_items = read_transcript(h)
    assert any(item_text(item) == "newer manual revision" for item in final_items)
    assert_paired(RESPONSES, final_items)
    assert not journal_records(h, "transcript_revert")
    assert journal_records(h, "transcript_edit")
    assert agent.edited_pending is False
    saved_meta = meta(h)
    assert saved_meta["transcript_edit_pending"] is False
    assert "rollback_user_origins" not in saved_meta
    good = json.loads((h / ".state" / "transcript.last_good.json").read_text(encoding="utf-8"))["items"]
    assert good == final_items
    assert any("newer manual revision" in json.dumps(item, ensure_ascii=False) for item in good)


# ---- T13: corrupt draft during the failing request ----------------------------------------------------------------- #
def test_t13_corrupt_draft_is_overwritten_and_rejected_checkpoint_not_resent(tmp_path, monkeypatch):
    holder, pre, seen = {}, {}, {}

    def respond_checkpoint(body):
        h = holder["h"]
        pre["items"] = read_transcript(h)
        pre["origins"] = meta(h)["user_origins"]["digests"]
        return [responses_checkpoint_call("t13 summary")]

    def recover(body):
        h = holder["h"]
        saved = json.loads((h / "transcript.json").read_text(encoding="utf-8"))
        assert isinstance(saved, dict) and saved["items"][:len(pre["items"])] == pre["items"]
        assert "checkpoint" not in json.dumps(saved["items"], ensure_ascii=False)
        items = body["input"]
        payload = json.dumps(items, ensure_ascii=False)
        assert "checkpoint" not in payload
        notes = request_notes(body, RESPONSES)
        warnings = [note for note in notes if "transcript.json" in note and "400" not in note]
        assert len(warnings) == 1
        seen["warning"] = warnings[0]
        assert sum(note.count(seen["warning"]) for note in notes) == 1
        assert any("400" in note for note in notes)
        return [say("recovered")]

    srv = FakeResponses([[say("assistant one")], respond_checkpoint, recover])
    try:
        h, agent = start_session(tmp_path / "s", RESPONSES, srv, monkeypatch)
        holder["h"] = h

        def fail(body):
            (h / "transcript.json").write_text("{broken", encoding="utf-8")
            return 400, {"message": "invalid request"}

        reject_checkpoint_request(srv, fail)
        assert agent.submit("first") == ("replied", "assistant one")
        assert agent.submit("second") == ("replied", "recovered")
    finally:
        srv.close()

    final_items = read_transcript(h)
    assert final_items[:len(pre["items"])] == pre["items"]
    assert "checkpoint" not in json.dumps(final_items, ensure_ascii=False)
    texts = all_item_texts(final_items)
    assert sum(text.count(seen["warning"]) for text in texts) == 1
    assert len(journal_records(h, "transcript_revert")) == 1
    assert agent.edited_pending is False
    saved_meta = meta(h)
    assert saved_meta["transcript_edit_pending"] is False
    assert "rollback_user_origins" not in saved_meta
    assert saved_meta["user_origins"]["digests"] == pre["origins"]


def test_t13_corrupt_draft_then_max_turns_exhaustion_recovers(tmp_path, monkeypatch):
    holder, pre = {}, {}

    def respond_checkpoint(body):
        h = holder["h"]
        pre["items"] = read_transcript(h)
        return [responses_checkpoint_call("t13 max turns")]

    srv = FakeResponses([[say("assistant one")], respond_checkpoint, [say("after limit")]])
    try:
        h, agent = start_session(tmp_path / "s", RESPONSES, srv, monkeypatch, max_turns=2)
        holder["h"] = h

        def fail(body):
            (h / "transcript.json").write_text("{broken", encoding="utf-8")
            return 400, {"message": "invalid request"}

        reject_checkpoint_request(srv, fail)
        assert agent.submit("first") == ("replied", "assistant one")
        status = agent.submit("second")
        assert status == ("stopped_max_turns", "max_turns=2 reached")
        saved = json.loads((h / "transcript.json").read_text(encoding="utf-8"))
        assert isinstance(saved, dict) and saved["items"][:len(pre["items"])] == pre["items"]
        assert "checkpoint" not in json.dumps(saved["items"], ensure_ascii=False)
        assert agent.edited_pending is False
        saved_meta = meta(h)
        assert saved_meta["transcript_edit_pending"] is False
        assert "rollback_user_origins" not in saved_meta
        assert len(journal_records(h, "transcript_revert")) == 1
        assert (h / ".state" / "transcript.last_good.json").read_bytes() == (h / "transcript.json").read_bytes()
        queued = [note for note in agent.notes if "transcript.json" in note]
        assert len(queued) == 1
        assert agent.submit("continue") == ("replied", "after limit")
    finally:
        srv.close()
    final_items = read_transcript(h)
    assert "checkpoint" not in json.dumps(final_items, ensure_ascii=False)
    texts = all_item_texts(final_items)
    assert sum(text.count(queued[0]) for text in texts) == 1
    assert len(journal_records(h, "transcript_revert")) == 1


# ---- T14: concurrent manual edits win over checkpointing ----------------------------------------------------------- #
def test_t14_initial_sha_check_loses_to_manual_edit(tmp_path, monkeypatch):
    holder, pre = {}, {}

    def respond_checkpoint(body):
        h = holder["h"]
        pre["items"] = read_transcript(h)
        pre["origins"] = meta(h)["user_origins"]["digests"]

        def change(items):
            for item in items:
                if item.get("role") == "assistant" and "assistant one" in item_text(item):
                    item["content"] = [{"type": "output_text", "text": "INITIAL CHECK EDIT WINS"}]
                    return
            raise AssertionError("assistant item missing")

        edit_transcript(h, change)
        return [responses_checkpoint_call("t14a summary")]

    def accepted(body):
        payload = json.dumps(body["input"], ensure_ascii=False)
        assert "INITIAL CHECK EDIT WINS" in payload
        assert checkpoint_receipts(RESPONSES, body["input"])[0][1]["status"] == "error"
        return [say("manual accepted")]

    srv = FakeResponses([[say("assistant one")], respond_checkpoint, accepted])
    try:
        h, agent = start_session(tmp_path / "s", RESPONSES, srv, monkeypatch)
        holder["h"] = h
        assert agent.submit("first") == ("replied", "assistant one")
        assert agent.submit("second") == ("replied", "manual accepted")
    finally:
        srv.close()

    final_items = read_transcript(h)
    payload = json.dumps(final_items, ensure_ascii=False)
    assert "INITIAL CHECK EDIT WINS" in payload and "assistant one" not in payload
    assert "manual accepted" in payload
    assert checkpoint_receipts(RESPONSES, final_items)[0][1]["status"] == "error"
    assert agent.edited_pending is False
    assert agent.items == final_items
    saved_meta = meta(h)
    assert saved_meta["transcript_edit_pending"] is False
    assert "rollback_user_origins" not in saved_meta
    assert saved_meta["user_origins"]["digests"] == pre["origins"]
    good = json.loads((h / ".state" / "transcript.last_good.json").read_text(encoding="utf-8"))["items"]
    assert good == final_items


def test_t14_pre_write_race_window_manual_edit_wins(tmp_path, monkeypatch):
    holder, pre, injected = {}, {}, []

    def respond_checkpoint(body):
        h = holder["h"]
        pre["items"] = read_transcript(h)
        pre["origins"] = meta(h)["user_origins"]["digests"]
        return [responses_checkpoint_call("t14b summary")]

    def accepted(body):
        payload = json.dumps(body["input"], ensure_ascii=False)
        assert "RACE EDIT WINS" in payload
        assert checkpoint_receipts(RESPONSES, body["input"])[0][1]["status"] == "error"
        return [say("race accepted")]

    srv = FakeResponses([[say("assistant one")], respond_checkpoint, accepted])
    try:
        h, agent = start_session(tmp_path / "s", RESPONSES, srv, monkeypatch)
        holder["h"] = h
        assert agent.submit("first") == ("replied", "assistant one")

        original_confirm = agent.bash_jobs.confirm_before_conversion

        def racing_confirm():
            if not injected:
                injected.append(True)

                def change(items):
                    for item in items:
                        if item.get("role") == "assistant" and "assistant one" in item_text(item):
                            item["content"] = [{"type": "output_text", "text": "RACE EDIT WINS"}]
                            return
                    raise AssertionError("assistant item missing")

                edit_transcript(h, change)
            original_confirm()

        monkeypatch.setattr(agent.bash_jobs, "confirm_before_conversion", racing_confirm)
        assert agent.submit("second") == ("replied", "race accepted")
    finally:
        srv.close()

    assert injected == [True]
    final_items = read_transcript(h)
    payload = json.dumps(final_items, ensure_ascii=False)
    assert "RACE EDIT WINS" in payload and "assistant one" not in payload
    assert checkpoint_receipts(RESPONSES, final_items)[0][1]["status"] == "error"
    assert agent.edited_pending is False
    assert agent.items == final_items
    saved_meta = meta(h)
    assert saved_meta["transcript_edit_pending"] is False
    assert "rollback_user_origins" not in saved_meta
    assert saved_meta["user_origins"]["digests"] == pre["origins"]
    good = json.loads((h / ".state" / "transcript.last_good.json").read_text(encoding="utf-8"))["items"]
    assert good == final_items


# ---- T15: write fault during checkpoint leaves files and queued notes intact --------------------------------------- #
@pytest.mark.parametrize("target", ["replace", "write_bytes"])
def test_t15_checkpoint_write_failure_is_atomic_and_keeps_notes(tmp_path, monkeypatch, target):
    holder, pre, failed, seen = {}, {}, [], {}
    note_text = "[harness] queued before checkpoint"

    def respond_checkpoint(body):
        h = holder["h"]
        pre["items"] = read_transcript(h)
        pre["transcript_bytes"] = (h / "transcript.json").read_bytes()
        pre["good_bytes"] = (h / ".state" / "transcript.last_good.json").read_bytes()
        holder["agent"].notes.append(note_text)
        return [responses_checkpoint_call("t15 summary")]

    def after(body):
        h = holder["h"]
        assert (h / "transcript.json").read_bytes() == pre["transcript_bytes"]
        assert (h / ".state" / "transcript.last_good.json").read_bytes() == pre["good_bytes"]
        assert [path for path in h.rglob("*") if path.name.endswith(".tmp")] == []
        assert note_text in json.dumps(body["input"], ensure_ascii=False)
        assert "checkpoint" in json.dumps(body["input"], ensure_ascii=False)
        assert checkpoint_receipts(RESPONSES, body["input"])[0][1]["status"] == "error"
        seen["checked"] = True
        return [say("done")]

    srv = FakeResponses([[say("assistant one")], respond_checkpoint, after])
    try:
        h, agent = start_session(tmp_path / "s", RESPONSES, srv, monkeypatch)
        holder["h"] = h
        holder["agent"] = agent
        if target == "replace":
            real = atomicfile.replace

            def flaky(staged, destination):
                if destination == h / "transcript.json" and agent.edited_pending and not failed:
                    failed.append(True)
                    raise OSError("simulated replace failure")
                return real(staged, destination)

            monkeypatch.setattr(atomicfile, "replace", flaky)
        else:
            real = atomicfile.write_bytes

            def flaky(path, raw, **kwargs):
                if path == h / "transcript.json" and agent.edited_pending and not failed:
                    failed.append(True)
                    raise OSError("simulated write failure")
                return real(path, raw, **kwargs)

            monkeypatch.setattr(atomicfile, "write_bytes", flaky)
        assert agent.submit("first") == ("replied", "assistant one")
        assert agent.submit("second") == ("replied", "done")
    finally:
        srv.close()

    assert failed == [True] and seen == {"checked": True}
    assert agent.edited_pending is False
    saved_meta = meta(h)
    assert saved_meta["transcript_edit_pending"] is False
    assert "rollback_user_origins" not in saved_meta
    errors = [record for record in journal_records(h, "tool_error") if record.get("tool") == "checkpoint"]
    assert len(errors) == 1 and errors[0]["status"] == "error"
    final_items = read_transcript(h)
    assert final_items[:len(pre["items"])] == pre["items"]
    texts = all_item_texts(final_items)
    assert sum(text.count(note_text) for text in texts) == 1
    assert_paired(RESPONSES, final_items)


# ---- T16: legacy JSON-array transcript without _last_good --------------------------------------------------------- #
def test_t16_bare_array_transcript_seeds_last_good_and_rolls_back(tmp_path, monkeypatch):
    holder, pre, seen = {}, {}, {}
    seed = [user_item(RESPONSES, "first human"), say("old assistant"), user_item(RESPONSES, "second human")]
    responses = []

    def first_request(body):
        h = holder["h"]
        assert (h / "transcript.json").read_text(encoding="utf-8").lstrip().startswith("[")
        assert not (h / ".state" / "transcript.last_good.json").exists()
        pre["items"] = copy.deepcopy(seed)
        return [responses_checkpoint_call("t16 summary")]

    def draft_request(body):
        h = holder["h"]
        good_path = h / ".state" / "transcript.last_good.json"
        assert good_path.exists()
        good = json.loads(good_path.read_text(encoding="utf-8"))
        assert isinstance(good, dict) and set(good) == {"items"} and good["items"] == pre["items"]
        saved = json.loads((h / "transcript.json").read_text(encoding="utf-8"))
        assert isinstance(saved, dict) and set(saved) == {"items"}
        assert checkpoint_receipts(RESPONSES, body["input"])[0][1]["status"] == "ok"
        assert meta(h)["transcript_edit_pending"] is True
        return ("error", 400, {"error": {"message": "invalid request"}})

    def recovery_request(body):
        h = holder["h"]
        saved = json.loads((h / "transcript.json").read_text(encoding="utf-8"))
        assert isinstance(saved, dict) and saved["items"][:len(pre["items"])] == pre["items"]
        assert "checkpoint" not in json.dumps(saved["items"], ensure_ascii=False)
        assert (h / ".state" / "transcript.last_good.json").read_bytes() == (h / "transcript.json").read_bytes()
        seen["recovered"] = True
        return [say("recovered")]

    responses.extend([first_request, draft_request, recovery_request])
    srv = FakeResponses(responses)
    try:
        h, agent = seeded_session(tmp_path / "s", RESPONSES, srv, monkeypatch, seed, complete=True, bare=True)
        holder["h"] = h
        assert agent.items == seed
        assert not (h / ".state" / "transcript.last_good.json").exists()
        assert agent.run_turn(interactive=True) == ("replied", "recovered")
    finally:
        srv.close()

    assert seen == {"recovered": True}
    final_items = read_transcript(h)
    assert final_items[:len(seed)] == seed
    assert "checkpoint" not in json.dumps(final_items, ensure_ascii=False)
    assert len(journal_records(h, "transcript_revert")) == 1
    saved_meta = meta(h)
    assert saved_meta["transcript_edit_pending"] is False
    assert "rollback_user_origins" not in saved_meta
    good = json.loads((h / ".state" / "transcript.last_good.json").read_text(encoding="utf-8"))["items"]
    assert good == final_items


# ---- T17: legacy complete=False preservation and tracked image originals ------------------------------------------ #
def test_t17_legacy_incomplete_preserves_user_boundaries_and_drops_models(tmp_path, monkeypatch):
    png, png2 = make_png(2, 3, b"t17a"), make_png(4, 5, b"t17b")
    items = [
        user_item(CHAT, "human one", [png]),
        {"role": "assistant", "content": "", "tool_calls": [{
            "id": "call_legacy", "type": "function",
            "function": {"name": "view_image", "arguments": "{\"path\": \"x\"}"}}]},
        {"role": "tool", "tool_call_id": "call_legacy", "content": "tool result marker"},
        {"role": "assistant", "content": "old assistant reply"},
        {"role": "user", "content": "[harness] legacy user text"},
        {"role": "user", "content": compaction.PREFIX + "legacy summary" + compaction.SUFFIX},
        {"role": "user", "content": [{"type": "image_url",
                                      "image_url": {"url": image_data_url(png2)}}]},
        {"role": "user", "content": "[harness] developer note"},
    ]
    expected_kept = [items[0], items[4], items[5], items[6]]
    srv = FakeChat([tool_call(CHAT, "checkpoint", summary="legacy", keep_recent_turns=0),
                    reply(CHAT, "after")])
    try:
        # * Even a partial registry can attest to a literal user prefix without protecting a developer note.
        h, agent = seeded_session(tmp_path / "s", CHAT, srv, monkeypatch, items, complete=False,
                                  digests=[agent_module.user_digest(items[4], CHAT)])
        assert agent.run_turn(interactive=True) == ("replied", "after")
    finally:
        srv.close()
    final_items = read_transcript(h)
    assert final_items[:len(expected_kept)] == expected_kept
    assert_paired(CHAT, final_items)
    payload = json.dumps(final_items, ensure_ascii=False)
    assert "old assistant reply" not in payload and "tool result marker" not in payload
    assert "call_legacy" not in payload
    assert png in decoded_image_bytes(final_items[0]["content"])
    assert png2 in decoded_image_bytes(final_items[3]["content"])
    _, receipt = checkpoint_receipts(CHAT, request_items(CHAT, srv.requests[1]))[0]
    dropped = len(request_items(CHAT, srv.requests[0])) - len(expected_kept)
    assert receipt["status"] == "ok" and receipt["compacted_items"] == dropped


def test_t17_complete_history_preserves_tracked_image_original_bytes(tmp_path, monkeypatch):
    holder, pre = {}, {}
    png = make_png(2, 3, b"t17c")
    image_part = {"type": "input_image", "image_url": image_data_url(png)}

    def respond_checkpoint(body):
        h = holder["h"]
        pre["items"] = read_transcript(h)
        pre["origins"] = meta(h)["user_origins"]["digests"]
        return tool_call(CHAT, "checkpoint", summary="image", keep_recent_turns=0)

    srv = FakeChat([reply(CHAT, "saw it"), respond_checkpoint, reply(CHAT, "after")])
    try:
        h, agent = start_session(tmp_path / "s", CHAT, srv, monkeypatch)
        holder["h"] = h
        assert agent.submit("look", images=[image_part])[0] == "replied"
        assert agent.submit("second human")[0] == "replied"
    finally:
        srv.close()
    pre_items = pre["items"]
    image_human = next(item for item in pre_items
                       if item.get("role") == "user" and item_text(item) == "look")
    second_human = next(item for item in pre_items
                        if item.get("role") == "user" and item_text(item) == "second human")
    final_items = read_transcript(h)
    assert final_items[1] == second_human
    assert item_text(final_items[0]).startswith(item_text(image_human))
    assert "data:image" not in json.dumps(final_items[0])
    assert (h / "images" / "0001.webp").read_bytes() == expected_webp(png)
    saved_meta = meta(h)
    entries = saved_meta["user_origins"]["entries"]
    assert [e["original_digest"] for e in entries] == pre["origins"]
    assert entries[0]["msg_id"] in item_text(final_items[0]) and "images/0001.webp" in item_text(final_items[0])
    assert saved_meta["user_origins"]["complete"] is True
    _, receipt = checkpoint_receipts(CHAT, request_items(CHAT, srv.requests[2]))[0]
    # * Only the two human anchors survive. Both the assistant reply and the arrival notice expire.
    assert receipt["status"] == "ok" and receipt["compacted_items"] == len(pre_items) - 2


# ---- T18: manual edits before and after an accepted checkpoint ----------------------------------------------------- #
def test_t18_manual_edits_around_checkpoint_and_rollback(tmp_path, monkeypatch):
    srv = FakeResponses([
        [say("assistant one")],
        [say("after manual edit")],
        [responses_checkpoint_call("t18 summary")],
        [say("accepted checkpoint")],
        ("error", 400, {"error": {"message": "invalid request"}}),
        [say("after checkpoint rollback")],
    ])
    try:
        h, agent = start_session(tmp_path / "s", RESPONSES, srv, monkeypatch)
        assert agent.submit("human one") == ("replied", "assistant one")
        edit_transcript(h, lambda items: [*items, user_item(RESPONSES, "manual before checkpoint")])
        agent.load_transcript_if_edited(when="between turns")
        assert agent.edited_pending is True
        assert agent.submit("human two") == ("replied", "after manual edit")
        assert "manual before checkpoint" in json.dumps(srv.requests[1]["input"], ensure_ascii=False)
        assert agent.submit("human three") == ("replied", "accepted checkpoint")

        checkpointed = read_transcript(h)
        assert "manual before checkpoint" in json.dumps(checkpointed, ensure_ascii=False)
        assert checkpoint_receipts(RESPONSES, checkpointed)[0][1]["status"] == "ok"
        last_good = json.loads((h / ".state" / "transcript.last_good.json").read_text(encoding="utf-8"))
        assert last_good["items"] == checkpointed
        assert "assistant one" not in json.dumps(checkpointed, ensure_ascii=False)
        assert "after manual edit" not in json.dumps(checkpointed, ensure_ascii=False)

        def bump(items):
            for item in items:
                if item.get("role") == "assistant":
                    for block in item.get("content") or []:
                        if isinstance(block, dict) and isinstance(block.get("text"), str):
                            block["text"] += "!"
                            return
            raise AssertionError("no assistant text to edit")

        edit_transcript(h, bump)
        agent.load_transcript_if_edited(when="between turns")
        assert agent.edited_pending is True
        assert agent.submit("human four") == ("replied", "after checkpoint rollback")
    finally:
        srv.close()

    final_items = read_transcript(h)
    payload = json.dumps(final_items, ensure_ascii=False)
    assert "manual before checkpoint" in payload and "human four" in payload
    assert "accepted checkpoint!" not in payload
    assert checkpoint_receipts(RESPONSES, final_items)[0][1]["status"] == "ok"
    assert "assistant one" not in payload and "after manual edit" not in payload
    assert len(journal_records(h, "transcript_revert")) == 1
    saved_meta = meta(h)
    assert saved_meta["transcript_edit_pending"] is False
    assert "rollback_user_origins" not in saved_meta
    assert saved_meta["user_origins"]["complete"] is True and len(saved_meta["user_origins"]["digests"]) == 4
    good = json.loads((h / ".state" / "transcript.last_good.json").read_text(encoding="utf-8"))["items"]
    assert good == final_items


# ---- T19: conversion across providers and live switch_api --------------------------------------------------------- #
def build_checkpointed(root: Path, provider: str, monkeypatch):
    srv = SERVERS[provider]([reply(provider, "assistant one"),
                             tool_call(provider, "checkpoint", summary="conversion summary",
                                       keep_recent_turns=0),
                             reply(provider, "after checkpoint")])
    try:
        h, agent = start_session(root, provider, srv, monkeypatch)
        assert agent.submit("first human")[0] == "replied"
        assert agent.submit("second human")[0] == "replied"
        items = read_transcript(h)
        assert checkpoint_receipts(provider, items)[0][1]["status"] == "ok"
        return items
    finally:
        srv.close()


def test_t19_provider_conversion_of_checkpointed_transcript_is_valid(tmp_path, monkeypatch):
    sources = {provider: build_checkpointed(tmp_path / f"src-{provider}", provider, monkeypatch)
               for provider in PROVIDER_LIST}
    for src in PROVIDER_LIST:
        for dst in PROVIDER_LIST:
            converted = providers.convert(copy.deepcopy(sources[src]), src, dst)
            assert converted is not None
            assert_paired(dst, converted)
            payload = json.dumps(converted, ensure_ascii=False)
            assert "first human" in payload and "second human" in payload
            assert PREFIX in payload
            assert "checkpoint" in payload
            _, receipt = checkpoint_receipts(dst, converted)[0]
            assert receipt["status"] == "ok"


def test_t19_live_switch_api_keeps_checkpoint_pairs_and_originals(tmp_path, monkeypatch):
    monkeypatch.setenv("FH_CHECKPOINT_KEY", "test-key")
    responses = FakeResponses([[say("assistant one")],
                               [responses_checkpoint_call("switch summary")],
                               [say("after checkpoint")]])
    chat = FakeChat([{"content": "after switch"}, {"content": "after edit"}])
    try:
        h, agent = start_session(tmp_path / "s", RESPONSES, responses, monkeypatch)
        assert agent.submit("first human")[0] == "replied"
        assert agent.submit("second human")[0] == "replied"
        agent.switch_api("local-chat", CHAT, api_base=chat.url,
                         api_key_env="FH_CHECKPOINT_KEY", auth="api_key")
        assert agent.provider.name == CHAT
        converted = read_transcript(h)
        assert_paired(CHAT, converted)
        assert checkpoint_receipts(CHAT, converted)[0][1]["status"] == "ok"
        assert agent.submit("after switch") == ("replied", "after switch")
        first_payload = json.dumps(chat.requests[0]["messages"], ensure_ascii=False)
        assert "first human" in first_payload and "second human" in first_payload
        assert "checkpoint" in first_payload

        def bump(items):
            for item in items:
                if item.get("role") == "assistant" and item.get("content"):
                    item["content"] += "!"
                    return
            raise AssertionError("no assistant text")

        edit_transcript(h, bump)
        agent.load_transcript_if_edited(when="between turns")
        assert agent.submit("after edit") == ("replied", "after edit")
        second_payload = json.dumps(chat.requests[1]["messages"], ensure_ascii=False)
        assert "first human" in second_payload and "second human" in second_payload
        notes = request_notes(chat.requests[1], CHAT)
        assert not any("WARNING" in note or "missing or changed" in note for note in notes)
        saved_meta = meta(h)
        assert saved_meta["user_origins"]["complete"] is True
        assert len(saved_meta["user_origins"]["digests"]) == 4
        assert_paired(CHAT, read_transcript(h))
    finally:
        responses.close()
        chat.close()


# ---- T20: output seams for success, error and noop ----------------------------------------------------------------- #
def test_t20_output_seams_pair_and_report_checkpoint_results(tmp_path, monkeypatch):
    success = FakeResponses([
        [say("assistant one")],
        [responses_checkpoint_call("CHECKPOINT_SUCCESS_MARKER")],
        [say("after checkpoint")],
        [call("checkpoint", 1, summary="")],
        [say("after error")],
    ])
    noop = FakeResponses([[responses_checkpoint_call("CHECKPOINT_NOOP_MARKER")], [say("after noop")]])
    try:
        h, agent = start_session(tmp_path / "success-error", RESPONSES, success, monkeypatch)
        assert agent.submit("first")[0] == "replied"
        assert agent.submit("second") == ("replied", "after checkpoint")
        assert agent.submit("third") == ("replied", "after error")
        h2, agent2 = start_session(tmp_path / "noop", RESPONSES, noop, monkeypatch)
        assert agent2.submit("only") == ("replied", "after noop")
    finally:
        success.close()
        noop.close()

    expected = {h: [("ok", True), ("error", False)], h2: [("noop", True)]}
    for directory, statuses in expected.items():
        journal = [record for record in journal_records(directory)
                   if record.get("tool") == "checkpoint"
                   and record.get("kind") in ("tool_result", "tool_error")]
        assert [(record["status"], record["ok"]) for record in journal] == statuses
        entries = list(export.timeline(directory))
        checkpoint_entries = [entry for entry in entries if entry["kind"] == "checkpoint"]
        assert len(checkpoint_entries) == len(statuses)
        for entry, (status, ok) in zip(checkpoint_entries, statuses):
            assert entry["result"] is not None
            assert entry["result"]["status"] == status and entry["result"]["ok"] is ok
            assert entry["active"] is False and entry["stopped"] is False
            assert "CHECKPOINT_" not in json.dumps(entry["args"], ensure_ascii=False)
        page = export.export_html(directory)
        markdown = session.export_markdown(directory)
        history = control.history(directory)
        tool_entries = [entry for entry in history if entry.get("type") == "tool"
                        and entry.get("name") == "checkpoint"]
        assert len(tool_entries) == len(statuses)
        for entry, (status, ok) in zip(tool_entries, statuses):
            assert entry["done"] is True
            assert entry["status"] == status and entry["ok"] is ok
            assert entry["output"].startswith(PREFIX)
            assert "CHECKPOINT_" not in json.dumps(entry["args"], ensure_ascii=False)
        for record in journal:
            assert html.escape(record["summary"]) in page
            assert record["summary"] in markdown
        assert "checkpoint" in markdown


# ---- probing zones ------------------------------------------------------------------------------------------------- #
def test_probe_interleaved_responses_reasoning_inside_tool_group(tmp_path, monkeypatch):
    reasoning = {"type": "reasoning", "summary": [], "encrypted_content": "enc-inside"}
    group = [call("view_image", 1, path="a"), reasoning,
             {"type": "function_call_output", "call_id": "call_view_image_1", "output": "ok"}]
    pre = [user_item(RESPONSES, "old human message"), say("old assistant"),
           user_item(RESPONSES, "recent human message"), *copy.deepcopy(group)]
    srv = FakeResponses([[responses_checkpoint_call("probe", keep=1)], [say("done")]])
    try:
        h, agent = seeded_session(tmp_path / "s", RESPONSES, srv, monkeypatch, pre, complete=True)
        assert agent.run_turn(interactive=True) == ("replied", "done")
    finally:
        srv.close()
    expected_kept = [pre[0], pre[2], *group]
    final_items = read_transcript(h)
    assert final_items[:len(expected_kept)] == expected_kept
    assert reasoning in expected_kept
    assert_paired(RESPONSES, final_items)
    _, receipt = checkpoint_receipts(RESPONSES, request_items(RESPONSES, srv.requests[1]))[0]
    assert receipt["status"] == "ok" and receipt["compacted_items"] == 1


def test_probe_consecutive_400s_keep_single_rollback_and_single_notice(tmp_path, monkeypatch):
    holder, pre = {}, {}

    def respond_checkpoint(body):
        h = holder["h"]
        pre["items"] = read_transcript(h)
        pre["origins"] = meta(h)["user_origins"]["digests"]
        return [responses_checkpoint_call("probe 400")]

    error = ("error", 400, {"error": {"message": "invalid request"}})
    srv = FakeResponses([[say("assistant one")], respond_checkpoint, error, error, [say("recovered later")]])
    try:
        h, agent = start_session(tmp_path / "s", RESPONSES, srv, monkeypatch)
        holder["h"] = h
        assert agent.submit("first") == ("replied", "assistant one")
        assert agent.submit("second")[0] == "error"
        assert agent.edited_pending is False
        saved_meta = meta(h)
        assert saved_meta["transcript_edit_pending"] is False
        assert "rollback_user_origins" not in saved_meta
        assert saved_meta["user_origins"]["digests"] == pre["origins"]
        assert len(journal_records(h, "transcript_revert")) == 1
        items = read_transcript(h)
        assert items[:len(pre["items"])] == pre["items"]
        assert "checkpoint" not in json.dumps(items, ensure_ascii=False)
        notes = [item_text(item) for item in items[len(pre["items"]):] if item.get("role") == "developer"]
        assert len(notes) == 1 and "400" in notes[0]
        assert agent.submit("third") == ("replied", "recovered later")
    finally:
        srv.close()
    final_items = read_transcript(h)
    texts = all_item_texts(final_items)
    assert sum(text.count(notes[0]) for text in texts) == 1
    assert len(journal_records(h, "transcript_revert")) == 1


# * T21 covers Python 3.12 syntax and runtime import hygiene.
def test_t21_runtime_files_parse_on_python312_and_checkpointtool_imports_only_stdlib():
    runtime = Path(__file__).resolve().parents[1] / "src" / "freehand" / "runtime"
    for name in ("checkpointtool.py", "agent.py", "providers.py"):
        ast.parse((runtime / name).read_text(encoding="utf-8"), filename=name, feature_version=(3, 12))
    tree = ast.parse((runtime / "checkpointtool.py").read_text(encoding="utf-8"))
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                assert node.module is None
                assert [alias.name for alias in node.names] == ["compaction"]
                modules.add("compaction")
            else:
                modules.add(str(node.module).split(".")[0])
    stdlib = set(getattr(sys, "stdlib_module_names", ())) | {"__future__", "json", "typing"}
    assert modules - {"compaction"} <= stdlib
    assert {"json", "typing", "compaction"} <= modules


# ---- T22–T25: MC2 keep_recent_turns group slicing and API diagnostic contracts ------------------------------------- #
def _parallel_group(provider: str, i: int) -> list[dict]:
    cmd_a = json.dumps({"command": f"echo {i}a", "description": "group step"})
    cmd_b = json.dumps({"command": f"echo {i}b", "description": "group step"})
    if provider == RESPONSES:
        return [
            {"type": "reasoning", "id": f"rs_g{i}", "summary": [], "encrypted_content": f"enc-group-{i}"},
            say(f"group-{i}-text"),
            {"type": "function_call", "id": f"fc_{i}a", "call_id": f"call_g{i}a",
             "name": "bash", "arguments": cmd_a},
            {"type": "function_call", "id": f"fc_{i}b", "call_id": f"call_g{i}b",
             "name": "bash", "arguments": cmd_b},
            {"type": "function_call_output", "call_id": f"call_g{i}a", "output": f"out-{i}a"},
            {"type": "function_call_output", "call_id": f"call_g{i}b", "output": f"out-{i}b"},
        ]
    return [
        {"role": "assistant", "content": f"group-{i}-text", "reasoning_content": f"think-group-{i}",
         "tool_calls": [
             {"id": f"call_g{i}a", "type": "function", "function": {"name": "bash", "arguments": cmd_a}},
             {"id": f"call_g{i}b", "type": "function", "function": {"name": "bash", "arguments": cmd_b}},
         ]},
        {"role": "tool", "tool_call_id": f"call_g{i}a", "content": f"out-{i}a"},
        {"role": "tool", "tool_call_id": f"call_g{i}b", "content": f"out-{i}b"},
    ]


def _stale_checkpoint_pair(provider: str, i: int) -> list[dict]:
    args = json.dumps({"action": "add", "title": f"old{i}", "content": "stale"})
    if provider == RESPONSES:
        return [
            call("checkpoint", 50 + i, action="add", title=f"old{i}", content="stale"),
            {"type": "function_call_output", "call_id": f"call_checkpoint_{50 + i}",
             "output": "stale checkpoint receipt"},
        ]
    return [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": f"stale_cp_{i}", "type": "function",
             "function": {"name": "checkpoint", "arguments": args}},
        ]},
        {"role": "tool", "tool_call_id": f"stale_cp_{i}", "content": "stale checkpoint receipt"},
    ]


def _developer_note(provider: str, i: int) -> dict:
    text = f"[harness] seed note {i}"
    if provider == RESPONSES:
        return {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": text}]}
    return {"role": "developer", "content": text}


def _group_items_snapshot(provider: str, items: list[dict]) -> dict:
    group_texts = {f"group-{i}-text" for i in range(12)}
    if provider == RESPONSES:
        return {
            "texts": [item_text(x) for x in items if x.get("type") == "message"
                      and x.get("role") == "assistant" and item_text(x) in group_texts],
            "reasoning": [x.get("encrypted_content") for x in items
                          if x.get("type") == "reasoning"
                          and x.get("encrypted_content") in {f"enc-group-{i}" for i in range(12)}],
            "calls": [x.get("call_id") for x in items
                      if x.get("type") == "function_call" and str(x.get("call_id", "")).startswith("call_g")],
            "outputs": [(x.get("call_id"), x.get("output")) for x in items
                        if x.get("type") == "function_call_output"
                        and str(x.get("call_id", "")).startswith("call_g")],
        }
    replies = [m for m in items if m.get("role") == "assistant" and m.get("content") in group_texts]
    return {
        "texts": [m["content"] for m in replies],
        "reasoning": [m.get("reasoning_content") for m in replies],
        "calls": [tc["id"] for m in replies for tc in (m.get("tool_calls") or [])],
        "outputs": [(m.get("tool_call_id"), m.get("content")) for m in items
                    if m.get("role") == "tool" and str(m.get("tool_call_id", "")).startswith("call_g")],
    }


@pytest.mark.parametrize("provider", PROVIDER_LIST)
@pytest.mark.parametrize("keep", [0, 1, 2])
def test_t22_keep_recent_turns_slices_model_groups_after_early_user(tmp_path, monkeypatch, provider, keep):
    """Two user anchors and 12 substantive groups: keep=N retains N model replies, not everything after a user."""
    pre = [user_item(provider, "anchor human zero")]
    for i in range(12):
        if i == 2:
            # * A second user message early in the run would preserve ten trailing groups under user-turn slicing.
            pre.append(user_item(provider, "anchor human one"))
        pre.extend(_parallel_group(provider, i))
        pre.extend(_stale_checkpoint_pair(provider, i))
        pre.append(_developer_note(provider, i))
    expected_digests = [agent_module.user_digest(item, provider)
                        for item in pre if item.get("role") == "user"]
    assert len(expected_digests) == 2 and len(set(expected_digests)) == 2

    holder: dict = {}

    def compact_now(_body):
        holder["pre_items"] = copy.deepcopy(agent.items)
        return tool_call(provider, "checkpoint", 900, action="compact", keep_recent_turns=keep)

    srv = SERVERS[provider]([compact_now, reply(provider, "sliced")])
    try:
        h, agent = seeded_session(tmp_path / "s", provider, srv, monkeypatch, pre,
                                  complete=True, digests=expected_digests)
        holder["h"] = h
        origins_before = meta(h)["user_origins"]["digests"]
        assert origins_before == expected_digests and len(origins_before) == 2
        assert agent.run_turn(interactive=True) == ("replied", "sliced")
    finally:
        srv.close()

    expected_indices = list(range(12 - keep, 12)) if keep else []
    expected_snapshot = {
        "texts": [f"group-{i}-text" for i in expected_indices],
        "reasoning": [("enc-group-" if provider == RESPONSES else "think-group-") + str(i)
                      for i in expected_indices],
        "calls": [call_id for i in expected_indices for call_id in (f"call_g{i}a", f"call_g{i}b")],
        "outputs": [(f"call_g{i}{suffix}", f"out-{i}{suffix}") for i in expected_indices for suffix in ("a", "b")],
    }
    wire_items = request_items(provider, srv.requests[1])
    final_items = read_transcript(h)
    assert_paired(provider, wire_items)
    assert_paired(provider, final_items)
    assert _group_items_snapshot(provider, wire_items) == expected_snapshot
    assert _group_items_snapshot(provider, final_items) == expected_snapshot

    for text in ("anchor human zero", "anchor human one"):
        assert text in all_item_texts(final_items)
        assert text in all_item_texts(wire_items)
    wire_payload = json.dumps(wire_items, ensure_ascii=False)
    assert "stale checkpoint receipt" not in wire_payload
    assert "seed note" not in wire_payload

    _, receipt = checkpoint_receipts(provider, wire_items)[0]
    assert receipt["status"] == "ok"
    assert receipt["compacted_items"] >= len(holder["pre_items"]) // 2
    saved_origins = meta(h)["user_origins"]["digests"]
    assert saved_origins == expected_digests and len(saved_origins) == 2
    assert meta(h)["user_origins"]["complete"] is True


def _assistant_text(provider: str, text: str) -> dict:
    if provider == RESPONSES:
        return say(text)
    return {"role": "assistant", "content": text}


def _checkpoint_tool_items(provider: str, call_id: str, args: dict, output: str) -> list[dict]:
    if provider == RESPONSES:
        raw = json.dumps(args)
        return [
            {"type": "function_call", "id": f"fc_{call_id}", "call_id": call_id,
             "name": "checkpoint", "arguments": raw},
            {"type": "function_call_output", "call_id": call_id, "output": output},
        ]
    return [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": call_id, "type": "function",
             "function": {"name": "checkpoint", "arguments": json.dumps(args)}},
        ]},
        {"role": "tool", "tool_call_id": call_id, "content": output},
    ]


@pytest.mark.parametrize("provider", PROVIDER_LIST)
def test_t23_repeated_native_compact_keeps_last_group_not_previous_text(tmp_path, monkeypatch, provider):
    """Removing the intervening checkpoint pair makes two kept replies adjacent; hints split them on next compact."""
    add_args = {"action": "add", "title": "old", "content": "body"}
    seed_user = user_item(provider, "solo human")
    expected_digest = agent_module.user_digest(seed_user, provider)
    seed = [
        seed_user,
        _assistant_text(provider, "A text"),
        *_checkpoint_tool_items(provider, "call_old_add_1", add_args, "old add receipt"),
        _assistant_text(provider, "B text"),
    ]
    srv = SERVERS[provider]([
        tool_call(provider, "checkpoint", 1, action="compact", keep_recent_turns=2),
        tool_call(provider, "checkpoint", 2, action="compact", keep_recent_turns=1),
        reply(provider, "repeated done"),
    ])
    try:
        h, agent = seeded_session(tmp_path / "s", provider, srv, monkeypatch, seed,
                                  complete=True, digests=[expected_digest])
        origins = meta(h)["user_origins"]["digests"]
        assert origins == [expected_digest] and len(origins) == 1
        assert agent.run_turn(interactive=True) == ("replied", "repeated done")
    finally:
        srv.close()

    after_first = all_item_texts(request_items(provider, srv.requests[1]))
    after_second = all_item_texts(request_items(provider, srv.requests[2]))
    assert "A text" in after_first and "B text" in after_first
    assert "old add receipt" not in json.dumps(srv.requests[1], ensure_ascii=False)
    assert "B text" in after_second and "A text" not in after_second
    assert "solo human" in after_second
    final_items = read_transcript(h)
    assert_paired(provider, final_items)
    assert "A text" not in all_item_texts(final_items) and "B text" in all_item_texts(final_items)
    saved_origins = meta(h)["user_origins"]["digests"]
    assert saved_origins == origins == [expected_digest] and len(saved_origins) == 1


def _blocks_on_disk(h: Path) -> list[dict]:
    path = h / "checkpoints.json"
    if not path.is_file():
        return []
    return json.loads(path.read_text(encoding="utf-8")).get("blocks", [])


@pytest.mark.parametrize("provider", PROVIDER_LIST)
def test_t24_checkpoint_block_card_confusion_and_add_id_recover_via_submit(tmp_path, monkeypatch, provider):
    """Real tool responses reject block IDs in drop_cards, card IDs in drop, and id on add, with safe retries."""
    state: dict = {}
    seed = [user_item(provider, "human seed"), _assistant_text(provider, "seed anchor reply")]

    def step_add_with_id(_body):
        return tool_call(provider, "checkpoint", 1, action="add", id="b1111111111", title="Plan", content="alpha")

    def check_add_error(body):
        _, receipt = checkpoint_receipts(provider, request_items(provider, body))[-1]
        assert receipt["status"] == "error" and receipt["compacted_items"] == 0
        assert "id" in receipt["error"] and "update" in receipt["error"]
        assert _blocks_on_disk(state["h"]) == []
        return tool_call(provider, "checkpoint", 2, action="add", title="Plan", content="alpha")

    def check_retry_and_pass_block_to_drop_cards(body):
        _, receipt = checkpoint_receipts(provider, request_items(provider, body))[-1]
        assert receipt["status"] == "ok" and receipt["action"] == "add"
        block_id = receipt["id"]
        assert block_id.startswith("b") and len(block_id) == 11 and block_id != "b1111111111"
        state["block_id"] = block_id
        assert [b["id"] for b in _blocks_on_disk(state["h"])] == [block_id]
        return tool_call(provider, "checkpoint", 3, action="compact", drop_cards=[block_id])

    def check_drop_cards_block_error(body):
        items = request_items(provider, body)
        _, receipt = checkpoint_receipts(provider, items)[-1]
        error = receipt["error"]
        assert receipt["status"] == "error" and receipt["compacted_items"] == 0
        assert 'action="drop"' in error and "block" in error.lower()
        assert _blocks_on_disk(state["h"])[0]["id"] == state["block_id"]
        assert "seed anchor reply" in all_item_texts(items)
        return tool_call(provider, "checkpoint", 4, action="drop", id="c0123456789")

    def check_card_id_in_block_drop(body):
        _, receipt = checkpoint_receipts(provider, request_items(provider, body))[-1]
        assert receipt["status"] == "error" and receipt["compacted_items"] == 0
        assert "block" in receipt["error"].lower() and "compact" in receipt["error"]
        assert len(_blocks_on_disk(state["h"])) == 1
        return tool_call(provider, "checkpoint", 5, action="compact", drop_cards=["c0123456789"])

    def check_unknown_card_error(body):
        items = request_items(provider, body)
        _, receipt = checkpoint_receipts(provider, items)[-1]
        assert receipt["status"] == "error" and receipt["compacted_items"] == 0
        assert "card" in receipt["error"].lower()
        assert "seed anchor reply" in all_item_texts(items)
        return tool_call(provider, "checkpoint", 6, action="drop", id=state["block_id"])

    def check_block_drop_then_finish(body):
        _, receipt = checkpoint_receipts(provider, request_items(provider, body))[-1]
        assert receipt["status"] == "ok" and receipt["action"] == "drop" and receipt["id"] == state["block_id"]
        assert _blocks_on_disk(state["h"]) == []
        return reply(provider, "checkpoint contract ok")

    script = [step_add_with_id, check_add_error, check_retry_and_pass_block_to_drop_cards,
              check_drop_cards_block_error, check_card_id_in_block_drop, check_unknown_card_error,
              check_block_drop_then_finish]
    srv = SERVERS[provider](script)
    try:
        h, agent = seeded_session(tmp_path / "s", provider, srv, monkeypatch, seed, complete=True)
        state["h"] = h
        assert agent.run_turn(interactive=True) == ("replied", "checkpoint contract ok")
    finally:
        srv.close()

    final_items = read_transcript(h)
    assert_paired(provider, final_items)
    assert "seed anchor reply" in all_item_texts(final_items)
    assert _blocks_on_disk(h) == []

    schema = checkpointtool.tool_spec()["parameters"]
    assert schema["additionalProperties"] is False
    assert "drop_blocks" not in schema["properties"]
    with pytest.raises(ValueError):
        checkpointtool.validate_arguments({"action": "compact", "drop_blocks": ["b1234567890"]})


@pytest.mark.parametrize("provider", PROVIDER_LIST)
@pytest.mark.parametrize("order", ["bash_first", "bash_last", "two_adds", "add_then_compact"])
def test_t25_mixed_checkpoint_rejects_all_side_effects_and_solo_retry_works(tmp_path, monkeypatch, provider, order):
    """bash+checkpoint in either order or multiple checkpoints run nothing and pair errors before solo retry."""
    holder: dict = {}
    add_one = ("checkpoint", {"action": "add", "title": "M1", "content": "one"})
    add_two = ("checkpoint", {"action": "add", "title": "M2", "content": "two"})

    def mixed_response(_body):
        bash = (holder["cmd"], {"command": "echo touched > solo_side_effect.txt", "description": "write marker"})
        if order == "bash_first":
            pair = (bash, add_one)
        elif order == "bash_last":
            pair = (add_one, bash)
        elif order == "two_adds":
            pair = (add_one, add_two)
        else:
            pair = (add_one, ("checkpoint", {"action": "compact"}))
        return multi_call(provider, *pair)

    def verify_nothing_ran(body):
        h = holder["h"]
        items = read_transcript(h)
        assert_paired(provider, items)
        wire_items = request_items(provider, body)
        assert_paired(provider, wire_items)
        assert not (Path(holder["agent"].cfg["workdir"]) / "solo_side_effect.txt").exists()
        assert _blocks_on_disk(h) == []
        receipts = checkpoint_receipts(provider, wire_items)
        assert receipts and all(r["status"] == "error" for _, r in receipts)
        if order in ("bash_first", "bash_last"):
            errors = [r for r in journal_records(h, "tool_error") if r.get("tool") == holder["cmd"]]
            assert errors
            results = tool_result_map(provider, wire_items)
            non_checkpoint_results = [v for k, v in results.items()
                                      if k not in {cid for cid, _ in checkpoint_calls_in_items(provider, wire_items)}]
            assert non_checkpoint_results and all(isinstance(v, str) and v for v in non_checkpoint_results)
        return tool_call(provider, "checkpoint", 70, action="add", title="Solo", content="works")

    def verify_solo_retry(body):
        _, receipt = checkpoint_receipts(provider, request_items(provider, body))[-1]
        assert receipt["status"] == "ok" and receipt["action"] == "add"
        assert [b["title"] for b in _blocks_on_disk(holder["h"])] == ["Solo"]
        return reply(provider, "mixed retry ok")

    srv = SERVERS[provider]([mixed_response, verify_nothing_ran, verify_solo_retry])
    try:
        root = tmp_path / "s"
        h, agent = start_session(root, provider, srv, monkeypatch)
        holder.update(h=h, cmd=agent.command_tool, agent=agent)
        assert agent.submit("go") == ("replied", "mixed retry ok")
        assert_paired(provider, read_transcript(h))
        assert not (Path(agent.cfg["workdir"]) / "solo_side_effect.txt").exists()
        assert [b["title"] for b in _blocks_on_disk(h)] == ["Solo"]
    finally:
        srv.close()
