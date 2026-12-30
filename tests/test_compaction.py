"""Opt-in summaries use only scripted APIs, and never rewrite the retained native suffix."""
from __future__ import annotations

import ast
import base64
import copy
import hashlib
import json
import re
import shlex
import socket
import sys
from pathlib import Path

import pytest

from edit_helpers import (decoded_image_bytes, expected_webp, image_blocks, image_data_url, journal_records,
                          make_png, request_notes, user_item, write_transcript)
from fakes import FakeResponses, call, load_runtime, make_session, say, transcript
from fake_providers import FakeChat
from freehand import session
from freehand.runtime import attachments, cliff, compaction as c, providers, repetition as rep
from freehand.runtime import user_origins
from freehand.runtime.agent import Agent
from freehand.sessions import history_cut
from r5b_helpers import configure_fixed_summarizer
from r5b_history_helpers import replay_items


def user(text):
    return {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}


def history(provider="openai-responses"):
    items = [user("old user request\n" + "x" * 12000), say("old progress\n" + "y" * 6000),
             user("recent request\n" + "z" * 1200)]
    return providers.convert(items, providers.RESPONSES, provider)


def agent(tmp_path, url="http://127.0.0.1:1", provider=providers.RESPONSES, **config):
    opts = {"enabled": True, "threshold_tokens": 2000, "keep_recent_tokens": 200}
    opts.update(config.pop("compaction", {}))
    h = make_session(tmp_path, url, provider=provider, compaction=opts, **config)
    mod = load_runtime(h)
    a = mod.Agent(h)
    a.load_config()
    a.provider = mod._providers.get(provider)
    a.load_prompt()
    a.items = history(provider)
    a.save_transcript()
    a.save_meta()
    return a, mod


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT])
def test_summary_and_continuation_use_current_provider_and_preserve_tail(tmp_path, provider):
    server = {providers.RESPONSES: lambda: FakeResponses([[say("checkpoint")], [say("finished")]]),
              providers.CHAT: lambda: FakeChat([{"content": "checkpoint"}, {"content": "finished"}])}[provider]()
    try:
        a, _ = agent(tmp_path, server.url, provider, reasoning_effort="low")
        events = []
        a.observer = lambda kind, data: events.append((kind, data))
        original = copy.deepcopy(a.items)
        status, reply = a.run_turn(interactive=True)
        assert (status, reply) == ("replied", "finished")
        assert len(server.requests) == 2
        assert not server.requests[0].get("tools")
        assert server.requests[1]["tools"]
        assert server.requests[0]["model"] == server.requests[1]["model"]
        assert a.items[1] == original[-1]
        assert c.text(a.items[0]["content"]) == c.PREFIX + "checkpoint" + c.SUFFIX
        archives = list(a.out_dir.glob("compaction-*.json"))
        assert len(archives) == 1
        assert json.loads(archives[0].read_text())["items"] == original
        assert a.meta["model_calls"] == 2
        assert a.meta["input_tokens"] >= 2000
        assert [x for x in events if x[0] == "compaction"]
        streamed = str([x for x in events if x[0] == "stream"])
        assert "checkpoint" not in streamed
        assert "finished" in streamed
        assert c.context_tokens(a) >= a.meta["last_context_tokens"]
        records = [json.loads(line) for line in (a.log_dir / "journal.jsonl").read_text().splitlines()]
        assert len([r for r in records if r.get("purpose") == "compaction"]) == 1
    finally:
        server.close()


def test_disabled_keeps_existing_behavior(tmp_path):
    server = FakeResponses([[say("normal reply")]])
    try:
        a, _ = agent(tmp_path, server.url, compaction={"enabled": False})
        before = copy.deepcopy(a.items)
        expected = a.provider.body(a, False)["input"]
        assert a.run_turn(interactive=True) == ("replied", "normal reply")
        assert len(server.requests) == 1
        assert server.requests[0]["input"] == expected
        assert a.items[:len(before)] == before
        assert not list(a.out_dir.glob("compaction-*.json"))
        assert "compaction_usage" not in a.meta
    finally:
        server.close()


def test_defaults_and_thresholds():
    assert c.settings({})["enabled"] is False
    cfg = {"context_window": 200000, "compaction": {"enabled": True}}
    assert c.threshold(cfg, c.settings(cfg)) == 183616
    cfg["compaction"].update(threshold_tokens=100000, model_overrides={
        "openai-chat/my-model": {"threshold_tokens": 80000, "keep_recent_tokens": 12000}})
    assert c.threshold(cfg, c.settings(cfg)) == 100000
    cfg.update(provider=providers.CHAT, model="my-model")
    assert c.threshold(cfg, c.settings(cfg)) == 80000
    assert c.settings(cfg)["keep_recent_tokens"] == 12000
    assert c.threshold({}, c.settings({})) is None
    assert c.threshold({}, c.settings({"compaction": {"threshold_tokens": 1000}})) == 1000


@pytest.mark.parametrize("value", [True, [], {"enabled": "true"}, {"threshold_tokens": 0},
                                  {"keep_recent_tokens": -1}, {"reserve_tokens": True},
                                  {"threshold_tokens": 1.5}, {"threshold_tokens": 2**53},
                                  {"model_overrides": []}, {"model_overrides": {"bad": {}}},
                                  {"model_overrides": {"p/m": {"enabled": False}}}, {"typo": 1}])
def test_invalid_settings(value):
    with pytest.raises(ValueError):
        c.validate(value)


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT])
def test_split_keeps_tool_pairs_and_native_reasoning(provider):
    items = [user("earlier task"), say("earlier answer"), user("current task"),
             {"type": "reasoning", "summary": [{"type": "summary_text", "text": "private thought"}],
              "encrypted_content": "do not summarize"}, call("bash", 1, command="cat file"),
             {"type": "function_call_output", "call_id": "call_bash_1", "output": "a" * 12000},
             {"type": "reasoning", "summary": [], "encrypted_content": "recent thought"},
             call("bash", 2, command="echo next"),
             {"type": "function_call_output", "call_id": "call_bash_2", "output": "b" * 1200}]
    native = providers.convert(items, providers.RESPONSES, provider)
    result = c.prepare(native, 200)
    assert result and result["prefix"]
    assert "current task" in c.serialize(result["prefix"], providers.get(provider))
    assert "earlier task" in c.serialize(result["history"], providers.get(provider))
    kept = c.serialize(result["kept"], providers.get(provider))
    assert "echo next" in kept and "b" * 1200 in kept
    assert not providers.get(provider).open_calls(result["kept"])
    assert result["kept"] == native[result["cut"]:]
    summary_input = c.serialize(native, providers.get(provider))
    assert "do not summarize" not in summary_input and "private thought" not in summary_input
    assert "a" * 2000 in summary_input and "a" * 2001 not in summary_input
    assert "truncated" in summary_input


def test_split_and_rolling_summary(tmp_path):
    srv = FakeResponses([[say("updated history")], [say("task checkpoint")]])
    try:
        a, _ = agent(tmp_path, srv.url)
        a.items = [user(c.PREFIX + "previous checkpoint" + c.SUFFIX), user("old request"),
                   say("old answer"), user("current request"), call("bash", 1, command="cat log"),
                   {"type": "function_call_output", "call_id": "call_bash_1", "output": "a" * 14000},
                   call("bash", 2, command="tail log"),
                   {"type": "function_call_output", "call_id": "call_bash_2", "output": "b" * 1200}]
        a.save_transcript()
        assert a.compact_context()
        assert len(srv.requests) == 2
        assert "previous checkpoint" in str(srv.requests[0]["input"])
        assert "current request" in str(srv.requests[1]["input"])
        assert "updated history" in c.text(a.items[0]["content"])
        assert "task checkpoint" in c.text(a.items[0]["content"])
    finally:
        srv.close()


@pytest.mark.parametrize("bad", ["empty", "incomplete", "refusal", "tool", "large", "error", "cancel"])
def test_failed_summary_keeps_original_context_and_settings(tmp_path, bad):
    a, mod = agent(tmp_path)
    original = copy.deepcopy(a.items)
    original_cfg, original_prompt = a.cfg, a.prompt
    a.meta["last_context_tokens"] = 5000
    a.request_ends = [1, 2]
    def respond():
        if bad == "cancel":
            raise mod.Cancelled()
        if bad == "error":
            raise mod.ModelError(400, "summary request failed")
        output = [call("bash", 9, command="false")] if bad == "tool" else [say(
            "" if bad == "empty" else "z" * 30000 if bad == "large" else "checkpoint")]
        return {"status": "incomplete" if bad == "incomplete" else "completed", "output": output,
                "refusal": {"type": "refusal"} if bad == "refusal" else None,
                "usage": {"input_tokens": 100, "output_tokens": 20}}
    a.call_model = respond
    if bad == "cancel":
        with pytest.raises(mod.Cancelled):
            a.compact_context()
    else:
        assert not a.compact_context()
    assert a.items == original and transcript(a.h) == original
    assert a.cfg is original_cfg and a.prompt == original_prompt
    assert a.meta["last_context_tokens"] == 5000
    assert a.request_ends == [1, 2]
    assert not a._compacting
    assert not list(a.out_dir.glob("compaction-*.json"))


