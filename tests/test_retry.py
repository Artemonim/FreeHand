"""Recovery budgets and cancellation, using scripted sends rather than a model API."""
from __future__ import annotations

import json
import socket
import ssl
import urllib.error
from email.utils import formatdate

import pytest

from fakes import load_runtime, make_session


@pytest.fixture()
def runner(tmp_path, monkeypatch):
    mod = load_runtime(make_session(tmp_path, "https://example.invalid/v1", auth="none"))
    agent = mod.Agent(tmp_path / "session")
    agent.start()
    agent.log_to_stderr = False
    waits, events, sends = [], [], []
    monkeypatch.setattr(mod.random, "uniform", lambda a, b: 1.0)
    agent._sleep = waits.append
    agent.observer = lambda kind, data: events.append((kind, data))

    def script(outcomes):
        sequence = iter(outcomes)

        def send(agent, token, kind):
            sends.append(list(agent.items))
            out = next(sequence)
            if callable(out):
                out = out(agent)
            if isinstance(out, Exception):
                raise out
            return out
        monkeypatch.setattr(agent.provider, "send", send)

    return mod, agent, waits, events, sends, script


def test_http_retries_end_without_spending_the_stream_budget(runner):
    mod, agent, waits, events, sends, script = runner
    script([mod._providers.HTTPStatusError(503, '{"error":{"message":"busy"}}')] * 5)
    with pytest.raises(mod.ModelError):
        agent.call_model()
    assert len(sends) == 5
    assert waits == pytest.approx([.2, .4, .8, 1.6])
    assert [(e["layer"], e["attempt"], e["max_retries"]) for k, e in events if k == "retry"] == [
        ("request", n, 4) for n in range(1, 5)]


@pytest.mark.parametrize("edited", [False, True])
def test_interrupted_stream_has_five_reconnections_and_preserves_input(runner, edited):
    mod, agent, waits, events, sends, script = runner
    agent.edited_pending = edited
    script([mod.StreamInterrupted("cut")] * 6)
    with pytest.raises(mod.ModelError):
        agent.call_model()
    assert len(sends) == 6 and all(items == sends[0] for items in sends)
    assert waits == pytest.approx([.2, .4, .8, 1.6, 3.2])
    assert all(e["layer"] == "stream" and e["max_retries"] == 5 for k, e in events if k == "retry")


def test_unrelated_stream_validation_keeps_its_retry_budget(runner):
    mod, agent, waits, events, sends, script = runner
    agent.edited_pending = True
    error = {"code": "validation_error", "message": "Unsupported service tier"}
    script([mod.StreamFailure(error["code"], json.dumps({"error": error})), {"output": []}])
    assert agent.call_model()["output"] == []
    assert len(sends) == 2 and sends[0] == sends[1] and waits == [.2]
    assert agent.edited_pending is True


@pytest.mark.parametrize("code,status", [("insufficient_quota", 429), ("quota_exceeded", 503),
                                        ("invalid_request_error", 400), ("invalid_api_key", 401)])
def test_terminal_errors_do_not_retry_even_with_server_advice(runner, code, status):
    mod, agent, waits, events, sends, script = runner
    script([mod._providers.HTTPStatusError(status, json.dumps({"error": {"code": code}}), 10)])
    with pytest.raises(mod.ModelError):
        agent.call_model()
    assert len(sends) == 1 and waits == []


@pytest.mark.parametrize("error", [ConnectionError("offline"), urllib.error.URLError(socket.gaierror("DNS"))])
def test_remote_network_waits_past_stream_limit_and_eventually_recovers(runner, error):
    mod, agent, waits, events, sends, script = runner
    agent.cfg.update(request_max_retries=0, stream_max_retries=1)
    script([error] * 6 + [{"output": []}])
    assert agent.call_model()["output"] == []
    assert waits == [5, 10, 20, 40, 60, 60]
    assert all(e["waiting_for_network"] and e["max_retries"] is None for k, e in events if k == "retry")


