"""Kimi Coding Chat Completions dialect, discovery-driven caps, route overrides and dialect regressions."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from freehand import session
from freehand.runtime import auth, providers, routes

CHAT = "openai-chat"
KIMI_URL = "https://api.kimi.ai/coding/v1"
SOURCE_KEY = "openai-chat|https://api.kimi.ai/coding/v1"
GATEWAY_URL = "https://gateway.example/v1"


def seed_scoped(models: dict) -> None:
    session._atomic_write_json(auth.home_path() / "models.json", {
        "sources": {SOURCE_KEY: {"models": models}},
    })


def make_agent(cfg: dict, items: list | None = None) -> SimpleNamespace:
    return SimpleNamespace(cfg=cfg, prompt="System prompt.", items=items or [], tools=[], title_only=False)


def body_for(model: str, effort: str, *, api_base: str = KIMI_URL, request_extra: dict | None = None,
             items: list | None = None, extra_cfg: dict | None = None) -> dict:
    cfg = {"provider": CHAT, "api_base": api_base, "model": model, "reasoning_effort": effort}
    if request_extra is not None:
        cfg["request_extra"] = request_extra
    if extra_cfg:
        cfg.update(extra_cfg)
    return providers.Chat().body(make_agent(cfg, items))


def test_kimi_effort_mapping_defaults_and_endpoint_boundary(isolated_home):
    expected = {"thinking": {"type": "enabled"}, "reasoning_effort": "max"}
    assert providers.chat_effort_mapping("max", "api.kimi.ai", "k3.2-flash") == expected
    for model in ("k3.2-flash", "k3.9-future"):
        assert providers.chat_effort_mapping(
            "max", "api.kimi.ai", model, api_base=KIMI_URL, model=model) == expected
    assert providers.chat_effort_mapping(
        "max", "api.kimi.ai", "k3.2-flash", api_base=KIMI_URL + "/", model="k3.2-flash") == expected

    for base, host in (("https://api.kimi.ai.evil.example/coding/v1", "api.kimi.ai.evil.example"),
                       ("https://api.kimi.ai/coding/v2", "api.kimi.ai")):
        assert providers.chat_effort_mapping(
            "max", host, "k3.9-future", api_base=base, model="k3.9-future") is None


@pytest.mark.parametrize("effort, expected_effort", [
    ("max", "max"),
    ("medium", "high"),
    ("xhigh", "max"),
    ("none", "high"),
    ("off", "high"),
    ("low", "low"),
])
def test_kimi_chat_body_default_efforts(isolated_home, effort, expected_effort):
    for model in ("k3.2-flash", "k3.9-future"):
        body = body_for(model, effort)
        assert body["thinking"] == {"type": "enabled"}
        assert body["reasoning_effort"] == expected_effort
        assert "enable_thinking" not in body


def test_discovered_only_efforts_fit_and_set_picker_levels(isolated_home):
    seed_scoped({"k3.9-future": {
        "thinking_type": "only", "reasoning_efforts": ["low", "max"], "default_effort": "low"}})
    cfg = {"provider": CHAT, "api_base": KIMI_URL, "model": "k3.9-future"}
    assert session.model_efforts(cfg) == ["low", "max"]

    # Canonical LEVELS indexes: low=1, medium=2, max=5 -> distances from medium are 1 (low) vs 3 (max).
    for effort, expected in (("max", "max"), ("medium", "low"), ("off", "low"), ("none", "low")):
        body = body_for("k3.9-future", effort)
        assert body["thinking"] == {"type": "enabled"}, effort
        assert body["reasoning_effort"] == expected, effort


def test_kimi_thinking_and_non_thinking_caps_override_stale_request_fields(isolated_home):
    seed_scoped({
        "only-adjustable": {"thinking_type": "only", "reasoning_efforts": ["low", "max"], "default_effort": "low"},
        "only-fixed": {"thinking_type": "only", "reasoning_efforts": []},
        "no-think": {"thinking_type": "none"},
        "no-reason": {"reasoning": False},
        "toggle-m": {"thinking_type": "toggle", "reasoning_efforts": ["low", "high"], "default_effort": "low"},
    })

    hostile = {"enable_thinking": False, "thinking": {"type": "disabled"}, "reasoning_effort": "none",
               "temperature": 0.1}
    body = body_for("only-adjustable", "high", request_extra=hostile)
    assert body["thinking"] == {"type": "enabled"}
    assert "enable_thinking" not in body
    assert body["reasoning_effort"] in ("low", "max") and body["reasoning_effort"] != "none"
    assert body["temperature"] == 0.1

    fixed = body_for("only-fixed", "high",
                     request_extra={"reasoning_effort": "max", "thinking": {"type": "disabled"},
                                    "enable_thinking": False})
    assert fixed["thinking"] == {"type": "enabled"}
    assert "reasoning_effort" not in fixed and "enable_thinking" not in fixed

    for model in ("no-think", "no-reason"):
        assert providers.chat_effort_mapping(
            "high", "api.kimi.ai", model, api_base=KIMI_URL, model=model) == {}
        plain = body_for(model, "high")
        assert "thinking" not in plain and "reasoning_effort" not in plain

    for off in ("none", "off"):
        toggled = body_for("toggle-m", off)
        assert toggled["thinking"] == {"type": "disabled"} and "reasoning_effort" not in toggled
    assert providers.chat_effort_mapping(
        "none", "api.kimi.ai", "toggle-m", api_base=KIMI_URL, model="toggle-m") == {
            "thinking": {"type": "disabled"}}


def test_effective_model_caps_in_body_and_overrides(isolated_home):
    seed_scoped({
        "k3.9-future": {"thinking_type": "only", "reasoning_efforts": ["low", "max"], "default_effort": "low"},
        "toggle-model": {"thinking_type": "toggle", "reasoning_efforts": ["low", "high"], "default_effort": "low"},
    })

    forward = body_for("k3.9-future", "none", request_extra={"model": "toggle-model"})
    assert forward["model"] == "toggle-model"
    assert forward["thinking"] == {"type": "disabled"} and "reasoning_effort" not in forward

    reverse = body_for("toggle-model", "off",
                       request_extra={"model": "k3.9-future", "thinking": {"type": "disabled"}})
    assert reverse["model"] == "k3.9-future"
    assert reverse["thinking"] == {"type": "enabled"}
    assert reverse["reasoning_effort"] in ("low", "max")

    # apply_chat_overrides resolves capabilities by request_extra.model while it is still inherited.
    cfg = {"provider": CHAT, "api_base": KIMI_URL, "model": "toggle-model", "reasoning_effort": "none",
           "request_extra": {"model": "k3.9-future", "thinking": {"type": "disabled"}}}
    routes.apply_chat_overrides(cfg, {"reasoning_effort": "none"})
    assert cfg["request_extra"]["thinking"] == {"type": "enabled"}
    body = providers.Chat().body(make_agent(cfg))
    assert body["model"] == "k3.9-future" and body["thinking"] == {"type": "enabled"}

    # An explicit model override drops the stale request_extra model so the override target governs.
    cfg2 = {"provider": CHAT, "api_base": KIMI_URL, "model": "toggle-model", "reasoning_effort": "off",
            "request_extra": {"model": "k3.9-future", "thinking": {"type": "enabled"}}}
    routes.apply_chat_overrides(cfg2, {"model": "toggle-model", "reasoning_effort": "off"})
    assert "model" not in cfg2["request_extra"]
    body2 = providers.Chat().body(make_agent(cfg2))
    assert body2["model"] == "toggle-model" and body2["thinking"] == {"type": "disabled"}


def test_apply_chat_overrides_effort_reconciliation(isolated_home):
    kimi = {"provider": CHAT, "api_base": KIMI_URL, "model": "k3.2-flash", "reasoning_effort": "max",
            "request_extra": {"reasoning_effort": "low", "thinking": {"type": "disabled"}, "temperature": 0.2}}
    routes.apply_chat_overrides(kimi, {"reasoning_effort": "max"})
    body = providers.Chat().body(make_agent(kimi))
    assert body["thinking"] == {"type": "enabled"}
    assert body["reasoning_effort"] == "max" and body["temperature"] == 0.2

    assert providers.chat_effort_mapping(
        "high", "gateway.example", "mystery", api_base=GATEWAY_URL, model="mystery") is None
    unknown = {"provider": CHAT, "api_base": GATEWAY_URL, "model": "mystery", "reasoning_effort": "high",
               "request_extra": {"reasoning_effort": "low", "reasoning": {"effort": "low", "summary": "auto"},
                                 "temperature": 0.1}}
    routes.apply_chat_overrides(unknown, {"reasoning_effort": "high"})
    assert unknown["request_extra"]["reasoning_effort"] == "high"
    assert unknown["request_extra"]["reasoning"] == {"effort": "high", "summary": "auto"}
    assert unknown["request_extra"]["temperature"] == 0.1

    for off in ("none", "off"):
        off_cfg = {"provider": CHAT, "api_base": GATEWAY_URL, "model": "mystery", "reasoning_effort": off,
                   "request_extra": {"reasoning_effort": "low",
                                     "reasoning": {"effort": "low", "summary": "auto"}, "temperature": 0.1}}
        routes.apply_chat_overrides(off_cfg, {"reasoning_effort": off})
        assert "reasoning_effort" not in off_cfg["request_extra"]
        assert off_cfg["request_extra"]["reasoning"] == {"summary": "auto"}
        off_body = providers.Chat().body(make_agent(off_cfg))
        assert "reasoning_effort" not in off_body
        assert "effort" not in off_body.get("reasoning", {})

    seed_scoped({"m-plain": {"reasoning": False}})
    proven = {"provider": CHAT, "api_base": KIMI_URL, "model": "m-plain", "reasoning_effort": "high",
              "request_extra": {"reasoning_effort": "low", "reasoning": {"effort": "low", "summary": "auto"},
                                "temperature": 0.1}}
    routes.apply_chat_overrides(proven, {"reasoning_effort": "high"})
    assert "reasoning_effort" not in proven["request_extra"]
    assert proven["request_extra"]["reasoning"] == {"summary": "auto"}
    proven_body = providers.Chat().body(make_agent(proven))
    assert "reasoning_effort" not in proven_body
    assert "effort" not in proven_body.get("reasoning", {}) and proven_body["temperature"] == 0.1


def test_kimi_reasoning_roundtrip_in_history_and_body(isolated_home):
    assert providers._chat_sends_reasoning("auto", "api.kimi.ai", "k3.2-flash", []) == (True, True)
    assert providers._chat_sends_reasoning("auto", "proxy.local", "kimi-k10-preview", [])[0] is True

    tool_call = {"id": "call_1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}
    missing = [{"role": "assistant", "content": None, "tool_calls": [tool_call]}]
    cfg = {"provider": CHAT, "api_base": KIMI_URL, "model": "k3.2-flash", "reasoning_effort": "high",
           "send_reasoning": "auto"}
    history = providers.Chat().history(cfg, missing)
    assert history[0]["reasoning_content"] == ""
    body = providers.Chat().body(make_agent(cfg, missing))
    sent = next(m for m in body["messages"] if m["role"] == "assistant" and m.get("tool_calls"))
    assert sent["reasoning_content"] == ""

    present = [{"role": "assistant", "content": None, "reasoning_content": "prior thought",
                "tool_calls": [tool_call]}]
    kept = providers.Chat().body(make_agent(cfg, present))
    assert next(m for m in kept["messages"] if m.get("tool_calls"))["reasoning_content"] == "prior thought"

    off_cfg = {**cfg, "send_reasoning": "off"}
    off_body = providers.Chat().body(make_agent(off_cfg, present))
    off_msg = next(m for m in off_body["messages"] if m.get("tool_calls"))
    assert "reasoning_content" not in off_msg and "reasoning" not in off_msg


@pytest.mark.parametrize("effort, host, slug, api_base, expected", [
    ("none", "openrouter.ai", "claude-opus-5.5", "https://openrouter.ai/api/v1", {"reasoning": {"effort": "none"}}),
    ("high", "openrouter.ai", "claude-opus-5.5", "https://openrouter.ai/api/v1", {"reasoning": {"effort": "high"}}),
    ("max", "api.moonshot.cn", "kimi-k3.1-pro", "https://api.moonshot.cn/v1", {"reasoning_effort": "max"}),
    ("none", "api.moonshot.cn", "kimi-k2.7-code", "https://api.moonshot.cn/v1", {"thinking": {"type": "enabled"}}),
    ("none", "api.moonshot.cn", "kimi-k2.6", "https://api.moonshot.cn/v1", {"thinking": {"type": "disabled"}}),
    ("high", "api.deepseek.com", "deepseek-v4-pro", "https://api.deepseek.com/v1",
     {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}),
    ("none", "api.deepseek.com", "deepseek-v4-pro", "https://api.deepseek.com/v1",
     {"thinking": {"type": "disabled"}}),
    ("high", "api.deepseek.com", "deepseek-reasoner", "https://api.deepseek.com/v1",
     {"thinking": {"type": "enabled"}}),
    ("high", "gateway.example", "deepseek-v4-flash", GATEWAY_URL,
     {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}),
    ("high", "api.mistral.ai", "deepseek-v4", "https://api.mistral.ai/v1", {"reasoning_effort": "high"}),
    ("none", "api.mistral.ai", "deepseek-v4", "https://api.mistral.ai/v1", {"reasoning_effort": "none"}),
    ("none", "api.minimax.io", "minimax-m4", "https://api.minimax.io/v1", {}),
    ("high", "api.minimax.io", "minimax-m4", "https://api.minimax.io/v1", {"reasoning_effort": "high"}),
    ("none", "open.bigmodel.cn", "glm-5.3", "https://open.bigmodel.cn/api/paas/v4",
     {"thinking": {"type": "enabled"}}),
    ("none", "api.z.ai", "glm-5.3", "https://api.z.ai/api/paas/v4", {"thinking": {"type": "enabled"}}),
])
def test_preserved_dialects_spot_checks(isolated_home, effort, host, slug, api_base, expected):
    assert providers.chat_effort_mapping(effort, host, slug, api_base=api_base, model=slug) == expected