def test_usage_checkpoint_rejects_edits_and_model_switches(tmp_path):
    a, _ = agent(tmp_path)
    checkpoint = {**c.usage_checkpoint(a), "tokens": 12345}
    a.meta["compaction_usage"] = checkpoint
    a.items.append(user("new request"))
    assert c.context_tokens(a) == 12345 + c.estimate(a.items[-1])
    a.items[0]["content"][0]["text"] = "edited"
    assert c.context_tokens(a) < 12345
    a.items = history()
    assert c.context_tokens(a) == 12345
    a.cfg["model"] = "other"
    assert c.context_tokens(a) < 12345


def test_concurrent_transcript_edit_wins(tmp_path):
    a, _ = agent(tmp_path)
    changed = [user("edit while the summary request runs")]
    def respond():
        (a.h / "transcript.json").write_text(json.dumps({"items": changed}))
        return {"status": "completed", "output": [say("checkpoint")]}
    a.call_model = respond
    assert not a.compact_context()
    assert a.items == changed and transcript(a.h) == changed
    assert not list(a.out_dir.glob("compaction-*.json"))


def test_runtime_stays_python312_compatible():
    for name in ("agent.py", "compaction.py"):
        path = Path(__file__).parents[1] / "src" / "freehand" / "runtime" / name
        ast.parse(path.read_text(), feature_version=(3, 12))


@pytest.mark.parametrize("error", ["maximum context length exceeded", "prompt is too long",
                                  "input token count exceeds the maximum", "exceeds the available context size"])
def test_overflow_summarizes_once_then_retries(tmp_path, error):
    a, mod = agent(tmp_path, compaction={"threshold_tokens": 500000})
    seen = []
    def respond():
        seen.append(a._compacting)
        if len(seen) == 1:
            raise mod.ModelError(400, error)
        return {"status": "completed", "output": [say("checkpoint" if a._compacting else "finished")],
                "usage": {"input_tokens": 100, "output_tokens": 20}}
    a.call_model = respond
    assert a.run_turn(interactive=True) == ("replied", "finished")
    assert seen == [False, True, False]


def test_overflow_recovery_is_bounded_even_when_new_context_is_still_too_large(tmp_path):
    a, mod = agent(tmp_path, compaction={"threshold_tokens": 500000})
    seen = []
    def respond():
        seen.append(a._compacting)
        if not a._compacting:
            raise mod.ModelError(400, "prompt is too long")
        return {"status": "completed", "output": [say("checkpoint")]}
    a.call_model = respond
    assert a.run_turn(interactive=True)[0] == "context_full"
    assert seen == [False, True, False]
    assert c.text(a.items[0]["content"]).startswith(c.PREFIX)


def test_no_summary_for_rate_limit_or_unsplittable_history(tmp_path):
    a, mod = agent(tmp_path, compaction={"threshold_tokens": 500000})
    assert not c.overflow(mod.ModelError(429, "rate limit: input token count exceeds the maximum"))
    assert c.prepare([user("x" * 10000)], 200) is None
    unfinished = [user("old"), call("bash", 1, command="long task")]
    assert c.prepare(unfinished, 0) is None
    a.cfg["compaction"]["enabled"] = False
    a.items = [user("x" * 10000)]
    def respond():
        assert not a._compacting
        raise mod.ModelError(400, "prompt is too long")
    a.call_model = respond
    assert a.run_turn(interactive=True)[0] == "context_full"
    assert not list(a.out_dir.glob("compaction-*.json"))


def test_exact_threshold_does_not_trigger_and_config_survives_restart(tmp_path):
    a, mod = agent(tmp_path)
    a.cfg["compaction"]["threshold_tokens"] = c.context_tokens(a)
    assert not a.compact_context()
    a.meta["compaction_usage"] = {**c.usage_checkpoint(a), "tokens": 7777}
    a.save_meta()
    resumed = mod.Agent(a.h)
    assert resumed.start()
    assert c.context_tokens(resumed) == 7777


def test_queued_user_text_is_not_consumed_by_summary(tmp_path):
    a, _ = agent(tmp_path)
    def respond():
        assert a._summary_request.cfg["mid_turn_steering"] == "off"
        assert not a._summary_request.tools
        a.queue_message("a follow-up while summarizing")
        return {"status": "completed", "output": [say("checkpoint")]}
    a.call_model = respond
    assert a.compact_context()
    assert a.take_inbox() == ["a follow-up while summarizing"]


def test_summary_cost_can_stop_the_main_request(tmp_path):
    server = FakeResponses([[say("checkpoint")]])
    try:
        a, _ = agent(tmp_path, server.url, max_cost_usd=0.00001)
        assert a.run_turn(interactive=True)[0] == "stopped_max_cost"
        assert len(server.requests) == 1 and a.meta["model_calls"] == 1
    finally:
        server.close()


def test_summary_request_isolated_from_live_context_but_cancel_reaches_transport(tmp_path):
    a, _ = agent(tmp_path)
    original, original_cfg, original_prompt = a.items, a.cfg, a.prompt
    def respond():
        req = a._summary_request
        assert a.items is original and a.cfg is original_cfg and a.prompt == original_prompt
        assert req.items != original and req.prompt == c.SYSTEM and req.tools == []
        sentinel = object()
        req._resp = sentinel
        assert a._resp is sentinel
        req._resp = None
        req.request_ends.append(1)
        assert a.request_ends == []
        return {"status": "completed", "output": [say("checkpoint")]}
    a.call_model = respond
    assert a.compact_context()
    assert a._summary_request is None


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT])
def test_parallel_tool_calls_cannot_be_cut_between_results(provider):
    native = providers.convert([user("old user " + "x" * 12000), say("old answer"), user("new task"),
                                call("bash", 1, command="first"), call("bash", 2, command="second"),
                                {"type": "function_call_output", "call_id": "call_bash_1", "output": "a" * 4000},
                                {"type": "function_call_output", "call_id": "call_bash_2", "output": "b" * 1200}],
                               providers.RESPONSES, provider)
    result = c.prepare(native, 200)
    assert result is not None
    retained = c.serialize(result["kept"], providers.get(provider))
    assert "first" in retained and "second" in retained
    assert "a" * 2000 in retained and "b" * 1200 in retained
    assert not providers.get(provider).open_calls(result["kept"])


def test_compaction_notifications_survive_history_and_html_export(tmp_path):
    from freehand import control, export, textutil
    server = FakeResponses([[say("checkpoint")], [say("finished")]])
    try:
        a, _ = agent(tmp_path, server.url)
        assert a.run_turn(interactive=True)[0] == "replied"
        messages = control.history(a.h)
        event = next(e for e in messages if e.get("type") == "compaction")
        assert "Context compacted:" in event["note"] and "archived" in event["note"]
        assert "Context compacted:" in export.export_html(a.h)
        assert textutil.compaction_note({"error": "summary failed"}) == "Context compaction skipped: summary failed"
    finally:
        server.close()


def test_headless_events_and_main_request_baseline_follow_compaction(tmp_path):
    import io
    from freehand.headless import JsonEvents
    server = FakeResponses([[say("checkpoint")], [say("finished")]])
    try:
        a, _ = agent(tmp_path, server.url)
        output = io.StringIO()
        observer = JsonEvents(output)
        starts = []
        def observe(kind, data):
            observer(kind, data)
            if kind == "model_call":
                starts.append(copy.deepcopy(a.items))
        a.observer = observe
        assert a.run_turn(interactive=True)[0] == "replied"
        events = [json.loads(line) for line in output.getvalue().splitlines()]
        kinds = [e["type"] for e in events]
        assert kinds.index("compaction_start") < kinds.index("compaction") < kinds.index("model_call")
        assert len(starts) == 1 and c.text(starts[0][0]["content"]).startswith(c.PREFIX)
        assert "checkpoint" not in str([e for e in events if e["type"] in ("text", "reasoning")])
    finally:
        server.close()


def summarizing(a):
    seen = []
    def respond():
        seen.append(a._compacting)
        return {"status": "completed", "output": [say("checkpoint" if a._compacting else "finished")],
                "usage": {"input_tokens": 100, "output_tokens": 20}}
    a.call_model = respond
    return seen