def test_unbounded_recovery_can_be_disabled_and_timeouts_are_bounded(runner):
    mod, agent, waits, events, sends, script = runner
    agent.cfg.update(request_max_retries=0, stream_max_retries=1, unbounded_connection_retries=False)
    script([ConnectionError("offline")] * 2)
    with pytest.raises(mod.ModelError):
        agent.call_model()
    agent.cfg["unbounded_connection_retries"] = True
    script([TimeoutError("silent server")] * 2)
    with pytest.raises(mod.ModelError):
        agent.call_model()
    assert waits == [.2, .2]


def test_cancel_interrupts_the_network_wait(runner):
    mod, agent, waits, events, sends, script = runner
    agent.cfg["request_max_retries"] = 0
    script([ConnectionError("offline")])
    agent._sleep = lambda seconds: (agent.cancel(), mod.Agent._sleep(agent, seconds))
    with pytest.raises(mod.Cancelled):
        agent.call_model()
    assert len(sends) == 1


def test_certificate_errors_are_terminal(runner):
    mod, agent, waits, events, sends, script = runner
    script([urllib.error.URLError(ssl.SSLCertVerificationError("untrusted certificate"))])
    with pytest.raises(mod.ModelError):
        agent.call_model()
    assert len(sends) == 1 and waits == []


def test_cancellation_takes_precedence_over_a_concurrent_stream_failure(runner):
    mod, agent, waits, events, sends, script = runner

    def cancelled(agent):
        agent.cancel()
        return mod.StreamFailure("insufficient_quota", '{"error":{"code":"insufficient_quota"}}')

    script([cancelled])
    with pytest.raises(mod.Cancelled):
        agent.call_model()
    assert len(sends) == 1 and waits == []


def test_local_io_errors_are_not_retried_as_network_failures(runner):
    mod, agent, waits, events, sends, script = runner
    script([PermissionError("cannot write the call trace")])
    with pytest.raises(PermissionError):
        agent.call_model()
    assert len(sends) == 1 and waits == []


def test_server_advice_is_not_clamped_and_has_a_bounded_retry_count(runner):
    mod, agent, waits, events, sends, script = runner
    agent.cfg.update(request_max_retries=0, stream_max_retries=2)
    script([mod._providers.HTTPStatusError(429, '{"error":{"message":"busy"}}', 600)] * 3)
    with pytest.raises(mod.ModelError):
        agent.call_model()
    assert waits == [600, 600] and len(sends) == 3


def test_explicit_wait_cap_overrides_network_recovery(runner):
    mod, agent, waits, events, sends, script = runner
    agent.cfg.update(request_max_retries=0, retry_budget_s=6)
    script([ConnectionError("offline")] * 2)
    with pytest.raises(mod.ModelError) as failed:
        agent.call_model()
    assert waits == [5] and failed.value.retried_s == 5


def test_websocket_exhaustion_switches_transport_once(runner):
    mod, agent, waits, events, sends, script = runner
    agent.cfg["stream_max_retries"] = 1

    def broken(agent):
        agent._last_transport = "http" if getattr(agent, "_ws_off", False) else "websocket"
        return mod.StreamInterrupted("dropped")
    script([broken] * 4)
    with pytest.raises(mod.ModelError):
        agent.call_model()
    assert agent._ws_off and len(sends) == 4
    assert len([e for k, e in events if k == "transport_fallback"]) == 1
    assert waits == [.2, .2]


@pytest.mark.parametrize("error", [ConnectionResetError("stream reset"), ssl.SSLEOFError("stream reset")])
def test_failure_after_http_headers_uses_stream_retries(runner, error):
    mod, agent, waits, events, sends, script = runner
    agent.cfg["stream_max_retries"] = 1

    def broken(agent):
        agent._response_started = True
        return error
    script([broken] * 2)
    with pytest.raises(mod.ModelError):
        agent.call_model()
    assert len(sends) == 2 and waits == [.2]
    assert [e["layer"] for k, e in events if k == "retry"] == ["stream"]


