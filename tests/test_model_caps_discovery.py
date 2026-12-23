"""Discovery capabilities, scoped priority, shape boundaries and wire effects; offline via tmp FREEHAND_HOME."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from fake_providers import FakeChat
from freehand import session
from freehand.runtime import auth, model_caps, providers
from freehand.runtime.agent import Agent
from test_provider_http import route_https_to_loopback

CHAT = "openai-chat"
KIMI_URL = "https://api.kimi.ai/coding/v1"
SOURCE_KEY = "openai-chat|https://api.kimi.ai/coding/v1"


def write_cache(doc: dict) -> None:
    session._atomic_write_json(auth.home_path() / "models.json", doc)


def read_cache() -> dict:
    return json.loads((auth.home_path() / "models.json").read_text(encoding="utf-8"))


def scoped_entry(model: str) -> dict:
    return read_cache()["sources"][SOURCE_KEY]["models"][model]


def seed_scoped(models: dict, *, efforts: dict | None = None, flat_models: dict | None = None) -> None:
    doc: dict = {"sources": {SOURCE_KEY: {"models": models}}}
    if efforts is not None:
        doc["efforts"] = efforts
    if flat_models is not None:
        doc["models"] = flat_models
    write_cache(doc)


def kimi_cfg(model: str) -> dict:
    return {"provider": CHAT, "api_base": KIMI_URL, "model": model}


def test_data_discovery_scoped_caps_flat_clean_and_scoped_priority(monkeypatch):
    write_cache({"efforts": {"api.kimi.ai": {"k3.2-flash": "low"}}})
    payload = {"data": [
        {"id": "k3.2-flash", "context_length": 1048576, "modalities": {"input": ["video", "text", "image"]},
         "reasoning": {"type": "only", "effort": {"valid": ["max", "low", "high", "max"], "default": "high"}},
         "thinking_mode": "only"},
        {"id": "id-only"},
    ]}
    monkeypatch.setattr(auth, "get_json", lambda *a, **kw: payload)

    found = session.refresh_models("tok", KIMI_URL, providers.CHAT)
    assert [m["slug"] for m in found] == ["k3.2-flash", "id-only"]

    cache = read_cache()
    entry = cache["sources"][SOURCE_KEY]["models"]["k3.2-flash"]
    assert entry["context_window"] == 1048576
    assert entry["input_modalities"] == ["image", "text", "video"]
    assert entry["reasoning"] is True
    assert entry["thinking_type"] == "only" and "thinking_mode" not in entry
    assert entry["reasoning_efforts"] == ["max", "low", "high"]
    assert entry["default_effort"] == "high"

    looked = model_caps.lookup(CHAT, KIMI_URL, "k3.2-flash")
    assert looked == entry
    assert model_caps.lookup(CHAT, "https://other.example/v1", "k3.2-flash") == {}
    assert model_caps.lookup(providers.RESPONSES, KIMI_URL, "k3.2-flash") == {}

    flat = cache["models"]["k3.2-flash"]
    assert flat["context_window"] == 1048576
    for key in ("reasoning_efforts", "default_effort", "thinking_type", "thinking_mode", "reasoning",
                "input_modalities", "visibility"):
        assert key not in flat, key

    assert cache["efforts"]["api.kimi.ai"]["k3.2-flash"] == "low"
    assert session.model_efforts(kimi_cfg("k3.2-flash")) == ["max", "low", "high"]

    # An ID-only listing proves availability without inventing capabilities or leaking across routes.
    assert model_caps.has_model(CHAT, KIMI_URL, "id-only") is True
    assert model_caps.lookup(CHAT, KIMI_URL, "id-only") == {}
    assert model_caps.has_model(providers.RESPONSES, KIMI_URL, "id-only") is False
    assert model_caps.has_model(CHAT, "https://other.example/v1", "id-only") is False


@pytest.mark.parametrize("scoped, external, expected", [
    ({"context_window": 5000}, "low high", ["low", "high"]),
    ({"thinking_type": "only", "reasoning_efforts": []}, "low high max", []),
    ({"thinking_type": "none"}, "low high", []),
    ({"reasoning": False}, "low high", []),
    ({"thinking_type": "only"}, "none low high", ["low", "high"]),
    ({"thinking_type": "toggle"}, "none high", ["none", "high"]),
])
def test_partial_and_authoritative_scoped_efforts(scoped, external, expected):
    seed_scoped({"m": scoped}, efforts={"api.kimi.ai": {"m": external}})
    assert session.model_efforts(kimi_cfg("m")) == expected
    if scoped.get("context_window") == 5000:
        assert session.context_window("m", provider=CHAT, api_base=KIMI_URL) == 5000


def test_discovery_effort_level_normalization_and_authority(monkeypatch):
    write_cache({"efforts": {"api.kimi.ai": {
        "m-blank": "low high", "m-ws": "low high", "m-list": "low high"}}})
    payload = {"data": [
        {"id": "m-blank", "reasoning": {"type": "only", "effort": {"valid": ""}}},
        {"id": "m-ws", "reasoning": {"type": "only", "effort": {"valid": "  \t "}}},
        {"id": "m-list", "reasoning": {"type": "only", "effort": {"valid": []}}},
        {"id": "m-mixed",
         "reasoning": {"type": "only", "effort": {"valid": ["high", "bogus-level", "none", "low", "high"]}}},
    ]}
    monkeypatch.setattr(auth, "get_json", lambda *a, **kw: payload)
    session.refresh_models("tok", KIMI_URL, providers.CHAT)

    assert "reasoning_efforts" not in scoped_entry("m-blank")
    assert "reasoning_efforts" not in scoped_entry("m-ws")
    assert scoped_entry("m-list")["reasoning_efforts"] == []
    assert scoped_entry("m-mixed")["reasoning_efforts"] == ["high", "low"]

    assert session.model_efforts(kimi_cfg("m-blank")) == ["low", "high"]
    assert session.model_efforts(kimi_cfg("m-ws")) == ["low", "high"]
    assert session.model_efforts(kimi_cfg("m-list")) == []
    assert session.model_efforts(kimi_cfg("m-mixed")) == ["high", "low"]


def test_bundle_fallback_fit_and_scoped_context_priority():
    assert session.model_efforts(kimi_cfg("k3.2-flash")) == ["low", "high", "max"]
    assert session.context_window("k3.2-flash") == 1048576
    changes = session.model_changes(
        {**kimi_cfg("k3.2-flash"), "reasoning_effort": "xhigh"}, "k3.2-flash")
    assert changes["reasoning_effort"] == "max"

    seed_scoped({"k3.9-future": {"context_window": 7777}},
                flat_models={"k3.9-future": {"context_window": 55555}})
    assert session.context_window("k3.9-future", provider=CHAT, api_base=KIMI_URL) == 7777
    assert session.context_window("k3.9-future", provider=CHAT, api_base="https://other.example/v1") == 55555


def test_models_slug_shape_and_data_id_shape_persistence_boundaries(monkeypatch):
    monkeypatch.setattr(auth, "get_json", lambda *a, **kw: {"models": [{
        "slug": "m", "context_length": 1000, "visibility": "list", "input_modalities": ["text", "image"],
        "reasoning": {"type": "only", "effort": {"valid": ["low", "high"]}},
    }]})
    session.refresh_models("tok", KIMI_URL, providers.CHAT)
    cache = read_cache()
    flat_m = cache["models"]["m"]
    assert flat_m["visibility"] == "list" and flat_m["input_modalities"] == ["image", "text"]
    assert flat_m["context_window"] == 1000
    assert "reasoning_efforts" not in flat_m and "thinking_type" not in flat_m
    scoped_m = scoped_entry("m")
    assert scoped_m["visibility"] == "list" and scoped_m["input_modalities"] == ["image", "text"]
    assert scoped_m["reasoning_efforts"] == ["low", "high"] and scoped_m["thinking_type"] == "only"

    monkeypatch.setattr(auth, "get_json", lambda *a, **kw: {"data": [{
        "id": "m2", "visibility": "public", "modalities": {"input": ["text", "image"]},
        "reasoning": {"type": "only", "effort": {"valid": ["low"]}},
    }]})
    session.refresh_models("tok", KIMI_URL, providers.CHAT)
    cache = read_cache()
    flat_m2 = cache["models"]["m2"]
    for key in ("visibility", "input_modalities", "reasoning", "reasoning_efforts", "thinking_type"):
        assert key not in flat_m2, key
    scoped_m2 = scoped_entry("m2")
    assert "visibility" not in scoped_m2
    assert scoped_m2["input_modalities"] == ["image", "text"]
    assert scoped_m2["reasoning_efforts"] == ["low"] and scoped_m2["thinking_type"] == "only"
    assert cache["models"]["m"]["visibility"] == "list" and scoped_entry("m")["reasoning_efforts"] == ["low", "high"]


def test_partial_refresh_merges_caps_and_disabling_reasoning_clears_levels(monkeypatch):
    replies = [
        {"data": [{"id": "m", "context_length": 1000, "reasoning": {
            "type": "only", "effort": {"valid": ["low", "high"], "default": "high"}}}]},
        {"data": [{"id": "m", "context_length": 2048}]},
        {"data": [
            {"id": "m", "reasoning": {"type": "only", "effort": {"valid": []}}},
        ]},
    ]
    monkeypatch.setattr(auth, "get_json", lambda *a, **kw: replies.pop(0))

    session.refresh_models("tok", KIMI_URL, providers.CHAT)
    session.refresh_models("tok", KIMI_URL, providers.CHAT)
    partial = scoped_entry("m")
    assert partial["context_window"] == 2048
    assert partial["reasoning_efforts"] == ["low", "high"] and partial["default_effort"] == "high"
    assert partial["thinking_type"] == "only"

    session.refresh_models("tok", KIMI_URL, providers.CHAT)
    emptied = scoped_entry("m")
    assert emptied["reasoning_efforts"] == [] and "default_effort" not in emptied
    assert session.model_efforts(kimi_cfg("m")) == []

    monkeypatch.setattr(auth, "get_json", lambda *a, **kw: {"data": [
        {"id": "m2", "context_length": 4096, "reasoning": {
            "type": "only", "effort": {"valid": ["low", "high"], "default": "low"}}},
    ]})
    session.refresh_models("tok", KIMI_URL, providers.CHAT)
    monkeypatch.setattr(auth, "get_json", lambda *a, **kw: {"data": [{"id": "m2", "reasoning": False}]})
    session.refresh_models("tok", KIMI_URL, providers.CHAT)
    disabled = scoped_entry("m2")
    assert disabled["reasoning"] is False and disabled["context_window"] == 4096
    assert "thinking_type" not in disabled and "reasoning_efforts" not in disabled and "default_effort" not in disabled
    assert session.model_efforts(kimi_cfg("m2")) == []


def test_reads_without_home_side_effects_and_corrupt_json_fallbacks(tmp_path, monkeypatch):
    home = tmp_path / "missing-parent" / "missing-home"
    monkeypatch.setenv("FREEHAND_HOME", str(home))

    assert model_caps.lookup(CHAT, KIMI_URL, "m") == {}
    assert model_caps.has_model(CHAT, KIMI_URL, "m") is False
    assert session.model_efforts(kimi_cfg("m")) == ["low", "medium", "high", "xhigh", "max"]
    assert not home.exists() and not home.parent.exists()

    home.mkdir(parents=True)
    path = home / "models.json"
    for raw in (b'{"sources": {', b"[1, 2, 3]"):
        path.write_bytes(raw)
        assert model_caps.lookup(CHAT, KIMI_URL, "k3.2-flash") == {}
        assert model_caps.has_model(CHAT, KIMI_URL, "k3.2-flash") is False
        assert session.model_efforts(kimi_cfg("k3.2-flash")) == ["low", "high", "max"]
        assert path.read_bytes() == raw


def test_discovered_capabilities_reach_kimi_wire_body_end_to_end(tmp_path, monkeypatch):
    srv = FakeChat([{"content": "ok"}])
    route_https_to_loopback(srv, monkeypatch, host="api.kimi.ai")
    monkeypatch.setenv("KIMI_CODE_API_KEY", "sk-kimi-e2e-key")
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-moonshot-e2e-sentinel")
    monkeypatch.setattr(auth, "get_json", lambda *a, **kw: {"data": [{
        "id": "k3.9-future", "context_length": 555000, "modalities": {"input": ["text"]},
        "reasoning": {"type": "only", "effort": {"valid": ["low", "max"], "default": "low"}},
    }]})
    try:
        session.refresh_models("sk-kimi-e2e-key", KIMI_URL, providers.CHAT)
        monkeypatch.setattr(auth, "get_json", lambda *a, **kw: (_ for _ in ()).throw(
            AssertionError("unexpected discovery fetch after refresh")))

        d = session.create(tmp_path, interactive=True, overrides={
            "provider": CHAT, "api_base": KIMI_URL, "model": "k3.9-future", "auth": "api_key",
            "api_key_env": "KIMI_CODE_API_KEY", "reasoning_effort": "medium",
            "request_extra": {"enable_thinking": False, "thinking": {"type": "disabled"}},
        })
        saved_cfg = json.loads((d / "config.json").read_text(encoding="utf-8"))
        assert saved_cfg["context_window"] == 555000 and saved_cfg["reasoning_effort"] == "low"

        agent = Agent(d)
        agent.start()
        assert agent.submit("hi") == ("replied", "ok")

        assert srv.paths == ["/coding/v1/chat/completions"]
        assert srv.headers[0]["authorization"] == "Bearer sk-kimi-e2e-key"
        assert "sk-moonshot-e2e-sentinel" not in json.dumps(srv.headers[0])
        wire = srv.requests[0]
        assert wire["model"] == "k3.9-future"
        assert wire["thinking"] == {"type": "enabled"} and "enable_thinking" not in wire
        assert wire["reasoning_effort"] == "low"
    finally:
        srv.close()


def test_data_aliases_limit_architecture_and_thinking_fields(monkeypatch):
    payload = {"data": [{
        "id": "m-limit",
        "limit": {"context": 7000},
        "architecture": {"input_modalities": ["image", "text", "image"]},
        "supports_thinking_type": "only",
        "reasoning_efforts": ["max", "low", "bogus", "max"],
        "default_effort": "low",
    }]}
    monkeypatch.setattr(auth, "get_json", lambda *a, **kw: payload)

    session.refresh_models("tok", KIMI_URL, providers.CHAT)

    entry = scoped_entry("m-limit")
    assert entry["context_window"] == 7000
    assert entry["input_modalities"] == ["image", "text"]
    assert entry["thinking_type"] == "only" and "thinking_mode" not in entry
    assert entry["reasoning_efforts"] == ["max", "low"]
    assert entry["default_effort"] == "low"
    assert "limit" not in entry and "architecture" not in entry and "supports_thinking_type" not in entry
    assert model_caps.lookup(CHAT, KIMI_URL, "m-limit") == entry
    assert session.model_efforts(kimi_cfg("m-limit")) == ["max", "low"]

    flat = read_cache()["models"]["m-limit"]
    assert flat["context_window"] == 7000
    for key in ("reasoning_efforts", "default_effort", "thinking_type", "thinking_mode", "reasoning",
                "input_modalities"):
        assert key not in flat, key


def test_think_efforts_alias_supplies_levels_and_default(monkeypatch):
    payload = {"data": [{
        "id": "m-think-efforts",
        "think_efforts": {"valid_efforts": ["low", "high"], "default_effort": "high"},
    }]}
    monkeypatch.setattr(auth, "get_json", lambda *a, **kw: payload)

    session.refresh_models("tok", KIMI_URL, providers.CHAT)

    entry = scoped_entry("m-think-efforts")
    assert entry["reasoning_efforts"] == ["low", "high"]
    assert entry["default_effort"] == "high"
    assert "think_efforts" not in entry
    assert model_caps.lookup(CHAT, KIMI_URL, "m-think-efforts") == entry
    assert session.model_efforts(kimi_cfg("m-think-efforts")) == ["low", "high"]


def test_reasoning_options_shapes_and_fallback(monkeypatch):
    write_cache({"efforts": {"api.kimi.ai": {
        "m-opt-empty": "low high max", "m-opt-budget": "low max"}}})
    payload = {"data": [
        {"id": "m-opt-combo",
         "reasoning_options": [{"type": "toggle"}, {"type": "effort", "values": ["max", "minimal", "high"]}]},
        {"id": "m-opt-toggle", "reasoning_options": [{"type": "toggle"}]},
        {"id": "m-opt-empty", "reasoning_options": []},
        {"id": "m-opt-budget", "reasoning_options": [{"type": "budget_tokens", "min": 1024}]},
    ]}
    monkeypatch.setattr(auth, "get_json", lambda *a, **kw: payload)

    session.refresh_models("tok", KIMI_URL, providers.CHAT)

    assert scoped_entry("m-opt-combo")["reasoning_efforts"] == ["none", "max", "high"]
    assert model_caps.lookup(CHAT, KIMI_URL, "m-opt-combo")["reasoning_efforts"] == ["none", "max", "high"]
    assert session.model_efforts(kimi_cfg("m-opt-combo")) == ["none", "max", "high"]

    assert scoped_entry("m-opt-toggle")["reasoning_efforts"] == ["none", "high"]
    assert model_caps.lookup(CHAT, KIMI_URL, "m-opt-toggle")["reasoning_efforts"] == ["none", "high"]
    assert session.model_efforts(kimi_cfg("m-opt-toggle")) == ["none", "high"]

    assert scoped_entry("m-opt-empty")["reasoning_efforts"] == []
    assert model_caps.lookup(CHAT, KIMI_URL, "m-opt-empty")["reasoning_efforts"] == []
    assert session.model_efforts(kimi_cfg("m-opt-empty")) == []

    assert "reasoning_efforts" not in scoped_entry("m-opt-budget")
    assert "reasoning_efforts" not in model_caps.lookup(CHAT, KIMI_URL, "m-opt-budget")
    assert session.model_efforts(kimi_cfg("m-opt-budget")) == ["low", "max"]


def test_openrouter_parameter_and_flag_capabilities_do_not_invent_levels(monkeypatch):
    or_url = "https://openrouter.ai/api/v1"
    monkeypatch.setattr(auth, "get_json", lambda *a, **kw: {"data": [
        {"id": "or-reasoning", "supported_parameters": ["reasoning", "tools"]},
        {"id": "or-no-reasoning", "supported_parameters": ["tools", "temperature"]},
        {"id": "or-flag-off", "supports_reasoning": False},
    ]})

    session.refresh_models("tok", or_url, providers.CHAT)

    persisted = read_cache()["sources"][f"{CHAT}|{or_url}"]["models"]
    supported = model_caps.lookup(CHAT, or_url, "or-reasoning")
    assert supported == persisted["or-reasoning"]
    assert supported["reasoning"] is True and "reasoning_efforts" not in supported

    for model in ("or-no-reasoning", "or-flag-off"):
        looked = model_caps.lookup(CHAT, or_url, model)
        assert looked == persisted[model]
        assert looked["reasoning"] is False and "reasoning_efforts" not in looked
        assert session.model_efforts({"provider": CHAT, "api_base": or_url, "model": model}) == []


@pytest.mark.parametrize("alias_fields", [
    {"think_efforts": {"valid_efforts": ["low", "high"], "default_effort": "low"}},
    {"think_efforts": {"valid_efforts": ["low", "high"]}, "default_effort": "low"},
])
def test_kimi_wire_uses_discovered_default_effort(monkeypatch, alias_fields):
    model = "k3.9-future"
    base = providers.KIMI_BASE
    monkeypatch.setattr(auth, "get_json", lambda *a, **kw: {"data": [{"id": model, **alias_fields}]})

    session.refresh_models("tok", base, providers.CHAT)

    caps = model_caps.lookup(CHAT, base, model)
    assert caps["reasoning_efforts"] == ["low", "high"] and caps["default_effort"] == "low"
    assert session.model_efforts(kimi_cfg(model)) == ["low", "high"]

    for effort in ("none", "off"):
        assert providers.chat_effort_mapping(
            effort, "api.kimi.ai", model, api_base=base, capabilities=caps,
        ) == {"thinking": {"type": "enabled"}, "reasoning_effort": "low"}

        cfg = {"provider": CHAT, "api_base": base, "model": model, "reasoning_effort": effort}
        agent = SimpleNamespace(cfg=cfg, prompt="System prompt.", items=[], tools=[], title_only=False)
        body = providers.Chat().body(agent)
        assert body["thinking"] == {"type": "enabled"}
        assert body["reasoning_effort"] == "low"


def test_partial_refresh_thinking_none_alias_clears_stale_efforts(monkeypatch):
    write_cache({"efforts": {"api.kimi.ai": {"m-flip": "low high"}}})
    replies = [
        {"data": [{"id": "m-flip", "context_length": 4096, "supports_thinking_type": "only",
                   "reasoning_efforts": ["low", "high"], "default_effort": "high"}]},
        {"data": [{"id": "m-flip", "supports_thinking_type": "none"}]},
    ]
    monkeypatch.setattr(auth, "get_json", lambda *a, **kw: replies.pop(0))

    session.refresh_models("tok", KIMI_URL, providers.CHAT)
    assert scoped_entry("m-flip")["reasoning_efforts"] == ["low", "high"]
    assert scoped_entry("m-flip")["default_effort"] == "high"

    session.refresh_models("tok", KIMI_URL, providers.CHAT)
    entry = scoped_entry("m-flip")
    assert entry["thinking_type"] == "none" and entry["context_window"] == 4096
    assert "reasoning_efforts" not in entry and "default_effort" not in entry
    assert model_caps.lookup(CHAT, KIMI_URL, "m-flip") == entry
    assert session.model_efforts(kimi_cfg("m-flip")) == []