def test_with_summaries_off_a_fallback_waits_for_the_window_edge(tmp_path):
    # A start point chosen for opted-in compaction does not apply to the fallback.
    a, _ = agent(tmp_path, compaction={"enabled": False, "threshold_tokens": 1000, "reserve_tokens": 1000})
    seen = summarizing(a)
    before = c.context_tokens(a)
    a.cfg["context_window"] = before + 1000
    assert not a.compact_context() and seen == []
    a.cfg["context_window"] = before + 999
    assert a.compact_context() and seen == [True]
    assert c.text(a.items[0]["content"]).startswith(c.PREFIX)
    event = [e for e in map(json.loads, (a.log_dir / "journal.jsonl").read_text().splitlines())
             if e["kind"] == "compaction"][-1]
    assert event["reason"] == "fallback" and event["fallback"] is True
    from freehand import textutil
    assert textutil.compaction_note(event).startswith("Context nearly full, compacted as a fallback: ")


def test_fallback_needs_a_known_window_before_the_overflow(tmp_path):
    a, _ = agent(tmp_path, compaction={"enabled": False, "threshold_tokens": 1000})
    seen = summarizing(a)
    a.cfg.pop("context_window", None)
    assert not a.compact_context() and seen == []


def test_fallback_summarizes_once_on_overflow_then_retries(tmp_path):
    a, mod = agent(tmp_path, compaction={"enabled": False})
    seen = []
    def respond():
        seen.append(a._compacting)
        if len(seen) == 1:
            raise mod.ModelError(400, "prompt is too long")
        return {"status": "completed", "output": [say("checkpoint" if a._compacting else "finished")],
                "usage": {"input_tokens": 100, "output_tokens": 20}}
    a.call_model = respond
    assert a.run_turn(interactive=True) == ("replied", "finished")
    assert seen == [False, True, False]


def _r5d_agent(tmp_path: Path, srv, provider=providers.RESPONSES, sub: str = "s", **config):
    compaction = {"enabled": False, "keep_recent_tokens": 400, "reserve_tokens": 16384,
                  **config.pop("compaction", {})}
    checkpoint_tool = {"enabled": True, **config.pop("checkpoint_tool", {})}
    opts = {
        "provider": provider, "model": "fake-model" if provider == providers.RESPONSES else "chat-test-model",
        "auth": "none", "status_line": False, "checkpoint_tool": checkpoint_tool,
        "session_history": {"enabled": True}, "compaction": compaction,
    }
    opts.update(config)
    h = make_session(tmp_path / sub, srv.url, **opts)
    a = Agent(h)
    a.log_to_stderr = False
    a.start()
    return h, a


def _r5d_reply(provider: str, text: str):
    return [say(text)] if provider == providers.RESPONSES else {"content": text}


def _r5d_tool(provider: str, name: str, number: int = 1, **args):
    return [call(name, number, **args)] if provider == providers.RESPONSES else {"tool_calls": [(name, args)]}


def _r5d_part(provider: str, png: bytes) -> dict:
    # * submit() normalizes canonical input_image parts through the active provider's user() builder.
    return {"type": "input_image", "image_url": image_data_url(png)}


def _r5d_wire_shas(request: dict, provider: str) -> list[str]:
    return sorted(hashlib.sha256(b).hexdigest() for b in decoded_image_bytes(image_blocks(request, provider)))


def _r5d_expected_shas(*pngs: bytes) -> list[str]:
    return sorted(hashlib.sha256(expected_webp(p)).hexdigest() for p in pngs)


def _r5d_item_images(item: dict) -> int:
    content = item.get("content")
    if not isinstance(content, list):
        return 0
    return sum(1 for b in content if isinstance(b, dict) and b.get("type") in ("input_image", "image_url", "image"))


def _r5d_is_cliff_request(body: dict) -> bool:
    tools = body.get("tools") or []
    if len(tools) != 1:
        return False
    spec = tools[0].get("function", tools[0])
    return spec.get("name") == "checkpoint" and spec.get("parameters", {}).get("additionalProperties") is False


def _r5d_is_summary_request(body: dict) -> bool:
    return not _r5d_is_cliff_request(body) and not body.get("tools")


def _r5d_receipts(h: Path) -> list[dict]:
    return [r for r in journal_records(h, "tool_result") if r.get("tool") == "checkpoint"]


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT])
@pytest.mark.parametrize("case", [
    "413_empty", "413_ambiguous", "413_body", "413_rate_quota", "400_media", "422_media",
])
def test_r5d_payload_errors_never_compact_or_retry_and_keep_text(tmp_path, provider, case):
    png = make_png(5, 4, b"old-media-payload")
    wire = {
        "413_empty": ("raw", 413, ""),
        "413_ambiguous": ("error", 413, {"error": {"message": "request rejected without detail"}}),
        "413_body": ("error", 413, {"error": {"message": "request body exceeds 20 MB"}}),
        "413_rate_quota": ("error", 413, {"error": {"message": "rate limit: too many requests per minute"}}),
        "400_media": ("error", 400, {"error": {"message": "Image exceeds the maximum allowed size"}}),
        "422_media": ("error", 422, {"error": {"message": "image content exceeds size limit"}}),
    }[case]
    warm = _r5d_reply(provider, "compressible answer " + "q" * 18000)
    images = [ _r5d_part(provider, png) ] if case.endswith("media") else []
    srv = (FakeResponses if provider == providers.RESPONSES else FakeChat)([warm])
    try:
        h, a = _r5d_agent(tmp_path, srv, provider, request_max_retries=4, overload_max_retries=4)
        assert a.submit("old compressible prompt", images=images)[0] == "replied"
        srv.script.append(wire)
        before = transcript(h)
        body_key = "input" if provider == providers.RESPONSES else "messages"
        before_images = len(decoded_image_bytes(image_blocks({body_key: before}, provider)))
        req_before = len(srv.requests)

        status, summary = a.submit("payload boundary prompt")

        assert status == "payload_too_large" and isinstance(summary, str) and summary
        assert len(srv.requests) - req_before == 1
        after = transcript(h)
        assert len(after) >= len(before)
        assert after[:len(before)] == before
        after_images = len(decoded_image_bytes(image_blocks({body_key: after}, provider)))
        assert after_images == before_images
        persisted = json.dumps(after, ensure_ascii=False)
        assert "q" * 18000 in persisted and "payload boundary prompt" in persisted
        assert attachments.OMITTED not in persisted
        assert not journal_records(h, "compaction") and not journal_records(h, "compaction_start")
        assert not journal_records(h, "image_eviction")
        saved_meta = json.loads((h / ".state" / "meta.json").read_text(encoding="utf-8"))
        assert saved_meta["status"] == "payload_too_large" and "model_retry" not in saved_meta
        turn_end = journal_records(h, "turn_end")[-1]
        assert turn_end["status"] == "payload_too_large" and "retry_id" not in turn_end
    finally:
        srv.close()


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT])
@pytest.mark.parametrize("message", [
    "Too many tokens per minute: reduce TPM",
    "Unsupported parameter: context_length is not supported by this endpoint",
])
def test_r5d_quota_and_parameter_mention_do_not_trigger_overflow_compaction(tmp_path, provider, message):
    srv = (FakeResponses if provider == providers.RESPONSES else FakeChat)([_r5d_reply(provider, "seed reply")])
    try:
        h, a = _r5d_agent(tmp_path, srv, provider)
        assert a.submit("seed prompt")[0] == "replied"
        srv.script.append(("error", 400, {"error": {"type": "invalid_request_error", "message": message}}))
        req_before = len(srv.requests)
        before = transcript(h)
        status, _ = a.submit("keep my context intact")
        assert status == "error" and status != "context_full"
        assert len(srv.requests) - req_before == 1
        after = transcript(h)
        assert after[:len(before)] == before
        assert "keep my context intact" in json.dumps(after, ensure_ascii=False)
        assert not journal_records(h, "compaction") and not journal_records(h, "compaction_start")
    finally:
        srv.close()


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT])
@pytest.mark.parametrize("status", [400, 413])
def test_r5d_explicit_context_size_recovers_reactively_without_cliff(tmp_path, provider, status):
    err = {"error": {"code": "context_length_exceeded",
                     "message": "Request size exceeds the maximum context length of 8192 tokens"}}
    srv = (FakeResponses if provider == providers.RESPONSES else FakeChat)([])
    try:
        h, a = _r5d_agent(
            tmp_path, srv, provider, context_window=128_000,
            compaction={"enabled": False, "keep_recent_tokens": 400, "reserve_tokens": 16384},
        )
        # * Non-protected assistant bodies and a padded prompt allow a non-split summary cut.
        for idx, fill in enumerate(("z" * 20000, "q" * 6000, "r" * 6000), 1):
            srv.script.append(_r5d_reply(provider, f"old body {idx} " + fill))
        srv.script.append(_r5d_reply(provider, "warm tail answer"))
        assert a.submit("warm one")[0] == "replied"
        assert a.submit("warm two")[0] == "replied"
        assert a.submit("warm three")[0] == "replied"
        assert a.submit("task four padded " + "u" * 1500)[0] == "replied"
        srv.script.extend([
            ("error", status, err),
            _r5d_reply(provider, "condensed external summary"),
            _r5d_reply(provider, "recovered main answer"),
        ])
        origin_ids_before = {e["msg_id"] for e in a.meta["user_origins"]["entries"]}
        req_before = len(srv.requests)

        result = a.submit("edge question")

        assert result == ("replied", "recovered main answer")
        turn_bodies = srv.requests[req_before:]
        cliffs = sum(_r5d_is_cliff_request(b) for b in turn_bodies)
        summaries = sum(_r5d_is_summary_request(b) for b in turn_bodies)
        mains = len(turn_bodies) - cliffs - summaries
        assert cliffs == 0 and summaries in (1, 2) and mains == 2
        compactions = journal_records(h, "compaction")
        assert len(compactions) == 1 and compactions[0]["reason"] == "overflow"
        origin_ids_after = {e["msg_id"] for e in a.meta["user_origins"]["entries"]}
        assert origin_ids_before <= origin_ids_after and len(origin_ids_after) == len(origin_ids_before) + 1
        assert "task four padded" in json.dumps(transcript(h), ensure_ascii=False)
    finally:
        srv.close()


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT])
def test_r5d_media_413_evicts_only_one_oldest_and_protects_current_turn(tmp_path, provider):
    png_a, png_b = make_png(4, 5, b"old-A"), make_png(6, 7, b"old-B")
    png_c, png_d = make_png(8, 9, b"cur-C"), make_png(10, 11, b"view-D")
    srv = (FakeResponses if provider == providers.RESPONSES else FakeChat)([])
    try:
        h, a = _r5d_agent(tmp_path, srv, provider)
        work = Path(a.cfg["workdir"])
        work.mkdir(parents=True, exist_ok=True)
        (work / "cur.png").write_bytes(png_d)
        srv.script.append(_r5d_reply(provider, "first answered"))
        pair_images = [_r5d_part(provider, png_a), _r5d_part(provider, png_b)]
        assert a.submit("old pictures pair", images=pair_images)[0] == "replied"
        entry_before = copy.deepcopy(a.meta["user_origins"]["entries"][0])
        srv.script.extend([
            _r5d_tool(provider, "view_image", 1, path="cur.png"),
            ("error", 413, {"error": {"message": "image content exceeds size limit"}}),
            _r5d_reply(provider, "saw current images fine"),
        ])
        req_before = len(srv.requests)

        assert a.submit("current new picture", images=[_r5d_part(provider, png_c)]) == (
            "replied", "saw current images fine")

        turn_bodies = srv.requests[req_before:]
        assert len(turn_bodies) == 3 and not any(_r5d_is_summary_request(b) for b in turn_bodies)
        failed_shas = _r5d_wire_shas(turn_bodies[1], provider)
        retry_shas = _r5d_wire_shas(turn_bodies[2], provider)
        assert failed_shas == _r5d_expected_shas(png_a, png_b, png_c, png_d)
        assert retry_shas == _r5d_expected_shas(png_b, png_c, png_d)

        items = json.loads((h / "transcript.json").read_text(encoding="utf-8"))["items"]
        marker = "[image omitted: provider payload size limit]"
        omitted_items = [it for it in items if marker in json.dumps(it)]
        assert marker in json.dumps(items)
        assert len(omitted_items) == 1
        assert "old pictures pair" in json.dumps(omitted_items[0]) and _r5d_item_images(omitted_items[0]) == 1
        entry_after = a.meta["user_origins"]["entries"][0]
        assert entry_after["attachments"] == entry_before["attachments"]
        assert entry_after.get("image_order") == entry_before.get("image_order")
        assert entry_after["images"] == entry_before["images"]
        assert len(a.meta["user_origins"]["entries"]) == 2

        evictions = journal_records(h, "image_eviction")
        assert len(evictions) == 1 and evictions[0]["removed"] == 1
        raw_eviction = json.dumps(evictions[0])
        assert "data:image" not in raw_eviction
        assert base64.b64encode(png_a).decode() not in raw_eviction
        assert not journal_records(h, "compaction")
    finally:
        srv.close()