def test_retry_after_accepts_dates_and_rejects_nonfinite_values(runner, monkeypatch):
    mod, *_ = runner
    provider = mod._providers
    monkeypatch.setattr(provider.time, "time", lambda: 1000)
    assert provider._retry_after({"Retry-After": formatdate(1600, usegmt=True)}) == 600
    assert provider._retry_after({"retry-after": "0"}) == 0
    assert provider._retry_after({"Retry-After": formatdate(900, usegmt=True)}) == 0
    for value in ("nan", "inf", "invalid"):
        assert provider._retry_after({"Retry-After": value}) is None
    assert provider.StreamFailure("busy", '{"error":{"retry_after_ms":0}}').retry_after == 0
    assert provider.StreamFailure("busy", '{"error":{"retry_after_ms":650000}}').retry_after == 650


def test_backoff_jitter_and_retry_configuration_limits(runner, monkeypatch):
    mod, agent, *_ = runner
    monkeypatch.setattr(mod.random, "uniform", lambda a, b: 1.1)
    assert mod.retry_delay(1) == pytest.approx(.44)
    agent.cfg["stream_max_retries"] = 900
    assert agent._retry_limit("stream_max_retries") == 100
    agent.cfg["stream_max_retries"] = 0
    assert agent._retry_limit("stream_max_retries") == 0


def test_failed_reasoning_does_not_return_after_reloading_history(runner):
    mod, agent, waits, events, sends, script = runner

    def thinking(agent, text):
        agent._on_stream("response.reasoning_summary_text.delta", {"delta": text})
        agent._on_stream("response.reasoning_summary_part.done", {})

    def cut(agent):
        thinking(agent, "failed thought")
        return mod.StreamInterrupted("cut")

    def done(agent):
        thinking(agent, "accepted thought")
        return {"output": []}

    script([cut, done])
    agent.call_model()
    records = [json.loads(line) for line in (agent.log_dir / "journal.jsonl").read_text().splitlines()]
    assert [r["text"] for r in records if r["kind"] == "reasoning"] == ["accepted thought"]


def test_retry_settings_validate_and_apply_to_new_sessions_only(tmp_path):
    from freehand import session
    from test_server import Client

    client = Client(tmp_path / "project")
    values = {"request_max_retries": 0, "stream_max_retries": 2, "unbounded_connection_retries": False,
              "stream_idle_timeout_ms": 60000, "retry_budget_s": None}
    try:
        existing = session.create(client.hub.cwd, interactive=True)
        before = (existing / "config.json").read_bytes()
        assert client.request("/api/workbench/advanced", {"values": values})[0] == 200
        new = session.create(client.hub.cwd, interactive=True)
        config = json.loads((new / "config.json").read_text())
        assert {k: config[k] for k in values} == values
        assert (existing / "config.json").read_bytes() == before
        for key, value in [("request_max_retries", -1), ("stream_max_retries", 101),
                           ("request_max_retries", True), ("stream_idle_timeout_ms", 0),
                           ("unbounded_connection_retries", "false")]:
            assert client.request("/api/workbench/advanced", {"values": {key: value}})[0] == 400
        assert {k: session.read_settings().get(k) for k in values} == values
    finally:
        client.close()


@pytest.mark.parametrize("message", [
    "input_image image_url normalization error: must be a base64 data URL",
    "The image data you provided does not represent a valid image.",
    "invalid_image_url",
])
def test_image_validation_in_a_successful_stream_is_not_blindly_retried(runner, message):
    mod, agent, waits, events, sends, script = runner
    script([mod.StreamFailure("unknown_error", json.dumps({"error": {"message": message}}))])
    with pytest.raises(mod.ModelError) as failed:
        agent.call_model()
    assert failed.value.status == 200 and len(sends) == 1 and waits == []
    assert not [data for kind, data in events if kind == "retry"]


def test_a_transient_image_service_failure_keeps_the_normal_stream_retry_budget(runner):
    mod, agent, waits, events, sends, script = runner
    script([mod.StreamFailure("unknown_error", '{"error":{"message":"image service temporarily unavailable"}}'),
            {"output": []}])
    assert agent.call_model()["output"] == []
    assert len(sends) == 2 and waits == [.2]
    assert len([data for kind, data in events if kind == "retry"]) == 1


