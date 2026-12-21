"""Responses and OpenAI-compatible Chat Completions against scripted HTTP services."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from fake_providers import FakeChat, _Server, _sse
from fakes import (BASE_TOOL_SETTINGS, FakeResponses, call, default_tool_names, expected_prompt, load_runtime,
                   make_session, meta, say, send_sse, stream_events, transcript)
from freehand import session, textutil
from freehand.runtime import providers


def cutoff_server(script):
    """Emit intact arguments followed by a provider cutoff. A parse error would mask unsafe execution."""
    def respond(handler, index, body):
        entry = script[index] if index < len(script) else "script exhausted"
        cut = isinstance(entry, list)
        if "input" in body:
            response = {"id": f"resp{index}", "model": body["model"], "output": entry if cut else [say(entry)],
                        "status": "incomplete" if cut else "completed"}
            if cut:
                response["incomplete_details"] = {"reason": "max_output_tokens"}
            events = list(stream_events(response))
            if cut:
                events[-1]["type"] = "response.incomplete"
            send_sse(handler, events)
        else:
            message = {"role": "assistant", "content": None if cut else entry}
            if cut:
                message["tool_calls"] = [
                    {"index": i, "id": item["call_id"], "type": "function",
                     "function": {"name": item["name"], "arguments": item["arguments"]}}
                    for i, item in enumerate(entry)]
            _sse(handler, [
                (None, {"model": body["model"], "choices": [{"index": 0, "delta": message}]}),
                (None, {"choices": [{"index": 0, "delta": {}, "finish_reason": "length" if cut else "stop"}]}),
                (None, "[DONE]"),
            ])

    return _Server(respond)


def test_chat_loop_sends_the_documented_request_and_keeps_interleaved_reasoning(tmp_path, monkeypatch):
    monkeypatch.setenv("FH_CHAT_KEY", "test-key")
    command = "echo hi > result.txt; cat result.txt"
    srv = FakeChat([{"reasoning": "Check the file first.", "tool_calls": [("bash", {"command": command})]},
                    {"content": "printed hi"}],
                   usage={"prompt_tokens": 1000, "completion_tokens": 40,
                          "prompt_tokens_details": {"cached_tokens": 850, "cache_write_tokens": 50}})
    try:
        h = chat_session(tmp_path, srv.url, model="deepseek-v4-pro", api_key_env="FH_CHAT_KEY",
                         pricing_per_token={"input": 4e-6, "cached_input": 0.20e-6,
                                            "cache_write": 5e-6, "output": 20e-6},
                         max_output_tokens=128000, **BASE_TOOL_SETTINGS)
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    assert srv.paths[0] == "/v1/chat/completions" and srv.headers[0]["authorization"] == "Bearer test-key"
    body = srv.requests[0]
    assert body["model"] == "deepseek-v4-pro" and body["max_tokens"] == 128000 and body["stream"] is True
    prompt = body["messages"][0]["content"]
    assert prompt == expected_prompt(h, "an image_url part")
    assert "view_image" in prompt and "visual tokens" in prompt
    assert body["thinking"] == {"type": "enabled"} and "tool_choice" not in body
    assert body["reasoning_effort"] == "high"
    bash, view_image = [tool["function"] for tool in body["tools"]]
    assert bash["name"] == "bash" and "command" in bash["parameters"]["properties"]
    assert view_image["name"] == "view_image" and view_image["parameters"]["required"] == ["path"]
    second = srv.requests[1]["messages"]
    assistant, result = second[2:4]
    assert assistant["role"] == "assistant" and assistant["reasoning_content"] == "Check the file first."
    assert json.loads(assistant["tool_calls"][0]["function"]["arguments"]) == {"command": command}
    assert result["role"] == "tool" and result["tool_call_id"] == "call_0_0" and "hi" in result["content"]
    assert second[4]["role"] == "user" and second[4]["content"].startswith("[harness] turn 1")
    assert (tmp_path / "work" / "result.txt").read_text() == "hi\n"
    assert srv.requests[1]["messages"][0]["content"] == prompt
    assert "cache_control" not in json.dumps(transcript(h))
    m = meta(h)
    assert m["bash_calls"] == 1 and m["model_calls"] == 2
    assert m["status"] == "done" and m["finish_summary"] == "printed hi"
    assert m["input_tokens"] == 2 * 1000 and m["cached_tokens"] == 2 * 850 and m["cache_write_tokens"] == 2 * 50
    expected = 2 * (100 * 4 + 850 * 0.20 + 50 * 5 + 40 * 20) / 1e6
    assert m["cost_usd"] == pytest.approx(expected, rel=1e-6)


def test_rejected_effort_preserves_the_selection_and_earlier_thinking(tmp_path):
    message = "reasoning_effort does not support xhigh with this model"
    srv = FakeChat([{"reasoning": "Keep this reasoning.", "tool_calls": [("bash", {"command": "true"})]},
                    ("error", 400, {"error": {"type": "invalid_request_error", "message": message}})])
    try:
        h = chat_session(tmp_path, srv.url, model="deepseek-v4-pro", reasoning_effort="xhigh")
        assert load_runtime(h).Agent(h).run() != 0
    finally:
        srv.close()
    assert len(srv.requests) == 2
    assert all(body["reasoning_effort"] == "xhigh" for body in srv.requests)
    assert json.loads((h / "config.json").read_text())["reasoning_effort"] == "xhigh"
    assert any(item.get("reasoning_content") == "Keep this reasoning." for item in transcript(h))
    assert message in meta(h)["finish_summary"]


def test_overloaded_and_rate_limited_calls_are_retried(tmp_path):
    srv = FakeChat([
        ("error", 529, {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}),
        ("error", 429, {"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}}),
        {"content": "ok"}])
    try:
        h = chat_session(tmp_path, srv.url)
        mod = load_runtime(h)
        mod.RETRY_DELAY_S = 0.01
        agent = mod.Agent(h)
        assert agent.run() == 0
    finally:
        srv.close()
    assert len(srv.requests) == 3 and meta(h)["throttle_waits"] == 2


def test_a_tool_call_cut_off_by_max_tokens_is_not_run(tmp_path):
    srv = cutoff_server([[call("bash", 1, command="touch should-not-exist")], "ok"])
    try:
        h = chat_session(tmp_path, srv.url)
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    assert not (tmp_path / "work" / "should-not-exist").exists()
    result = next(m for m in srv.requests[1]["messages"] if m["role"] == "tool")
    assert "cut off" in result["content"] and "not run" in result["content"]


def test_a_refusal_ends_the_interactive_turn_with_an_explanation(tmp_path):
    refusal = {"type": "message", "role": "assistant", "content": [{"type": "refusal", "refusal": "declined"}]}
    srv = FakeResponses([[refusal]])
    try:
        h = make_session(tmp_path, srv.url)
        agent = load_runtime(h).Agent(h)
        agent.start()
        status, reply = agent.submit("hello")
    finally:
        srv.close()
    assert status == "stopped_refusal" and "declined" in reply


def test_a_refusal_stops_the_run_and_nothing_from_it_is_kept_or_run(tmp_path):
    """No retry and no other model, even if a refused message includes an executable call."""
    refusal = {"type": "message", "role": "assistant", "content": [{"type": "refusal", "refusal": "declined"}]}
    srv = FakeResponses([[call("bash", 0, command="true")], [call("bash", 1, command="touch refused"), refusal],
                         [say("never asked")]])
    try:
        h = make_session(tmp_path, srv.url, model="custom-model")
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    assert [r["model"] for r in srv.requests] == ["custom-model"] * 2
    assert not (tmp_path / "work" / "refused").exists() and "touch refused" not in json.dumps(transcript(h))
    assert meta(h)["status"] == "stopped_refusal"


def test_chat_without_a_key_says_which_variable_to_set(tmp_path, monkeypatch):
    monkeypatch.delenv("FH_CHAT_KEY", raising=False)
    srv = FakeChat([("error", 401, {"error": {"message": "missing key"}})])
    try:
        h = chat_session(tmp_path, srv.url, api_key_env="FH_CHAT_KEY")
        assert load_runtime(h).Agent(h).run() == 1
    finally:
        srv.close()
    assert "FH_CHAT_KEY" in meta(h)["finish_summary"]


def test_parallel_chat_tool_results_follow_their_calls(tmp_path):
    srv = FakeChat([{"tool_calls": [("bash", {"command": "echo one"}), ("bash", {"command": "echo two"})]},
                    {"content": "both ran"}])
    try:
        h = chat_session(tmp_path, srv.url, status_line=False)
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    assert len(srv.requests) == 2 and meta(h)["finish_summary"] == "both ran"
    sent = srv.requests[1]["messages"]
    at = next(i for i, m in enumerate(sent) if m["role"] == "assistant")
    assert [m["tool_call_id"] for m in sent[at + 1:at + 3]] == ["call_0_0", "call_0_1"]
    assert [m["tool_call_id"] for m in transcript(h) if m["role"] == "tool"] == ["call_0_0", "call_0_1"]


@pytest.mark.parametrize("interrupted", [False, True], ids=["complete", "crashed-between-results"])
def test_resumed_chat_keeps_complete_results_and_repairs_missing_ones(tmp_path, interrupted):
    srv = FakeChat([{"content": "resumed"}])
    items = [{"role": "assistant", "content": "", "tool_calls": [
        {"type": "function", "id": name, "function": {"name": "bash", "arguments": json.dumps({"command": name})}}
        for name in ("a", "b")]}, {"role": "tool", "tool_call_id": "a", "content": "first"}]
    if not interrupted:
        items.extend([{"role": "tool", "tool_call_id": "b", "content": "second"},
                      {"role": "user", "content": "go on"}])
    try:
        h = chat_session(tmp_path, srv.url, status_line=False)
        agent = load_runtime(h).Agent(h)
        agent.start()
        agent.items.extend(items)
        agent.save_transcript()
        agent.save_meta()
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    assert len(srv.requests) == 1 and meta(h)["finish_summary"] == "resumed"
    sent = srv.requests[0]["messages"]
    at = next(i for i, m in enumerate(sent) if m["role"] == "assistant")
    assert sorted(m["tool_call_id"] for m in sent[at + 1:at + 3]) == ["a", "b"]


def test_responses_and_chat_repair_tool_calls_without_a_result():
    r = providers.Responses()
    items = [{"type": "message", "role": "user", "content": []},
             {"type": "function_call", "call_id": "a"}, {"type": "function_call", "call_id": "b"},
             {"type": "function_call_output", "call_id": "a", "output": "ok"},
             {"type": "message", "role": "developer", "content": []}]
    assert r.pair_calls(items, "none") == 1
    assert items[4] == {"type": "function_call_output", "call_id": "b", "output": "none"} and r.open_calls(items) == []
    c = providers.Chat()
    msgs = [{"role": "assistant", "content": None, "tool_calls": [{"id": "a"}, {"id": "b"}]},
            {"role": "tool", "tool_call_id": "a", "content": "ok"}, {"role": "user", "content": "next"}]
    assert c.pair_calls(msgs, "none") == 1 and msgs[1] == {"role": "tool", "tool_call_id": "b", "content": "none"}
    assert c.open_calls(msgs) == []


def test_chat_reused_tool_call_ids_are_repaired_per_assistant_group():
    c = providers.Chat()
    msgs = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_0", "type": "function", "function": {"name": "bash", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_0", "content": "ok"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_0", "type": "function", "function": {"name": "view_image", "arguments": "{}"}}]},
        {"role": "user", "content": "next"},
    ]
    assert c.open_calls(msgs) == ["call_0"]
    assert c.pair_calls(msgs, "[harness] missing result") == 1
    assert msgs[4] == {"role": "tool", "tool_call_id": "call_0", "content": "[harness] missing result"}
    assert msgs[5] == {"role": "user", "content": "next"}
    assert c.open_calls(msgs) == []


def test_chat_streamed_tool_calls_without_ids_get_unique_fallback_ids():
    c = providers.Chat()
    history = [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_0", "type": "function", "function": {"name": "bash", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_0", "content": "ok"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
    ]

    def chunk(delta, finish=None, usage=None):
        payload = {"model": "m", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        if usage is not None:
            payload["usage"] = usage
        return f"data: {json.dumps(payload)}\n\n".encode()

    lines = [
        chunk({"tool_calls": [{"index": 0, "function": {"name": "view_image", "arguments": '{"path":'}}]}),
        chunk({"tool_calls": [{"index": 0, "function": {"arguments": '"pic.png"}'}}]}),
        chunk({"tool_calls": [{"index": 1, "function": {"name": "bash", "arguments": "{}"}}]}),
        chunk({}, finish="tool_calls", usage={"prompt_tokens": 10, "completion_tokens": 2}),
        b"data: [DONE]\n\n",
    ]
    agent = SimpleNamespace(items=history, _on_stream=lambda kind, data: None)
    resp = c.read_stream(b"".join(lines).splitlines(keepends=True), agent)
    calls = resp["output"]["tool_calls"]
    assert [call["id"] for call in calls] == ["call_2", "call_3"]
    assert [call["function"]["name"] for call in calls] == ["view_image", "bash"]
    assert json.loads(calls[0]["function"]["arguments"]) == {"path": "pic.png"}


# ---- OpenAI-compatible Chat Completions ------------------------------------------------------------------------- #
def chat_session(tmp_path, url, **cfg):
    cfg = {"model": "some/model", "pricing_per_token": None, **cfg}
    return make_session(tmp_path, url + "/v1", provider="openai-chat", **cfg)


def test_chat_loop_streams_tool_calls_and_keeps_reasoning_out_of_requests(tmp_path):
    srv = FakeChat([{"reasoning": "let me look", "content": "Checking.",
                     "tool_calls": [("bash", {"command": "echo hi"})]},
                    {"content": "said hi"}])
    try:
        h = chat_session(tmp_path, srv.url)
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    assert srv.paths[0] == "/v1/chat/completions"
    first = srv.requests[0]
    assert first["messages"][0]["role"] == "system" and first["stream_options"] == {"include_usage": True}
    assert first["tools"][0] == {"type": "function", "function": {
        "name": "bash", "description": first["tools"][0]["function"]["description"],
        "parameters": first["tools"][0]["function"]["parameters"]}}
    second = srv.requests[1]["messages"]
    assistant = second[2]
    assert assistant["role"] == "assistant" and assistant["content"] == "Checking."
    assert "reasoning_content" not in assistant
    assert json.loads(assistant["tool_calls"][0]["function"]["arguments"]) == {"command": "echo hi"}
    assert second[3]["role"] == "tool" and second[3]["tool_call_id"] == assistant["tool_calls"][0]["id"]
    assert "hi" in second[3]["content"]
    stored = [i for i in transcript(h) if i.get("role") == "assistant"][0]
    assert stored["reasoning_content"] == "let me look"           # kept in the transcript, not sent back by default
    m = meta(h)
    assert m["status"] == "done" and m["cached_tokens"] == 1600 and m["reasoning_tokens"] == 10


def test_chat_service_that_ignores_stream_still_works(tmp_path):
    srv = FakeChat([("json", {"content": "json ok"})])
    try:
        h = chat_session(tmp_path, srv.url, request_extra={"reasoning": {"effort": "low"}})
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    assert meta(h)["finish_summary"] == "json ok" and srv.requests[0]["reasoning"] == {"effort": "low"}


def test_chat_transcript_helpers():
    p = providers.Chat()
    assert p.user([{"type": "input_text", "text": "hi"}]) == {"role": "user", "content": "hi"}
    img = p.user([{"type": "input_text", "text": "see"},
                  {"type": "input_image", "image_url": "data:image/png;base64,QQ=="}])
    assert img["content"][1] == {"type": "image_url", "image_url": {"url": "data:image/png;base64,QQ=="}}
    items = [{"role": "assistant", "content": None, "reasoning_content": "r",
              "tool_calls": [{"id": "a", "function": {}}, {"id": "b", "function": {}}]}, p.tool_result("a", "ok"), img]
    assert p.open_calls(items) == ["b"] and p.strip_images(items) == 1 and p.strip_reasoning(items) == 1


# ---- sessions -------------------------------------------------------------------------------------------------- #
def test_sessions_take_defaults_from_their_provider(tmp_path):
    session.save_setting("provider", providers.CHAT)
    session.save_setting("model", "local-chat")
    session.save_setting("api_base", "http://127.0.0.1:4000/v1")
    session.save_setting("api_key_env", "LOCAL_CHAT_KEY")
    session.save_setting("reasoning_effort", "medium")
    root = session.create(tmp_path, interactive=True, overrides={"provider": providers.RESPONSES})
    cfg = json.loads((root / "config.json").read_text())
    assert cfg["provider"] == "openai-responses" and cfg["model"] == "gpt-6.1-sol"
    assert cfg["api_base"] == "https://api.openai.com/v1" and cfg["api_key_env"] == "OPENAI_API_KEY"
    assert cfg["context_window"] == 500000 and cfg["reasoning_effort"] == "medium"
    plain = json.loads((session.create(tmp_path, interactive=True) / "config.json").read_text())
    assert plain["provider"] == "openai-chat" and plain["model"] == "local-chat"


def test_openai_service_is_recognized_only_at_its_own_address():
    from freehand import server

    config = {"provider": providers.RESPONSES, "auth": "api_key"}
    assert server.Hub.current_service(config) == "openai"
    assert session.service_of(providers.RESPONSES, "https://api.openai.com.evil.com/v1") is None
    assert server.Hub.current_service({**config, "api_base": "https://proxy.example/v1"}) is None


def test_transcripts_convert_between_responses_and_chat():
    img = "data:image/png;base64,QUJD"
    responses = [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "look"},
                                                        {"type": "input_image", "image_url": img}]},
        {"type": "reasoning", "id": "rs_1", "encrypted_content": "enc", "summary": []},
        {"type": "message", "role": "assistant", "id": "msg_1",
         "content": [{"type": "output_text", "text": "Checking."}]},
        {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "bash", "arguments": '{"command": "ls"}'},
        {"type": "function_call_output", "call_id": "call_1", "output": "a.txt\n[exit 0, 0.0s]"},
        {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "[harness] turn 1"}]},
    ]
    chat = providers.convert(responses, providers.RESPONSES, providers.CHAT)
    assert chat == [
        {"role": "user", "content": [{"type": "text", "text": "look"},
                                     {"type": "image_url", "image_url": {"url": img}}]},
        {"role": "assistant", "content": "Checking.", "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "bash", "arguments": '{"command": "ls"}'}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "a.txt\n[exit 0, 0.0s]"},
        {"role": "user", "content": "[harness] turn 1"},
    ]
    chat[1]["reasoning_content"] = "private"
    back = providers.convert(chat, providers.CHAT, providers.RESPONSES)
    assert back == [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "look"},
                                                        {"type": "input_image", "image_url": img}]},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Checking."}]},
        {"type": "function_call", "call_id": "call_1", "name": "bash", "arguments": '{"command": "ls"}'},
        {"type": "function_call_output", "call_id": "call_1", "output": "a.txt\n[exit 0, 0.0s]"},
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "[harness] turn 1"}]},
    ]
    assert providers.convert(back, providers.RESPONSES, "unknown") is None


def test_deepseek_interleaved_thinking_sends_reasoning_content_and_fills_missing_field(tmp_path):
    """DeepSeek thinking mode requires `reasoning_content` on assistant messages with tool_calls."""
    def second_turn(body):
        assert body.get("thinking") == {"type": "enabled"}
        assistants = [m for m in body["messages"] if m["role"] == "assistant"]
        if any("reasoning_content" not in m or m["content"] is None for m in assistants):
            return ("error", 400, {"error": {"message": "Missing `reasoning_content` field in assistant message"}})
        assert assistants[0]["reasoning_content"] == "step 1"
        return {"tool_calls": [("bash", {"command": "echo two"})]}   # no reasoning emitted on this hop

    def third_turn(body):
        assistants = [m for m in body["messages"] if m["role"] == "assistant"]
        if any("reasoning_content" not in m for m in assistants):
            return ("error", 400, {"error": {"message": "Missing `reasoning_content` field in assistant message"}})
        assert assistants[1]["reasoning_content"] == "" and assistants[1]["content"] == ""
        return {"content": "all done"}

    srv = FakeChat([{"reasoning": "step 1", "tool_calls": [("bash", {"command": "echo one"})]},
                    second_turn, third_turn])
    try:
        h = chat_session(tmp_path, srv.url, model="deepseek-reasoner", reasoning_effort="high")
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    assert meta(h)["finish_summary"] == "all done"


def test_gemini_thought_signature_on_tool_calls_is_preserved_across_turns(tmp_path):
    """Gemini 2.5/3 thinking models attach `extra_content.google.thought_signature` to tool_calls and reject the next
    request with HTTP 400 if it is stripped."""
    sig = {"extra_content": {"google": {"thought_signature": "gem-sig-123"}}}

    def verify_signature(body):
        assert body.get("reasoning_effort") == "high"
        tc = next(m["tool_calls"][0] for m in body["messages"] if m["role"] == "assistant")
        if tc.get("extra_content") != sig["extra_content"]:
            return ("error", 400, {"error": {"message": "Function call is missing a thought_signature"}})
        return {"content": "gemini ok"}

    srv = FakeChat([{"tool_calls": [("bash", {"command": "echo gem"}, sig)]}, verify_signature])
    try:
        h = chat_session(tmp_path, srv.url, model="gemini-2.5-pro", reasoning_effort="high")
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    assert meta(h)["finish_summary"] == "gemini ok"


def test_openrouter_reasoning_details_and_mistral_quirks_and_stream_options_fallback(tmp_path):
    details = [{"type": "reasoning.encrypted", "data": "enc-xyz", "index": 0}]

    def first_rejects_stream_options(body):
        if "stream_options" in body:
            return ("error", 400, {"error": {"message": "Unknown parameter: stream_options"}})
        return {"reasoning_details": details, "tool_calls": [("bash", {"command": "echo ok"})]}

    def second_checks_mistral_and_details(body):
        assert "stream_options" not in body
        msgs = body["messages"]
        assistant = next(m for m in msgs if m["role"] == "assistant" and m.get("tool_calls"))
        tid = assistant["tool_calls"][0]["id"]
        assert len(tid) == 9 and tid.isalnum()                        # Mistral requires 9-char alphanumeric IDs
        assert assistant.get("reasoning_details") == details          # OpenRouter encrypted reasoning preserved
        tool_idx = next(i for i, m in enumerate(msgs) if m["role"] == "tool")
        assert msgs[tool_idx]["tool_call_id"] == tid
        assert msgs[tool_idx + 1]["role"] == "assistant"              # Mistral forbids user directly after tool
        return {"content": "mistral ok"}

    srv = FakeChat([first_rejects_stream_options, first_rejects_stream_options, second_checks_mistral_and_details],
                   usage={"prompt_tokens": 100, "completion_tokens": 20, "cost": 0.00125})
    try:
        h = chat_session(tmp_path, srv.url, model="mistralai/devstral-2512")
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    m = meta(h)
    assert m["finish_summary"] == "mistral ok" and len(srv.requests) == 3
    assert m["cost_known"] is True and m["cost_usd"] == 0.0025


def test_openrouter_flex_cost_reaches_the_interactive_session_total(tmp_path):
    # * Reproduce the reported Neon Flex charge over two requests so the status shows the accumulated cost.
    usage = {"prompt_tokens": 2434, "completion_tokens": 612, "cost": 0.008241}
    srv = FakeChat([{"content": "First reply"}, {"content": "Second reply"}], usage=usage)
    try:
        h = chat_session(tmp_path, srv.url, model="google/gemini-4-neon", request_extra={"service_tier": "flex"})
        agent = load_runtime(h).Agent(h)
        agent.start()
        assert agent.cfg["api_base"] == srv.url + "/v1"
        assert agent.submit("First prompt")[0] == "replied"
        assert agent.submit("Follow-up prompt")[0] == "replied"
    finally:
        srv.close()

    m = meta(h)
    assert m["cost_known"] is True
    assert m["cost_usd"] == pytest.approx(2 * 0.008241)
    assert (m["input_tokens"], m["output_tokens"]) == (4868, 1224)
    assert "$0.02" in textutil.status_text(agent)
    events = (h / "log" / "journal.jsonl").read_text(encoding="utf-8").splitlines()
    assert [e["cost_usd"] for e in map(json.loads, events) if e["kind"] == "model_call"] == pytest.approx(
        [0.008241, 0.008241])


@pytest.mark.parametrize("model, reported_cost, pricing, expected_cost, cost_known", [
    pytest.param("google/gemini-4-neon", 0, None, 0.0, True, id="reported-zero"),
    pytest.param("google/gemini-4-neon", 0.0042, {"input": 1e-5, "output": 5e-5}, 0.012, True, id="override"),
    pytest.param("google/gemini-4-neon", True, None, 0.0036, True, id="boolean"),
    pytest.param("google/gemini-4-neon", -0.01, None, 0.0036, True, id="negative"),
    pytest.param("google/gemini-4-neon", float("inf"), None, 0.0036, True, id="infinite"),
    pytest.param("some/model", float("nan"), None, 0.0, False, id="nan-without-rates"),
])
def test_chat_session_cost_uses_valid_billing_data(tmp_path, model, reported_cost, pricing, expected_cost, cost_known):
    usage = {"prompt_tokens": 1000, "completion_tokens": 40, "cost": reported_cost}
    srv = FakeChat([("json", {"content": "ok"})], usage=usage)
    try:
        h = chat_session(tmp_path, srv.url, model=model, pricing_per_token=pricing)
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()

    m = meta(h)
    assert m["cost_known"] is cost_known
    assert m["cost_usd"] == pytest.approx(expected_cost)


def test_service_presets_configure_chat_sessions(tmp_path, monkeypatch, capsys):
    import io
    import sys
    from freehand import cli
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(sys, "stdin", io.StringIO("fixture-key\n"))
    assert cli.main(["login", "openrouter"]) == 0
    assert "OpenRouter" in capsys.readouterr().out
    cfg = json.loads((session.create(tmp_path, interactive=True) / "config.json").read_text())
    assert cfg["provider"] == "openai-chat" and cfg["api_base"] == "https://openrouter.ai/api/v1"
    assert cfg["api_key_env"] == "OPENROUTER_API_KEY" and cfg["model"] == "anthropic/claude-opus-5.5"
    assert cfg["context_window"] == 1000000


def test_vendor_request_fields_and_thinking_switches():
    p = providers.Chat()

    class Stub:
        prompt = "sys"
        tools = []
        items = [{"role": "user", "content": "hi"},
                 {"role": "assistant", "content": "", "tool_calls": [
                     {"id": "c1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}]},
                 {"role": "tool", "tool_call_id": "c1", "content": "ok"}]

        def __init__(self, api_base, model, effort="medium"):
            self.cfg = {"api_base": api_base, "model": model, "reasoning_effort": effort, "send_reasoning": "auto"}

    ds = p.body(Stub("https://api.deepseek.com/v1", "deepseek-v4-pro", "medium"))
    assert ds["thinking"] == {"type": "enabled"} and ds["reasoning_effort"] == "medium"
    assert ds["messages"][2]["reasoning_content"] == ""

    k3 = p.body(Stub("https://api.moonshot.cn/v1", "kimi-k3.1-pro", "max"))
    assert k3["reasoning_effort"] == "max" and "thinking" not in k3 and k3["messages"][2]["reasoning_content"] == ""
    k27 = p.body(Stub("https://api.moonshot.ai/v1", "kimi-k2.7-code", "none"))
    assert k27["thinking"] == {"type": "enabled"}
    k26 = p.body(Stub("https://api.moonshot.ai/v1", "kimi-k2.6", "none"))
    assert k26["thinking"] == {"type": "disabled"}

    mm3 = p.body(Stub("https://api.minimax.cn/v1", "MiniMax-M3", "high"))
    assert mm3["thinking"] == {"type": "adaptive"}
    mm3_off = p.body(Stub("https://api.minimax.io/v1", "MiniMax-M3", "none"))
    assert mm3_off["thinking"] == {"type": "disabled"}
    mm31 = p.body(Stub("https://api.minimax.io/v1", "MiniMax-M3.1-Flash", "none"))
    assert "thinking" not in mm31 and "reasoning_effort" not in mm31

    qw = p.body(Stub("https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen3.8-max", "high"))
    assert qw["enable_thinking"] is True and qw["reasoning_effort"] == "high"
    qw_off = p.body(Stub("https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "qwen3.8-max", "none"))
    assert qw_off["enable_thinking"] is False and "reasoning_effort" not in qw_off

    glm53 = p.body(Stub("https://open.bigmodel.cn/api/paas/v4", "glm-5.3", "low"))
    assert glm53["thinking"] == {"type": "enabled"} and glm53["reasoning_effort"] == "low"
    glm5 = p.body(Stub("https://api.z.ai/api/paas/v4", "glm-5", "none"))
    assert glm5["thinking"] == {"type": "disabled"}

    gem4 = p.body(Stub("https://generativelanguage.googleapis.com/v1beta/openai", "gemini-4-neon", "xhigh"))
    assert gem4["reasoning_effort"] == "xhigh"
    gem4c = p.body(Stub("https://generativelanguage.googleapis.com/v1beta/openai", "gemini-4-carbon", "xhigh"))
    assert gem4c["reasoning_effort"] == "xhigh"
    mis4 = p.body(Stub("https://api.mistral.ai/v1", "mistral-large-4", "medium"))
    assert mis4["reasoning_effort"] == "medium"
    groq_oss = p.body(Stub("https://api.groq.com/openai/v1", "openai/gpt-oss-120b", "low"))
    assert groq_oss["reasoning_effort"] == "low"


def test_glm_5_2_and_later_receive_the_reasoning_effort():
    # Z.ai documents reasoning_effort from GLM-5.2; GLM-5.3 and later always think, GLM-5.2 can still turn it off.
    def body(model, effort, host="https://api.z.ai/api/paas/v4"):
        return providers.Chat().body(_glm_stub(host, model, effort))

    for model in ("glm-5.4", "glm-5.3-flash", "glm-5.3", "glm-6"):
        on = body(model, "high", "https://open.bigmodel.cn/api/paas/v4")
        assert on["thinking"] == {"type": "enabled"} and on["reasoning_effort"] == "high"
        off = body(model, "none")
        assert off["thinking"] == {"type": "enabled"} and "reasoning_effort" not in off
    glm52 = body("glm-5.2", "max")
    assert glm52["thinking"] == {"type": "enabled"} and glm52["reasoning_effort"] == "max"
    glm52_off = body("glm-5.2", "none")
    assert glm52_off["thinking"] == {"type": "disabled"} and "reasoning_effort" not in glm52_off
    for model in ("glm-5.1", "glm-5", "glm-4.7"):
        older = body(model, "high")
        assert older["thinking"] == {"type": "enabled"} and "reasoning_effort" not in older


def _glm_stub(api_base, model, effort):
    class Stub:
        cfg = {"api_base": api_base, "model": model, "reasoning_effort": effort, "send_reasoning": "auto"}
        prompt = "sys"
        tools: list = []
        items = [{"role": "user", "content": "hi"}]
    return Stub()


def test_switch_api_moves_a_live_session_from_responses_to_chat_and_back(tmp_path):
    session.save_setting("model", "gpt-6-astra")
    gpt = FakeResponses([[call("bash", 1, command="echo hi")], [say("GPT here.")], [say("GPT again.")]])
    chat = FakeChat([{"content": "Chat here."}])
    try:
        h = make_session(tmp_path, gpt.url, model="gpt-6-astra", auth="none")
        agent = load_runtime(h).Agent(h)
        agent.start()
        assert agent.submit("run something") == ("replied", "GPT here.")
        agent.switch_api("local-chat", providers.CHAT, api_base=chat.url)
        assert agent.submit("your turn") == ("replied", "Chat here.")
        agent.switch_api("gpt-6-astra", providers.RESPONSES, api_base=gpt.url)
        assert agent.submit("and GPT again") == ("replied", "GPT again.")
    finally:
        gpt.close()
        chat.close()
    body = chat.requests[0]
    msgs = body["messages"]
    assert body["model"] == "local-chat" and msgs[0]["role"] == "system"
    assert "view_image" in msgs[0]["content"] and "an image_url part" in msgs[0]["content"]
    assert [t["function"]["name"] for t in body["tools"]] == default_tool_names()
    calls = [tc for m in msgs for tc in m.get("tool_calls", [])]
    assert calls and calls[0]["id"] == "call_bash_1"
    assert any(m.get("tool_call_id") == "call_bash_1" for m in msgs)
    assert "Chat Completions" in json.dumps(msgs) and "encrypted_content" not in json.dumps(msgs)
    back = gpt.requests[-1]
    assert "view_image" in back["instructions"] and "an input_image part" in back["instructions"]
    assert any(i.get("type") == "function_call" and i["call_id"] == "call_bash_1" for i in back["input"])
    assert "Chat here." in json.dumps(back["input"]) and "OpenAI Responses" in json.dumps(back["input"])
    assert json.loads((h / "config.json").read_text())["provider"] == "openai-responses"
    assert session.active_profile()["model"] == "gpt-6-astra"


@pytest.mark.parametrize("provider", [providers.CHAT, providers.RESPONSES])
def test_cancel_cuts_http_during_ttft_before_headers_arrive(tmp_path, provider):
    """Clicking Stop while a model is still thinking (before HTTP response headers arrive) must abort at once."""
    import http.server
    import threading
    import time

    arrived = threading.Event()
    release = threading.Event()

    class SlowHeaderHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                self.rfile.read(n)
            arrived.set()
            release.wait(30)
            try:
                self.send_response(200)
                self.end_headers()
            except OSError:
                pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SlowHeaderHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    try:
        h = make_session(tmp_path, f"http://127.0.0.1:{port}/v1", provider=provider, auth="none")
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.start()

        def cancel_when_arrived():
            assert arrived.wait(5), "request never reached server"
            agent.cancel()

        t = threading.Thread(target=cancel_when_arrived, daemon=True)
        t.start()
        t0 = time.monotonic()
        with pytest.raises(mod.Cancelled):
            agent.submit("think for a long time")
        assert time.monotonic() - t0 < 2.0
        t.join(2)
    finally:
        release.set()
        srv.shutdown()
        srv.server_close()


def test_cancel_cuts_websocket_during_handshake(tmp_path, monkeypatch):
    """Cancel while a WebSocket upgrade handshake is stalling must raise Cancelled immediately without _ws_off."""
    import socket as _socket
    import threading
    import time

    arrived = threading.Event()
    release = threading.Event()
    listener = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(2)
    port = listener.getsockname()[1]

    def accept_and_stall():
        try:
            conn, _ = listener.accept()
            conn.recv(4096)
            arrived.set()
            release.wait(30)
            conn.close()
        except OSError:
            pass

    threading.Thread(target=accept_and_stall, daemon=True).start()
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    try:
        d = tmp_path / "ws"
        d.mkdir()
        (d / "config.json").write_text(json.dumps({
            "model": "gpt-6-astra", "provider": "openai-responses", "api_base": f"http://127.0.0.1:{port}/v1",
            "auth": "api_key", "workdir": str(tmp_path), "mid_turn_steering": "on",
        }))
        (d / "prompt.md").write_text("You are a test agent.\n")
        mod = load_runtime(d)
        ag = mod.Agent(d)
        ag.steerable = True
        ag.start()

        def cancel_soon():
            assert arrived.wait(5), "ws handshake never reached server"
            ag.cancel()

        t = threading.Thread(target=cancel_soon, daemon=True)
        t.start()
        t0 = time.monotonic()
        with pytest.raises(mod.Cancelled):
            ag.submit("hello ws")
        assert time.monotonic() - t0 < 2.0
        assert ag._ws_off is False
        t.join(2)
    finally:
        release.set()
        listener.close()


def test_a_tool_result_written_as_content_parts_goes_out_as_a_string():
    # A model may keep a tool result as content parts; a gateway that wants a string refuses it with HTTP 422.
    chat = providers.Chat()
    parts = [{"type": "input_text", "text": "README.md"}, {"type": "output_text", "text": " done"}]
    items = [
        {"role": "user", "content": [{"type": "input_text", "text": "list files"}]},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": parts},
        {"role": "user", "content": [{"type": "input_text", "text": "thanks"}]},
    ]
    agent = SimpleNamespace(cfg={"api_base": "https://gateway.example/v1", "model": "m", "send_reasoning": "auto"},
                            prompt="sys", items=items, tools=[])
    sent = [m for m in chat.body(agent)["messages"] if m["role"] == "tool"]
    assert sent == [{"role": "tool", "tool_call_id": "call_1", "content": "README.md done"}]
    assert items[2]["content"] == parts                      # the transcript is not rewritten


def test_a_tool_result_that_is_already_a_string_goes_out_unchanged():
    chat = providers.Chat()
    items = [{"role": "tool", "tool_call_id": "call_1", "content": "README.md"}]
    agent = SimpleNamespace(cfg={"api_base": "https://gateway.example/v1", "model": "m", "send_reasoning": "auto"},
                            prompt="sys", items=items, tools=[])
    assert [m for m in chat.body(agent)["messages"] if m["role"] == "tool"] == items