@pytest.mark.parametrize("case", ["no_old_images", "second_413", "second_overload"])
def test_r5d_media_413_retry_bounds_and_no_old_image_case(tmp_path, case):
    png_a, png_c = make_png(4, 5, b"oldA"), make_png(7, 3, b"curC")
    second = {
        "second_413": ("error", 413, {"error": {"message": "payload rejected again"}}),
        "second_overload": ("error", 503, {"error": {"code": "server_overloaded", "message": "server is overloaded"}},
                            {"Retry-After": "0"}),
    }.get(case)
    script = [
        [say("old ok")],
        ("error", 413, {"error": {"message": "image content exceeds size limit"}}),
    ]
    if second is not None:
        script.append(second)
    else:
        script.append([say("unused")])
    srv = FakeResponses(script)
    try:
        h, a = _r5d_agent(tmp_path, srv, request_max_retries=4, overload_max_retries=4)
        old_images = [] if case == "no_old_images" else [_r5d_part(providers.RESPONSES, png_a)]
        assert a.submit("turn one", images=old_images)[0] == "replied"
        req_before = len(srv.requests)
        status, _ = a.submit("turn two current", images=[_r5d_part(providers.RESPONSES, png_c)])
        expected_reqs = 1 if case == "no_old_images" else 2
        assert len(srv.requests) - req_before == expected_reqs
        evictions = journal_records(h, "image_eviction")
        if case == "no_old_images":
            assert status == "payload_too_large" and not evictions
            assert attachments.OMITTED not in json.dumps(transcript(h))
        elif case == "second_413":
            assert status == "payload_too_large" and len(evictions) == 1
            assert json.dumps(transcript(h)).count(attachments.OMITTED) == 1
            assert "turn two current" in json.dumps(transcript(h))
            # * The media recovery flag must reset after a bounded failure for later ordinary turns.
            srv.script.append([say("later ordinary reply")])
            assert a.submit("later turn") == ("replied", "later ordinary reply")
        else:
            assert status in ("error", "payload_too_large") and len(evictions) == 1
            assert json.dumps(transcript(h)).count(attachments.OMITTED) == 1
            assert "turn two current" in json.dumps(transcript(h))
        assert not journal_records(h, "compaction")
    finally:
        srv.close()