@pytest.mark.parametrize("body", [
    {"error": {"message": "busy"}},
    {"error": {"code": 429, "message": "busy"}},
    {"error": {"code": "", "message": "busy"}},
    {"error": {"code": {"value": 429}, "message": "busy"}},
    {"error": {"code": [429, "busy"], "message": "busy"}},
], ids=["missing", "numeric", "empty-string", "dict", "list"])
def test_untyped_or_non_string_429_without_retry_after_retries_with_backoff(runner, body):
    """Transient 429 responses with absent, numeric, or non-string codes must retry at the stream layer."""
    mod, agent, waits, events, sends, script = runner
    agent.cfg["stream_max_retries"] = 2
    script([mod._providers.HTTPStatusError(429, json.dumps(body)), {"output": []}])
    assert agent.call_model()["output"] == []
    assert len(sends) == 2 and sends[0] == sends[1] and waits == pytest.approx([.2])
    retries = [data for kind, data in events if kind == "retry"]
    assert len(retries) == 1
    retry = retries[0]
    assert (retry["status"], retry["layer"], retry["max_retries"], retry["attempt"]) == (429, "stream", 2, 1)
    assert retry["wait_s"] == pytest.approx(.2)
    assert agent.meta["throttle_waits"] == 1
    assert agent.meta["throttle_wait_s"] == pytest.approx(.2)


def test_429_without_retry_after_is_bounded_by_stream_max_retries(runner):
    """A retried 429 without server advice must stop at the bounded stream retry budget and count as throttling."""
    mod, agent, waits, events, sends, script = runner
    agent.cfg["stream_max_retries"] = 2
    script([mod._providers.HTTPStatusError(429, '{"error":{"message":"busy"}}')] * 3)
    with pytest.raises(mod.ModelError) as failed:
        agent.call_model()
    assert len(sends) == 3 and waits == pytest.approx([.2, .4])
    retries = [data for kind, data in events if kind == "retry"]
    assert [(data["status"], data["layer"], data["max_retries"], data["attempt"]) for data in retries] == [
        (429, "stream", 2, 1), (429, "stream", 2, 2)]
    assert agent.meta["throttle_waits"] == 2
    assert agent.meta["throttle_wait_s"] == pytest.approx(.6)
    assert failed.value.status == 429 and failed.value.retried_s == pytest.approx(.6)


@pytest.mark.parametrize("status", [400, 401])
def test_400_or_401_with_429_in_body_does_not_retry(runner, status):
    """An HTTP 400 or 401 whose body mentions 429 is terminal and must not enter the 429 retry path."""
    mod, agent, waits, events, sends, script = runner
    script([mod._providers.HTTPStatusError(status, '{"error":{"code":429,"message":"Rate limit exceeded"}}'),
            {"output": []}])
    with pytest.raises(mod.ModelError) as failed:
        agent.call_model()
    assert failed.value.status == status and failed.value.retried_s == 0
    assert len(sends) == 1 and waits == []
    assert not [data for kind, data in events if kind == "retry"]


@pytest.mark.parametrize("retry_after,budget", [(None, 0.1), (5, 4)], ids=["backoff-over-budget", "advice-over-budget"])
def test_429_respects_retry_budget(runner, retry_after, budget):
    """A 429 wait larger than retry_budget_s must fail immediately without shortening the wait."""
    mod, agent, waits, events, sends, script = runner
    agent.cfg.update(stream_max_retries=5, retry_budget_s=budget)
    script([mod._providers.HTTPStatusError(429, '{"error":{"message":"busy"}}', retry_after)])
    with pytest.raises(mod.ModelError) as failed:
        agent.call_model()
    assert len(sends) == 1 and waits == [] and failed.value.retried_s == 0
    assert agent.meta["throttle_waits"] == 0