def test_r5d_partial_local_eviction_compact_and_session_history_keep_proofs(tmp_path):
    png_a, png_b = make_png(4, 5, b"A2-local-a"), make_png(5, 6, b"A2-local-b")
    uid_box = {}
    srv = FakeResponses([
        [say("uploaded ok")],
        ("error", 413, {"error": {"message": "image content exceeds size limit"}}),
        [say("evicted one ok")],
        [call("checkpoint", 1, action="compact", summary="compact after partial image omission",
              keep_recent_turns=0)],
        [say("compacted ok")],
        lambda body: [call("session_history", 2, msg_id=uid_box["uid"])],
        [say("history recalled")],
    ])
    try:
        h, a = _r5d_agent(tmp_path, srv)
        assert a.submit("two local pictures", images=[_r5d_part(providers.RESPONSES, png_a),
                                                       _r5d_part(providers.RESPONSES, png_b)])[0] == "replied"
        entry0 = copy.deepcopy(a.meta["user_origins"]["entries"][0])
        uid_box["uid"] = entry0["msg_id"]
        refs = entry0["attachments"]
        assert a.submit("trigger partial eviction") == ("replied", "evicted one ok")
        assert a.submit("compact originals") == ("replied", "compacted ok")

        compacted_items = json.loads((h / "transcript.json").read_text(encoding="utf-8"))["items"]
        user_item = next(it for it in compacted_items if "two local pictures" in json.dumps(it))
        text = c.text(user_item["content"])
        assert attachments.OMITTED in text
        assert attachments.reference(refs[1]) in text and attachments.reference(refs[0]) not in text

        receipts = _r5d_receipts(h)
        assert receipts and receipts[-1]["status"] == "ok"
        assert a.submit("recall original two images") == ("replied", "history recalled")
        recalled = replay_items(providers.RESPONSES, srv.requests[-1])
        assert len(recalled) == 1 and len(recalled[0][1]) == 2
        assert sorted(hashlib.sha256(b).hexdigest() for b in recalled[0][1]) == _r5d_expected_shas(png_a, png_b)
        entry_after = a.meta["user_origins"]["entries"][0]
        assert entry_after["attachments"] == entry0["attachments"]
        assert entry_after.get("image_order") == entry0.get("image_order")
    finally:
        srv.close()


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT])
@pytest.mark.parametrize("keep_recent_turns", [0, 4])
@pytest.mark.parametrize("retry_ok", [True, False])
def test_r5d_mixed_external_local_eviction_and_fold_users(tmp_path, provider, keep_recent_turns, retry_ok):
    url_ext = "https://images.example.invalid/r5d-private-external-slot.png"
    png_local = make_png(6, 4, b"local-mixed-ref")
    summary_srv = FakeChat([{"content": "Folded mixed user summary"}])
    uid_box = {}
    configure_fixed_summarizer(summary_srv, min_chars=20)
    script = [
        _r5d_reply(provider, "mixed uploaded"),
        ("error", 413, {"error": {"message": "image content exceeds size limit"}}),
        _r5d_reply(provider, "mixed retry ok") if retry_ok else
        ("error", 413, {"error": {"message": "media still over limit"}}),
        lambda body: [call("checkpoint", 3, action="compact", fold_users=[uid_box["uid"]],
                          keep_recent_turns=keep_recent_turns)]
        if provider == providers.RESPONSES else
        {"tool_calls": [("checkpoint", {"action": "compact", "fold_users": [uid_box["uid"]],
                                         "keep_recent_turns": keep_recent_turns})]},
        _r5d_reply(provider, "fold completed"),
    ]
    srv = (FakeResponses if provider == providers.RESPONSES else FakeChat)(script)
    try:
        h, a = _r5d_agent(tmp_path, srv, provider)
        ext_part = {"type": "input_image", "image_url": url_ext}
        assert a.submit("mixed images " + "m" * 120, images=[ext_part, _r5d_part(provider, png_local)])[0] == "replied"
        uid_box["uid"] = a.meta["user_origins"]["entries"][0]["msg_id"]
        entry0 = copy.deepcopy(a.meta["user_origins"]["entries"][0])

        status = a.submit("trigger mixed media 413")[0]
        assert status == ("replied" if retry_ok else "payload_too_large")
        assert url_ext not in (h / ".state" / "meta.json").read_text(encoding="utf-8")
        eviction_rows = journal_records(h, "image_eviction")
        assert len(eviction_rows) == 1 and url_ext not in json.dumps(eviction_rows[0])
        assert url_ext not in json.dumps(transcript(h))
        assert json.dumps(transcript(h)).count(attachments.OMITTED) == 1

        assert a.submit("fold mixed original") == ("replied", "fold completed")
        receipts = _r5d_receipts(h)
        fold_receipts = [r for r in receipts if r.get("folded_users")]
        assert len(fold_receipts) == 1 and fold_receipts[0]["status"] == "ok"
        entry_after = a.meta["user_origins"]["entries"][0]
        assert entry_after["image_order"] == entry0["image_order"] and len(entry_after["image_order"]) == 2
        assert entry_after["images"] == entry0["images"]
        saved = json.dumps(transcript(h), ensure_ascii=False)
        assert url_ext not in saved and attachments.OMITTED in saved
        local_ref_text = attachments.reference(entry0["attachments"][0]).strip()
        assert local_ref_text in saved
    finally:
        srv.close()
        summary_srv.close()


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT])
def test_r5d_partial_replay_eviction_cut_requires_anchor_and_receipt(tmp_path, provider):
    png_a, png_b = make_png(4, 5, b"replay-A"), make_png(7, 5, b"replay-B")
    uid_box = {}
    compact_args = {"action": "compact", "summary": "compact original before replay", "keep_recent_turns": 0}
    script = [
        _r5d_reply(provider, "images stored"),
        _r5d_tool(provider, "checkpoint", 1, **compact_args),
        _r5d_reply(provider, "compact done"),
        lambda body: _r5d_tool(provider, "session_history", 2, msg_id=uid_box["uid1"]),
        _r5d_reply(provider, "recall answered"),
        ("error", 413, {"error": {"message": "image content exceeds size limit"}}),
        _r5d_reply(provider, "after replay eviction"),
    ]
    srv = (FakeResponses if provider == providers.RESPONSES else FakeChat)(script)
    try:
        h, a = _r5d_agent(tmp_path, srv, provider)
        assert a.submit("original two replay images", images=[_r5d_part(provider, png_a),
                                                             _r5d_part(provider, png_b)])[0] == "replied"
        uid1 = a.meta["user_origins"]["entries"][0]["msg_id"]
        uid_box["uid1"] = uid1
        assert a.submit("compact before replay")[0] == "replied"
        compacted_orig = next(it for it in a.items if "original two replay images" in json.dumps(it))
        assert _r5d_item_images(compacted_orig) == 0

        assert a.submit("recall original message")[0] == "replied"
        assert a.submit("trigger partial replay eviction") == ("replied", "after replay eviction")

        orig = a.items
        partial = next(it for it in orig if it.get("role") == "user"
                       and "session_history" in json.dumps(it)
                       and attachments.OMITTED in json.dumps(it))
        assert _r5d_item_images(partial) == 1

        users_j = [r for r in journal_records(h, "user")
                   if not r.get("queued") and not r.get("context_only") and not r.get("steered")]
        uid_recall = next(r["msg_id"] for r in users_j if r.get("text") == "recall original message")
        uid_after = next(r["msg_id"] for r in users_j if r.get("text") == "trigger partial replay eviction")
        journal_path = h / "log" / "journal.jsonl"
        raw_before = (h / "transcript.json").read_bytes()
        sessions_dir = session.sessions_dir()
        sessions_before = set(sessions_dir.iterdir()) if sessions_dir.exists() else set()

        def item_pos(items, uid):
            matched, _, _ = user_origins.protected(a.meta["user_origins"], items, provider, journal_path)
            return next(i for i, n in matched.items() if a.meta["user_origins"]["entries"][n]["msg_id"] == uid)

        try:
            # * An anchor without its branch-visible receipt cannot authorize a partial replay cut.
            rest = [it for it in orig if it is not partial]
            target_item = orig[item_pos(orig, uid_recall)]
            pos = next(i for i, it in enumerate(rest) if it is target_item)
            new_items = rest[:pos] + [partial] + rest[pos:]
            cut = pos + 1
            write_transcript(h, new_items)
            with pytest.raises(ValueError):
                session.fork(h, items=new_items[:cut], acquire_lock=False)
            assert (set(sessions_dir.iterdir()) if sessions_dir.exists() else set()) == sessions_before
            users_before_recall = next(i for i, r in enumerate(users_j) if r["msg_id"] == uid_recall)
            with pytest.raises(ValueError):
                history_cut.plan(h, json.loads((h / ".state" / "meta.json").read_text(encoding="utf-8")),
                                 new_items, provider, cut, users_before_recall)

            # * Keeping both the source anchor and receipt on the branch authorizes the replay cut.
            rest = [it for it in orig if it is not partial]
            target_after = orig[item_pos(orig, uid_after)]
            pos_ok = next(i for i, it in enumerate(rest) if it is target_after)
            new_ok = rest[:pos_ok] + [partial] + rest[pos_ok:]
            cut_ok = pos_ok + 1
            write_transcript(h, new_ok)
            branched = session.fork(h, items=new_ok[:cut_ok], acquire_lock=False)
            branch_items = transcript(branched)
            assert len(branch_items) == cut_ok
            assert any(attachments.OMITTED in json.dumps(it) and _r5d_item_images(it) == 1
                       for it in branch_items)
            users_before_after = next(i for i, r in enumerate(users_j) if r["msg_id"] == uid_after)
            plan = history_cut.plan(h, json.loads((h / ".state" / "meta.json").read_text(encoding="utf-8")),
                                    new_ok, provider, cut_ok, users_before_after)
            assert any(attachments.OMITTED in json.dumps(it) for it in plan.items)
        finally:
            (h / "transcript.json").write_bytes(raw_before)
    finally:
        srv.close()


def test_r5d_media_413_preserves_manual_image_bindings(tmp_path):
    png_a, png_b = make_png(4, 5, b"m-old-a"), make_png(5, 6, b"m-old-b")
    png_manual = make_png(6, 4, b"m-manual")
    srv = FakeResponses([
        [say("orig images ok")],
        [say("manual edit accepted")],
        ("error", 413, {"error": {"message": "image content exceeds size limit"}}),
        [say("recovered with manual intact")],
    ])
    try:
        h, a = _r5d_agent(tmp_path, srv)
        assert a.submit("base old images", images=[_r5d_part(providers.RESPONSES, png_a),
                                                   _r5d_part(providers.RESPONSES, png_b)])[0] == "replied"
        items = transcript(h)
        items.append(user_item(providers.RESPONSES, "manual added picture", [png_manual]))
        write_transcript(h, items)
        assert a.load_transcript_if_edited(when="between turns") is True
        assert a.submit("continue after manual edit") == ("replied", "manual edit accepted")
        manual_before = copy.deepcopy(a.meta.get("manual_images", []))
        assert manual_before

        assert a.submit("trigger 413 with manual history") == ("replied", "recovered with manual intact")
        assert json.dumps(transcript(h)).count(attachments.OMITTED) == 1
        manual_after = a.meta.get("manual_images", [])
        assert len(manual_after) == len(manual_before)
        assert {m["sha256"] for m in manual_after} == {m["sha256"] for m in manual_before}
        last_wire_shas = _r5d_wire_shas(srv.requests[-1], providers.RESPONSES)
        # * Only the oldest non-manual attachment is omitted; manual and newer images survive.
        expected_kept = _r5d_expected_shas(png_b, png_manual)
        assert last_wire_shas == expected_kept
        assert not journal_records(h, "compaction")
    finally:
        srv.close()