@pytest.mark.parametrize("when", ["before", "during"], ids=["cancelled-before-request", "cancelled-in-wait"])
def test_429_wait_is_cancellable(runner, when):
    """Cancellation must stop a 429 retry before sending or while its backoff wait is active."""
    mod, agent, waits, events, sends, script = runner
    script([mod._providers.HTTPStatusError(429, '{"error":{"message":"busy"}}'), {"output": []}])
    if when == "before":
        agent.cancel()
    else:
        agent._sleep = lambda seconds: (agent.cancel(), mod.Agent._sleep(agent, seconds))
    with pytest.raises(mod.Cancelled):
        agent.call_model()
    assert len(sends) == (0 if when == "before" else 1)
    assert waits == []


@pytest.mark.parametrize("error", [
    pytest.param({"code": 429, "type": "insufficient_quota", "message": "quota"},
                 id="numeric-code-string-type"),
    pytest.param({"code": {"value": 429}, "type": "billing_hard_limit_reached", "message": "limit"},
                 id="dict-code-string-type"),
    pytest.param({"type": "insufficient_quota", "message": "quota"}, id="missing-code-string-type"),
    pytest.param({"code": "", "type": "insufficient_quota", "message": "quota"}, id="empty-code-string-type"),
])
def test_terminal_string_type_stops_429_retries_even_with_non_string_code(runner, error):
    """A terminal error type must stop 429 retries even when a non-string or empty code is also present."""
    mod, agent, waits, events, sends, script = runner
    agent.cfg["stream_max_retries"] = 2
    script([mod._providers.HTTPStatusError(429, json.dumps({"error": error})), {"output": []}])
    with pytest.raises(mod.ModelError) as failed:
        agent.call_model()
    assert failed.value.status == 429 and failed.value.code == error["type"]
    assert failed.value.retried_s == 0
    assert len(sends) == 1 and waits == []
    assert not [data for kind, data in events if kind == "retry"]


@pytest.mark.parametrize("error_type", ["rate_limit_error", 429], ids=["string-nonterminal", "numeric-type"])
def test_nonterminal_or_numeric_429_type_still_retries_with_backoff(runner, error_type):
    """A non-terminal or numeric error type must not turn a transient 429 into a terminal failure."""
    mod, agent, waits, events, sends, script = runner
    agent.cfg["stream_max_retries"] = 2
    body = json.dumps({"error": {"code": 429, "type": error_type, "message": "busy"}})
    script([mod._providers.HTTPStatusError(429, body), {"output": []}])
    assert agent.call_model()["output"] == []
    assert len(sends) == 2 and sends[0] == sends[1] and waits == pytest.approx([.2])
    retries = [data for kind, data in events if kind == "retry"]
    assert len(retries) == 1
    retry = retries[0]
    assert (retry["status"], retry["layer"], retry["max_retries"], retry["attempt"]) == (429, "stream", 2, 1)
    assert retry["wait_s"] == pytest.approx(.2)
    assert agent.meta["throttle_waits"] == 1


def test_explicit_zero_retry_after_is_honored_for_429(runner):
    """A Retry-After of zero must retry immediately rather than fall back to exponential backoff."""
    mod, agent, waits, events, sends, script = runner
    agent.cfg["stream_max_retries"] = 2
    script([mod._providers.HTTPStatusError(429, '{"error":{"message":"busy"}}', 0), {"output": []}])
    assert agent.call_model()["output"] == []
    assert len(sends) == 2 and waits == [0]
    retries = [data for kind, data in events if kind == "retry"]
    assert len(retries) == 1 and retries[0]["status"] == 429 and retries[0]["wait_s"] == 0
    assert agent.meta["throttle_waits"] == 1 and agent.meta["throttle_wait_s"] == 0


def test_send_request_does_not_retry_429_itself(runner):
    """Only the stream layer retries a 429, so the inner request loop must not duplicate sends or waits."""
    mod, agent, waits, events, sends, script = runner
    agent.cfg["request_max_retries"] = 2
    script([mod._providers.HTTPStatusError(429, '{"error":{"message":"busy"}}')])
    with pytest.raises(mod._providers.HTTPStatusError):
        agent._send_request(None, "api_key")
    assert len(sends) == 1 and waits == []
    assert not [data for kind, data in events if kind == "retry"]