def _r5d_is_soft_note(text: str) -> bool:
    # * Identify soft reminders by harness role, the checkpoint tool key and other known directives.
    return (text.startswith("[harness]") and "checkpoint" in text
            and text not in (cliff.DIRECTIVE, rep.NUDGE))


def _r5d_soft_notes(request: dict, provider: str) -> list[str]:
    return [n for n in request_notes(request, provider) if _r5d_is_soft_note(n)]


def test_r5d_soft_notice_milestones_no_spam_and_recalculation(tmp_path):
    state = {"in": 240_000}
    def after_compact_main(_body):
        state["compacted"] = True
        return [say("r7 compacted main")]

    script = [
        [say("r1")], [say("r2")], [say("r3")], [say("r4")], [say("r5")], [say("r6")],
        [call("checkpoint", 6, action="compact", summary="compact after notice", keep_recent_turns=0)],
        after_compact_main, [say("r8 after compact")],
    ]

    def usage(body, _k):
        return {"input_tokens": 2000 if state.get("compacted") else state["in"], "output_tokens": 10}

    srv = FakeResponses(script, usage=usage)
    try:
        h, a = _r5d_agent(tmp_path, srv, context_window=1_000_000)
        a.submit("n1")
        a.submit("n2")
        state["in"] = 260_000
        a.submit("n3 below first threshold")
        assert _r5d_soft_notes(srv.requests[-1], providers.RESPONSES) == []

        a.submit("n4 crosses first threshold from baseline")
        assert len(_r5d_soft_notes(srv.requests[-1], providers.RESPONSES)) == 1
        first_meta = dict(a.meta["context_notice"])
        assert first_meta["first"] == 250_000 and first_meta["next"] == 350_000

        state["in"] = 360_000
        a.submit("n5 stays below next milestone without spam")
        assert len(_r5d_soft_notes(srv.requests[-1], providers.RESPONSES)) == 1

        a.submit("n6 jumps past the 350k milestone")
        assert len(_r5d_soft_notes(srv.requests[-1], providers.RESPONSES)) == 2
        assert a.meta["context_notice"]["next"] == 450_000

        assert a.submit("n7 compact now") == ("replied", "r7 compacted main")
        assert c.context_tokens(a) < 250_000
        assert "context_notice" not in a.meta
        assert _r5d_soft_notes(srv.requests[-1], providers.RESPONSES) == []

        assert a.submit("n8 still quiet below first") == ("replied", "r8 after compact")
        assert _r5d_soft_notes(srv.requests[-1], providers.RESPONSES) == []
        assert "context_notice" not in a.meta
    finally:
        srv.close()


@pytest.mark.parametrize("window,jump", [(32_768, 21_000), (65_536, 40_000)])
def test_r5d_cliff_priority_suppresses_soft_notice_on_small_windows(tmp_path, window, jump):
    srv = FakeResponses([
        [say("warm a " + "z" * 12000)], [say("warm b " + "q" * 6000)], [say("warm c")],
        [call("checkpoint", 1, action="compact", summary="mandatory edge summary")],
        [say("main after mandatory cliff")],
    ])
    try:
        h, a = _r5d_agent(tmp_path, srv, context_window=window, compaction={"enabled": False})
        a.submit("warm one")
        a.submit("warm two")
        a.submit("warm three")
        cp = c.usage_checkpoint(a)
        a.meta["compaction_usage"] = {**cp, "tokens": jump}
        req_before = len(srv.requests)

        assert a.submit("jump straight past notice and cliff thresholds") == (
            "replied", "main after mandatory cliff")
        turn_bodies = srv.requests[req_before:]
        cliffs = [b for b in turn_bodies if _r5d_is_cliff_request(b)]
        assert len(cliffs) == 1 and len(turn_bodies) == 2
        assert cliff.DIRECTIVE in json.dumps(cliffs[0], ensure_ascii=False)
        for body in turn_bodies:
            assert not _r5d_soft_notes(body, providers.RESPONSES)
        assert cliff.DIRECTIVE not in json.dumps(srv.requests[-1], ensure_ascii=False)
        saved_txt = (h / "transcript.json").read_text(encoding="utf-8")
        assert cliff.DIRECTIVE not in saved_txt
        assert not _r5d_soft_notes({"input": transcript(h)}, providers.RESPONSES)
    finally:
        srv.close()


@pytest.mark.parametrize("reserve_tokens,expected_notes", [(79_900, 0), (70_000, 1)])
def test_r5d_soft_notice_never_pushes_context_over_cliff_edge(tmp_path, reserve_tokens, expected_notes):
    srv = FakeResponses([[say("r1")], [say("r2")], [say("r3")]],
                        usage=lambda b, k: {"input_tokens": 1000, "output_tokens": 10})
    try:
        h, a = _r5d_agent(tmp_path, srv, context_window=200_000,
                          compaction={"enabled": False, "reserve_tokens": reserve_tokens})
        a.submit("w1")
        a.submit("prompt-fixed-len-AAAAAAAA")
        in2 = srv.requests[1]["input"]
        idx_u = next(i for i, it in enumerate(in2)
                     if "prompt-fixed-len-AAAAAAAA" in json.dumps(it, ensure_ascii=False))
        j = idx_u
        while j < len(in2) and "r2" not in json.dumps(in2[j], ensure_ascii=False):
            j += 1
        added_len = j - idx_u
        cur_pos = next(i for i, it in enumerate(a.items)
                       if it.get("role") == "user" and "prompt-fixed-len-AAAAAAAA" in json.dumps(it))
        added_est = c.estimate_history(a, a.items[cur_pos:cur_pos + added_len])
        budget = cliff.budget(a, c.settings(a.cfg))
        target = budget.threshold - 5 if expected_notes == 0 else budget.threshold - 500
        a.meta["compaction_usage"] = {**c.usage_checkpoint(a), "tokens": target - added_est}

        assert a.submit("prompt-fixed-len-BBBBBBBB") == ("replied", "r3")
        assert len(_r5d_soft_notes(srv.requests[-1], providers.RESPONSES)) == expected_notes
        assert ("context_notice" in a.meta) == bool(expected_notes)
    finally:
        srv.close()


def test_r5d_partial_cut_drops_inherited_context_notice_and_usage_baseline(tmp_path):
    srv = FakeResponses([[say("r1")], [say("r2")], [say("r3")]])
    try:
        h, a = _r5d_agent(tmp_path, srv)
        for i in range(3):
            a.submit(f"cut seed question {i}")
        a.meta["context_notice"] = {"first": 250_000, "next": 350_000}
        a.meta["compaction_usage"] = {**c.usage_checkpoint(a), "tokens": 300_000}
        a.save_meta()
        last_uid = a.meta["user_origins"]["entries"][-1]["msg_id"]
        matched, _, _ = user_origins.protected(a.meta["user_origins"], a.items, a.provider.name,
                                               h / "log" / "journal.jsonl")
        cut = next(i for i, n in matched.items()
                   if a.meta["user_origins"]["entries"][n]["msg_id"] == last_uid)
        branched = session.fork(h, items=a.items[:cut], acquire_lock=False)
        bmeta = json.loads((branched / ".state" / "meta.json").read_text(encoding="utf-8"))
        assert "context_notice" not in bmeta and "compaction_usage" not in bmeta
        src_meta = json.loads((h / ".state" / "meta.json").read_text(encoding="utf-8"))
        assert src_meta.get("context_notice") == {"first": 250_000, "next": 350_000}
    finally:
        srv.close()


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT])
def test_r5d_repetition_three_identical_steps_nudge_and_fifth_stops(tmp_path, provider):
    script = [_r5d_tool(provider, "bash", i, command="echo r5d-stable-output") for i in range(5)]
    script.append(_r5d_reply(provider, "recovered after human strategy"))
    srv = (FakeResponses if provider == providers.RESPONSES else FakeChat)(script)
    try:
        h, a = _r5d_agent(tmp_path, srv, provider, status_line=True, bash_jobs={"enabled": False})
        seen = []
        original_observer = a.observer
        a.observer = lambda kind, data: (seen.append((kind, data)), original_observer(kind, data)
                                        if original_observer else None)
        status, _ = a.submit("repeat until detected")

        assert status == "error"
        assert len(srv.requests) == 5
        turn_end = journal_records(h, "turn_end")[-1]
        assert turn_end["status"] == "error" and turn_end["reason"] == rep.REASON
        nudges = journal_records(h, rep.REASON)
        assert len(nudges) == 1 and nudges[0]["period"] == 1 and nudges[0]["repeats"] == 3
        observed = [data for kind, data in seen if kind == rep.REASON]
        assert len(observed) == 1 and observed[0]["period"] == 1

        wire_nudges = [i for i, body in enumerate(srv.requests)
                       if rep.NUDGE in json.dumps(body, ensure_ascii=False)]
        assert wire_nudges == [3]
        saved_raw = (h / "transcript.json").read_text(encoding="utf-8")
        assert rep.NUDGE not in saved_raw
        assert not any(rep.NUDGE in json.dumps(r, ensure_ascii=False) for r in journal_records(h, "user"))
        assert len(a.meta["user_origins"]["entries"]) == 1
        assert a.provider.open_calls(transcript(h)) == []

        assert a.submit("try a different approach") == ("replied", "recovered after human strategy")
        saved_meta = json.loads((h / ".state" / "meta.json").read_text(encoding="utf-8"))
        assert saved_meta["status"] == "idle" and saved_meta["finish_summary"] is None
        assert len(journal_records(h, rep.REASON)) == 1
    finally:
        srv.close()


@pytest.mark.parametrize("period", [2, 3])
def test_r5d_repetition_periodic_cycles_compared_by_phase(tmp_path, period):
    a_call = _r5d_tool(providers.RESPONSES, "timer", 1, action="list")
    b_call = _r5d_tool(providers.RESPONSES, "todo", 2, action="list")
    c_call = _r5d_tool(providers.RESPONSES, "bash_jobs", 3, action="status")
    cycle = [a_call, b_call] if period == 2 else [a_call, b_call, c_call]
    script = cycle * 3 + cycle[:2]
    srv = FakeResponses(script)
    try:
        h, a = _r5d_agent(tmp_path, srv, timer_tool={"enabled": True}, todo_tool={"enabled": True},
                          bash_jobs={"enabled": True})
        status, _ = a.submit("cycle loop")
        assert status == "error"
        assert len(srv.requests) == len(script)
        nudges = journal_records(h, rep.REASON)
        assert len(nudges) == 1 and nudges[0]["period"] == period and nudges[0]["repeats"] == 3
        assert journal_records(h, "turn_end")[-1]["reason"] == rep.REASON
    finally:
        srv.close()


def test_r5d_repetition_wrong_phase_after_nudge_resets_instead_of_stopping(tmp_path):
    a_call = _r5d_tool(providers.RESPONSES, "timer", 1, action="list")
    b_call = _r5d_tool(providers.RESPONSES, "todo", 2, action="list")
    # * An off-phase call after a period-2 nudge must break the phase instead of counting as a repeat.
    script = [a_call, b_call, a_call, b_call, a_call, b_call, b_call,
              [call("session_history", 8, query="no-match-xyz")], [say("strategy changed cleanly")]]
    srv = FakeResponses(script)
    try:
        h, a = _r5d_agent(tmp_path, srv, timer_tool={"enabled": True}, todo_tool={"enabled": True})
        assert a.submit("period loop with phase break") == ("replied", "strategy changed cleanly")
        nudges = journal_records(h, rep.REASON)
        assert len(nudges) == 1 and nudges[0]["period"] == 2
        assert len(srv.requests) == len(script)
    finally:
        srv.close()


@pytest.mark.parametrize("kind", ["append", "todo_cycle"])
def test_r5d_repetition_identical_receipts_with_real_data_progress(tmp_path, kind):
    if kind == "append":
        script = [[call("write_file", i, description="Append chunk", path="progress.log",
                        mode="append", content="same-line\n")] for i in range(6)]
        expected = "appends finished without nudge"
    else:
        active = _r5d_tool(providers.RESPONSES, "todo", 1, action="upsert",
                           todos=[{"id": "task", "title": "Cycle task", "status": "in_progress"}])
        done = _r5d_tool(providers.RESPONSES, "todo", 2, action="upsert",
                         todos=[{"id": "task", "title": "Cycle task", "status": "completed"}])
        script = [active, done] * 4
        expected = "todo cycles finished without nudge"
    script.append([say(expected)])
    srv = FakeResponses(script)
    try:
        h, a = _r5d_agent(tmp_path, srv, file_tools={"enabled": True}, todo_tool={"enabled": True})
        if kind == "append":
            work = Path(a.cfg["workdir"])
            work.mkdir(parents=True, exist_ok=True)
            (work / "progress.log").write_text("", encoding="utf-8")
        assert a.submit("make real repeated data progress") == ("replied", expected)
        assert len(srv.requests) == len(script) and not journal_records(h, rep.REASON)
        # * Identical args and receipts cannot mimic progress when data on disk or todo state really advances.
        outputs = [it["output"] for it in transcript(h) if it.get("type") == "function_call_output"]
        assert len(outputs) == len(script) - 1 and len(set(outputs)) == 1
        if kind == "append":
            assert (Path(a.cfg["workdir"]) / "progress.log").read_text(encoding="utf-8") == "same-line\n" * 6
        else:
            todos = a.todo_state()["todos"]
            assert len(todos) == 1 and todos[0]["status"] == "completed"
    finally:
        srv.close()


@pytest.mark.parametrize("progress_kind", ["write_file", "todo"])
def test_r5d_repetition_real_progress_resets_nudge_cycle(tmp_path, progress_kind):
    t_step = _r5d_tool(providers.RESPONSES, "timer", 1, action="list")
    if progress_kind == "write_file":
        progress_step = _r5d_tool(providers.RESPONSES, "write_file", 2,
                                  description="Write progress file",
                                  path="progress.txt", content="measurable new content")
    else:
        progress_step = _r5d_tool(providers.RESPONSES, "todo", 2, action="upsert",
                                  todos=[{"id": "t1", "title": "Advanced step", "status": "in_progress"}])
    # * Progress between two identical repeat runs must reset the detector window and budget.
    script = [t_step, t_step, t_step, progress_step, t_step, t_step, t_step, t_step, t_step]
    srv = FakeResponses(script)
    try:
        h, a = _r5d_agent(tmp_path, srv, timer_tool={"enabled": True}, todo_tool={"enabled": True},
                          file_tools={"enabled": True})
        status, _ = a.submit("repeat with one real edit")
        assert status == "error"
        assert len(srv.requests) == len(script)
        nudges = journal_records(h, rep.REASON)
        assert len(nudges) == 2
        assert journal_records(h, "turn_end")[-1]["reason"] == rep.REASON
        if progress_kind == "write_file":
            assert (Path(a.cfg["workdir"]) / "progress.txt").read_text(encoding="utf-8") == "measurable new content"
        else:
            assert a.todo_state()["todos"][0]["title"] == "Advanced step"
    finally:
        srv.close()


def test_r5d_repetition_user_input_cancels_pending_loop(tmp_path):
    holder = {}
    t_step = _r5d_tool(providers.RESPONSES, "timer", 1, action="list")

    def queue_input(body):
        holder["a"].queue_message("FRESH_HUMAN_DIRECTION_TEXT")
        return _r5d_tool(providers.RESPONSES, "timer", 3, action="list")

    script = [t_step, t_step, queue_input, t_step, t_step, [say("continued with new input")]]
    srv = FakeResponses(script)
    try:
        h, a = _r5d_agent(tmp_path, srv, timer_tool={"enabled": True})
        holder["a"] = a
        assert a.submit("loop until input") == ("replied", "continued with new input")
        assert not journal_records(h, rep.REASON)
        assert "FRESH_HUMAN_DIRECTION_TEXT" in json.dumps(transcript(h), ensure_ascii=False)
        assert not a.has_pending_input()
    finally:
        srv.close()


def _r5d_hold_job():
    lsock = socket.socket()
    lsock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    lsock.bind(("127.0.0.1", 0))
    lsock.listen(2)
    port = lsock.getsockname()[1]
    py_code = f"import socket; s=socket.create_connection(('127.0.0.1',{port}),timeout=30); s.recv(1)"
    cmd = shlex.join([sys.executable.replace("\\", "/"), "-c", py_code])
    return lsock, cmd


def _r5d_release_hold(lsock, a):
    try:
        lsock.settimeout(1.0)
        try:
            conn, _ = lsock.accept()
            conn.close()
        except OSError:
            pass
    finally:
        lsock.close()
    a.drain_background_jobs(cancel=True)


@pytest.mark.parametrize("mode", ["active_tail", "active_status", "empty_status", "unknown_tail", "unrelated_bg"])
def test_r5d_repetition_exempts_only_live_background_polling_steps(tmp_path, mode):
    need_job = mode in ("active_tail", "active_status", "unrelated_bg")
    lsock, cmd = _r5d_hold_job() if need_job else (None, None)
    script = []
    if need_job:
        script.extend([[call("bash", 1, command=cmd, background=True, description="hold job")],
                       [say("job started")]])

    jid_box: dict[str, str] = {}

    def poll_pair(body):
        jid = None
        for item in body.get("input", []):
            out = item.get("output") if isinstance(item, dict) else None
            if isinstance(out, str):
                match = re.search(r"bjob_[0-9a-f]{32}", out)
                if match:
                    jid = match.group(0)
                    jid_box["jid"] = jid
                    break
        if mode == "active_tail":
            return [call("bash_jobs", 10, action="tail", job_ids=[jid], tail_lines=10),
                    call("timer", 11, action="list")]
        return [call("bash_jobs", 10, action="status"), call("timer", 11, action="list")]

    def unknown_pair(_body):
        return [call("bash_jobs", 10, action="tail", job_ids=["bjob_" + "0" * 32], tail_lines=10),
                call("timer", 11, action="list")]

    srv = FakeResponses(script)
    try:
        h, a = _r5d_agent(tmp_path, srv, status_line=True,
                          bash_jobs={"enabled": True, "auto_background": False}, timer_tool={"enabled": True})
        if need_job:
            assert a.submit("start hold job") == ("replied", "job started")
        req_before = len(srv.requests)
        if mode in ("active_tail", "active_status"):
            srv.script.extend([poll_pair for _ in range(6)] + [[say("polled cleanly to completion")]])
            result = a.submit("poll running background job")
            assert result == ("replied", "polled cleanly to completion")
            assert len(srv.requests) - req_before == 7
            assert not journal_records(h, rep.REASON)
            # * Poll results must prove the target job itself was still running on every exempted step.
            bash_polls = [r.get("result") for r in journal_records(h, "tool_result")
                          if r.get("tool") == "bash_jobs" and isinstance(r.get("result"), dict)]
            assert len(bash_polls) == 6 and jid_box.get("jid")
            for res in bash_polls:
                assert res.get("status") == "ok"
                if mode == "active_status":
                    assert any(j.get("job_id") == jid_box["jid"] and j.get("state") == "running"
                               for j in res.get("running", []))
                else:
                    assert res.get("state") == "running" and res.get("job_id") == jid_box["jid"]
        elif mode == "unrelated_bg":
            srv.script.extend([[call("timer", 20, action="list")] for _ in range(5)])
            status, _ = a.submit("unrelated repeated non-poll steps")
            assert status == "error"
            assert len(srv.requests) - req_before == 5
            assert len(journal_records(h, rep.REASON)) == 1
        elif mode == "empty_status":
            srv.script.extend([poll_pair for _ in range(5)])
            status, _ = a.submit("poll empty status repeatedly")
            assert status == "error"
            assert len(srv.requests) - req_before == 5
            assert journal_records(h, "turn_end")[-1]["reason"] == rep.REASON
        else:
            srv.script.extend([unknown_pair for _ in range(5)])
            status, _ = a.submit("poll failing tail repeatedly")
            assert status == "error"
            assert len(srv.requests) - req_before == 5
            assert journal_records(h, "turn_end")[-1]["reason"] == rep.REASON
    finally:
        if lsock is not None:
            _r5d_release_hold(lsock, a)
        srv.close()


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT])
def test_r5d_repetition_counts_reasoning_only_incomplete_steps(tmp_path, provider):
    if provider == providers.RESPONSES:
        entries = [("response", {"status": "incomplete", "output": []}) for _ in range(5)]
    else:
        entries = [{"content": "", "reasoning": "internal thought only", "finish_reason": "length"}
                   for _ in range(5)]
    srv = (FakeResponses if provider == providers.RESPONSES else FakeChat)(entries)
    try:
        h, a = _r5d_agent(tmp_path, srv, provider, max_turns=50)
        status, _ = a.submit("incomplete loop")
        assert status == "error"
        assert len(srv.requests) == 5
        assert journal_records(h, "turn_end")[-1]["reason"] == rep.REASON
        assert len(journal_records(h, rep.REASON)) == 1
    finally:
        srv.close()


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT])
def test_r5d_empty_completed_reply_keeps_dedicated_empty_reply_terminal(tmp_path, provider):
    if provider == providers.RESPONSES:
        entries = [("response", {"status": "completed", "output": []}) for _ in range(5)]
    else:
        entries = [{"content": "", "finish_reason": "stop"} for _ in range(5)]
    srv = (FakeResponses if provider == providers.RESPONSES else FakeChat)(entries)
    try:
        h, a = _r5d_agent(tmp_path, srv, provider, max_turns=50)
        # * Replace only the backoff sleep boundary so the dedicated empty-reply retries never sleep.
        waits = []
        a._sleep = waits.append
        status, _ = a.submit("empty completed loop")
        assert status == "error"
        assert len(srv.requests) == 3 and len(waits) == 2 and all(w >= 0 for w in waits)
        assert not journal_records(h, rep.REASON)
        turn_end = journal_records(h, "turn_end")[-1]
        assert turn_end["status"] == "error" and turn_end.get("reason") != rep.REASON
        empty_errors = [r for r in journal_records(h, "model_error") if r.get("error_type") == "EmptyReply"]
        assert len(empty_errors) == 3 and empty_errors[-1]["terminal"] is True
    finally:
        srv.close()


def test_r5d_timer_past_error_clock_normalized_only_for_runtime_suffix(tmp_path):
    srv = FakeResponses([[call("timer", i, action="set", label="past", at="2020-01-01T00:00:00+00:00")]
                         for i in range(5)])
    try:
        h, a = _r5d_agent(tmp_path, srv, timer_tool={"enabled": True})
        wall = {"t": 1_800_000_000.0}
        original_wall = a.timers.wall

        def ticking_wall():
            wall["t"] += 61.0
            return wall["t"]

        a.timers.wall = ticking_wall
        try:
            status, _ = a.submit("repeat past timer set")
        finally:
            a.timers.wall = original_wall
        assert status == "error" and len(srv.requests) == 5
        assert journal_records(h, "turn_end")[-1]["reason"] == rep.REASON
        # * Five distinct structured errors for identical calls prove the wall clock advanced each step.
        timer_results = [json.loads(it["output"]) for it in transcript(h)
                         if it.get("type") == "function_call_output"]
        assert len(timer_results) == 5 and all(r.get("status") == "error" for r in timer_results)
        assert len({json.dumps(r, sort_keys=True) for r in timer_results}) == 5
        logged = [r.get("result") for r in journal_records(h, "tool_error") if r.get("tool") == "timer"]
        assert len(logged) == 5 and all(isinstance(r, dict) and r.get("status") == "error" for r in logged)
    finally:
        srv.close()


def test_r5d_shell_output_clock_text_is_not_stripped_for_repetition(tmp_path):
    counter = {"n": 0}
    holder = {}

    def write_clock(_body):
        counter["n"] += 1
        (Path(holder["a"].cfg["workdir"]) / "clock.txt").write_text(
            f"now 2026-12-30 04:00:{counter['n']:02d} +03:00", encoding="utf-8")
        return [call("bash", counter["n"], command="cat clock.txt")]

    script = [write_clock for _ in range(6)] + [[say("distinct clock output finished")]]
    srv = FakeResponses(script)
    try:
        h, a = _r5d_agent(tmp_path, srv, status_line=False)
        holder["a"] = a
        assert a.submit("run identical cat with changing clock text") == (
            "replied", "distinct clock output finished")
        assert len(srv.requests) == 7
        assert not journal_records(h, rep.REASON)
    finally:
        srv.close()


def test_r5d_repetition_successful_compactions_are_not_progress(tmp_path):
    # * Successful compact receipts are excluded from task progress and cannot reset the detector.
    script = [[call("checkpoint", i, action="compact", summary="identical compact loop", keep_recent_turns=0)]
              for i in range(5)]
    srv = FakeResponses(script)
    try:
        h, a = _r5d_agent(tmp_path, srv, checkpoint_tool={"enabled": True}, status_line=True)
        status, _ = a.submit("repeat compaction without task progress")
        assert status == "error" and len(srv.requests) == 5
        assert journal_records(h, "turn_end")[-1]["reason"] == rep.REASON
        nudges = journal_records(h, rep.REASON)
        assert len(nudges) == 1 and nudges[0]["period"] == 1
    finally:
        srv.close()
