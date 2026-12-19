"""A provider's own API key (OPENAI_API_KEY, ANTHROPIC_API_KEY) is only sent to that provider's own address.

An address set for another service gets a key only when the config names the variable that holds it.
"""
from __future__ import annotations

import argparse
import json

import pytest

from fake_providers import FakeChat
from fakes import FakeResponses, say
from freehand import cli, connections, session, ui
from freehand.runtime import auth, providers
from freehand.runtime.agent import Agent

OPENAI, ANTHROPIC, OTHER = "sk-openai-made-up", "sk-ant-made-up", "sk-other-made-up"


@pytest.fixture()
def keys(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", OPENAI)
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANTHROPIC)
    monkeypatch.setenv("OTHER_API_KEY", OTHER)


def turn(tmp_path, **overrides):
    d = session.create(tmp_path, interactive=True, overrides=overrides)
    agent = Agent(d)
    agent.start()
    return d, agent.submit("hi")


@pytest.mark.parametrize("where", ["environment", "saved"])
def test_a_chat_address_set_by_hand_is_not_sent_the_openai_key(tmp_path, monkeypatch, where):
    if where == "environment":
        monkeypatch.setenv("OPENAI_API_KEY", OPENAI)
    else:
        auth.Store().set_api_key("OPENAI_API_KEY", OPENAI)
    srv = FakeChat([{"content": "ok"}])
    try:
        d, result = turn(tmp_path, provider="openai-chat", api_base=srv.url, model="some-model")
    finally:
        srv.close()
    assert result == ("replied", "ok")                       # a local server that needs no key still answers
    assert "authorization" not in srv.headers[0] and OPENAI not in json.dumps(srv.headers)
    assert json.loads((d / "config.json").read_text())["api_key_env"] is None


def test_the_key_named_for_an_address_is_the_one_it_is_sent(tmp_path, keys):
    srv = FakeChat([{"content": "ok"}])
    try:
        turn(tmp_path, provider="openai-chat", api_base=srv.url, model="some-model", api_key_env="OTHER_API_KEY")
    finally:
        srv.close()
    assert srv.headers[0]["authorization"] == f"Bearer {OTHER}"


def test_openai_key_named_on_purpose_for_another_address_is_sent(tmp_path, keys):
    # e.g. a proxy in front of OpenAI: the person said which key, so it is theirs to send
    srv = FakeChat([{"content": "ok"}])
    try:
        turn(tmp_path, provider="openai-chat", api_base=srv.url, model="some-model", api_key_env="OPENAI_API_KEY")
    finally:
        srv.close()
    assert srv.headers[0]["authorization"] == f"Bearer {OPENAI}"


def test_a_responses_address_set_by_hand_is_not_sent_the_openai_key(tmp_path, keys):
    srv = FakeResponses([[say("ok")]])
    try:
        d, result = turn(tmp_path, api_base=srv.url)
    finally:
        srv.close()
    assert result == ("replied", "ok")
    assert not [h for h in srv.headers if "Authorization" in h]
    assert json.loads((d / "config.json").read_text())["api_key_env"] is None


def test_a_session_saved_by_an_older_version_without_a_key_name_does_not_fall_back_to_the_openai_key(tmp_path, keys):
    srv = FakeChat([{"content": "ok"}])
    try:
        d = session.create(tmp_path, interactive=True, overrides={"provider": "openai-chat", "api_base": srv.url,
                                                                 "model": "some-model"})
        cfg = json.loads((d / "config.json").read_text())
        del cfg["api_key_env"]                               # the runtime's default used to stand in for it
        (d / "config.json").write_text(json.dumps(cfg))
        agent = Agent(d)
        agent.start()
        agent.submit("hi")
    finally:
        srv.close()
    assert "authorization" not in srv.headers[0]


@pytest.mark.parametrize("name, key_env", [("openai-responses", "OPENAI_API_KEY"),
                                           ("anthropic", "ANTHROPIC_API_KEY")])
def test_the_providers_own_address_keeps_its_own_key(tmp_path, name, key_env):
    prov = providers.get(name)
    for cfg in ({}, {"api_base": prov.api_base}, {"api_base": prov.api_base + "/"}):
        assert providers.key_env(cfg, prov) == key_env
    assert providers.key_env({"api_base": "https://gateway.example/v1"}, prov) is None
    assert providers.key_env({"api_base": "https://gateway.example/v1", "api_key_env": "GATEWAY_KEY"},
                             prov) == "GATEWAY_KEY"
    assert session.new_config(tmp_path, interactive=True, overrides={"provider": name})["api_key_env"] == key_env
    assert session.new_config(tmp_path, interactive=True, overrides={
        "provider": name, "api_base": "https://gateway.example/v1"})["api_key_env"] is None


def test_chat_completions_has_no_address_of_its_own_so_no_key_of_its_own():
    chat = providers.get(providers.CHAT)
    assert providers.key_env({"api_base": "https://api.openai.com/v1"}, chat) is None
    assert providers.key_env({}, chat) is None


def test_a_rejected_request_that_carried_no_key_says_how_to_name_one(tmp_path, keys):
    srv = FakeChat([("error", 401, {"error": {"message": "missing bearer token"}})])
    try:
        _d, (status, said) = turn(tmp_path, provider="openai-chat", api_base=srv.url, model="some-model")
    finally:
        srv.close()
    assert status == "error" and "none was sent" in said and "--api-key-env" in said
    assert "OPENAI_API_KEY" not in said and "did not accept" not in said


def test_listing_models_at_another_address_does_not_send_the_openai_key(keys, monkeypatch, capsys):
    asked = []
    monkeypatch.setattr(auth, "get_json", lambda url, token, **kw: asked.append((token, url)) or {"data": []})
    session.save_setting("provider", "openai-chat")
    session.save_setting("api_base", "https://models.example/v1")
    cli.cmd_models(argparse.Namespace(provider=None, sync=False))
    assert asked and asked[0] == (None, "https://models.example/v1/models")
    session.save_setting("api_key_env", "OTHER_API_KEY")
    cli.cmd_models(argparse.Namespace(provider=None, sync=False))
    assert asked[-1] == (OTHER, "https://models.example/v1/models")
    capsys.readouterr()


def test_a_saved_connection_to_another_address_does_not_borrow_the_openai_key(tmp_path, keys):
    session.save_setting("connections", {"local": {"name": "Local", "config": {
        "provider": "openai-chat", "api_base": "http://127.0.0.1:9/v1", "model": "some-model"}}})
    cfg = connections.picker_config("local", tmp_path)
    assert cfg["api_key_env"] is None
    status = connections.credential(cfg)
    assert status["variable"] == "" and not status["ready"]


@pytest.mark.parametrize("overrides, shown", [
    ({"api_base": "http://127.0.0.1:4000/v1"}, "No API key via 127.0.0.1:4000: --api-key-env names one"),
    ({"provider": "anthropic", "api_base": "http://127.0.0.1:4000"},
     "Anthropic API · no API key via 127.0.0.1:4000: --api-key-env names one"),
    ({"api_base": "http://127.0.0.1:4000/v1", "api_key_env": "OPENAI_API_KEY"},
     "Using OPENAI_API_KEY in the environment via 127.0.0.1:4000"),
    ({}, "Using OPENAI_API_KEY in the environment"),
])
def test_the_banner_does_not_name_a_key_that_is_not_sent(tmp_path, keys, overrides, shown):
    agent = Agent(session.create(tmp_path, interactive=True, overrides=overrides))
    agent.start()
    assert ui.plan_text(agent) == shown


def test_a_key_typed_for_another_address_is_not_saved_over_the_openai_key(keys):
    auth.Store().set_api_key("OPENAI_API_KEY", OPENAI)
    custom = {"provider": "openai-chat", "api_base": "https://models.example/v1", "model": "some-model"}
    saved = connections.mutate({"operation": "save", "name": "Example", "key": OTHER, "config": custom})
    kept = auth.Store().api_keys()
    assert kept["OPENAI_API_KEY"] == OPENAI                  # a connection of its own keeps a key of its own
    assert kept[f"FREEHAND_CONNECTION_{saved['id'].upper()}_API_KEY"] == OTHER
    # the settings in use have no name of their own to save it under: asked for, not borrowed from OpenAI
    with pytest.raises(connections.WorkbenchError, match="Name the environment variable"):
        connections.mutate({"operation": "save", "id": "current", "name": "Current", "key": OTHER, "config": custom})
    assert auth.Store().api_keys()["OPENAI_API_KEY"] == OPENAI


# ---- switching provider or address never carries another service's credentials or limits ------------------- #
def openrouter_settings(**extra):
    return {
        "provider": "openai-chat",
        "api_base": "https://openrouter.ai/api/v1",
        "api_key_env": "OPENROUTER_API_KEY",
        "auth": "api_key",
        "model": "deepseek/deepseek-v4.1-flash",
        "request_extra": {"temperature": 0.4},
        "context_window": 200000,
        "max_output_tokens": 8000,
        "service_tier": "priority",
        "model_options": {"deepseek/deepseek-v4.1-flash": {"context_window": 123456}},
        **extra,
    }


def test_provider_override_clears_inherited_connection_credentials_and_limits(tmp_path):
    session.write_settings(openrouter_settings())
    cfg = session.new_config(tmp_path, interactive=True, overrides={"provider": "openai-responses"})
    assert cfg["provider"] == "openai-responses"
    assert cfg["api_key_env"] == "OPENAI_API_KEY" and cfg["api_key_env"] != "OPENROUTER_API_KEY"
    assert cfg["auth"] == "auto"
    assert not cfg.get("request_extra")
    assert not cfg.get("max_output_tokens") and not cfg.get("service_tier")
    assert cfg["model_options"] == {}
    assert cfg["context_window"] not in (200000, 123456)
    assert cfg["model_defaults"]["context_window"] is None


def test_api_base_change_within_provider_drops_every_inherited_setting_on_the_request_path(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-openrouter-made-up")
    session.write_settings(openrouter_settings())
    srv = FakeChat([{"content": "ok"}])
    try:
        d = session.create(tmp_path, interactive=True, overrides={"api_base": srv.url, "model": "some-model"})
        cfg = json.loads((d / "config.json").read_text())
        assert cfg["api_base"] == srv.url and cfg["model"] == "some-model"
        assert cfg["api_key_env"] is None
        assert cfg["auth"] == "auto"
        assert not cfg.get("request_extra")
        assert cfg["model_options"] == {}
        assert cfg["context_window"] is None
        assert not cfg.get("max_output_tokens") and not cfg.get("service_tier")
        agent = Agent(d)
        agent.start()
        assert agent.submit("hi") == ("replied", "ok")
    finally:
        srv.close()
    assert "authorization" not in srv.headers[0]
    assert "sk-openrouter-made-up" not in json.dumps(srv.headers)


def test_redirected_gateway_clears_gateway_accounts_credentials_and_limits(tmp_path):
    session.write_settings({
        "provider": "openai-responses",
        "model": "fixture-gw-model",
        "auth": "api_key",
        "api_key_env": "GATEWAY_KEY",
        "gateway": {"api_base": "https://gateway.example/v1", "api_key_env": "GATEWAY_KEY",
                    "accounts": {"gw-": "team"}},
        "request_extra": {"temperature": 0.4},
        "context_window": 300000,
        "max_output_tokens": 4000,
        "service_tier": "priority",
        "model_options": {"fixture-gw-model": {"context_window": 123456}},
    })
    cfg = session.new_config(tmp_path, interactive=True, overrides={"api_base": "https://direct.example/v1"})
    assert cfg["api_base"] == "https://direct.example/v1"
    assert cfg["gateway"] is None and "accounts" not in cfg
    assert cfg["api_key_env"] is None and cfg["auth"] == "auto"
    assert not cfg.get("request_extra")
    assert cfg["model_options"] == {}
    assert cfg["context_window"] not in (300000, 123456)
    assert cfg["model_defaults"]["context_window"] is None
    assert not cfg.get("max_output_tokens") and not cfg.get("service_tier")


def test_leaving_a_gateway_by_provider_override_clears_gateway_and_inherits_direct_profile_limits(tmp_path):
    session.write_settings({
        "provider": "openai-responses",
        "model": "fixture-gw-model",
        "api_base": "https://gateway.example/v1",
        "auth": "api_key",
        "api_key_env": "GATEWAY_KEY",
        "gateway": {"api_base": "https://gateway.example/v1", "api_key_env": "GATEWAY_KEY",
                    "accounts": {"gw-": "team"}},
        "request_extra": {"temperature": 0.4},
        "context_window": 300000,
        "max_output_tokens": 4000,
        "service_tier": "priority",
        "model_options": {"fixture-gw-model": {"context_window": 123456}},
        "connections": {"official": {"name": "OpenAI", "config": {
            "provider": "openai-responses",
            "model": "gpt-6.3-astra",
            "model_options": {"gpt-6.3-astra": {
                "context_window": 420000, "max_output_tokens": 32000,
                "reasoning_effort": "high", "service_tier": "priority",
                "request_extra": {"temperature": 0.9},
                "api_key_env": "BAD_KEY", "auth": "none", "unknown": "value"}}},
        }},
    })
    session._atomic_write_json(auth.home() / "models.json", {"models": {
        "gpt-6.3-astra": {"context_window": 272000}}})
    cfg = session.new_config(tmp_path, interactive=True,
                             overrides={"provider": "openai-responses", "model": "gpt-6.3-astra"})
    assert cfg["gateway"] is None and "accounts" not in cfg
    assert cfg["provider"] == "openai-responses" and cfg["model"] == "gpt-6.3-astra"
    assert cfg["api_base"] == providers.get(providers.RESPONSES).api_base
    assert cfg["api_base"] != "https://gateway.example/v1"
    assert cfg["api_key_env"] == "OPENAI_API_KEY" and cfg["api_key_env"] != "GATEWAY_KEY"
    assert cfg["auth"] == "auto"
    assert not cfg.get("request_extra")
    assert cfg["context_window"] == 420000
    assert cfg["max_output_tokens"] == 32000
    assert cfg["reasoning_effort"] == "high"
    assert cfg["service_tier"] == "priority"
    assert cfg["model_options"] == {"gpt-6.3-astra": {
        "context_window": 420000, "max_output_tokens": 32000,
        "reasoning_effort": "high", "service_tier": "priority"}}


def test_explicit_overrides_are_kept_verbatim_over_any_connection_switch(tmp_path):
    session.write_settings(openrouter_settings())
    cfg = session.new_config(tmp_path, interactive=True, overrides={
        "provider": "openai-chat",
        "api_base": "https://foreign.example/v1",
        "api_key_env": "EXPLICIT_KEY",
        "auth": "api_key",
        "context_window": 123456,
        "model_options": {"custom-model": {"context_window": 222222}},
        "model": "custom-model",
    })
    assert cfg["api_base"] == "https://foreign.example/v1"
    assert cfg["api_key_env"] == "EXPLICIT_KEY"
    assert cfg["auth"] == "api_key"
    assert cfg["context_window"] == 123456
    assert cfg["model_options"] == {"custom-model": {"context_window": 222222}}


@pytest.mark.parametrize("base", [
    "https://models.example/v1/",
    "https://MODELS.EXAMPLE/v1",
    "https://models.example:443/v1",
])
def test_equivalent_normalized_api_base_keeps_inherited_key_and_settings(tmp_path, base):
    session.write_settings({
        "provider": "openai-chat",
        "api_base": "https://models.example/v1",
        "api_key_env": "PRESET_KEY",
        "auth": "api_key",
        "model": "some-model",
        "request_extra": {"temperature": 0.3},
        "context_window": 64000,
        "max_output_tokens": 2000,
        "service_tier": "priority",
        "model_options": {"some-model": {"max_output_tokens": 500}},
    })
    cfg = session.new_config(tmp_path, interactive=True, overrides={"api_base": base})
    assert cfg["api_key_env"] == "PRESET_KEY"
    assert cfg["auth"] == "api_key"
    assert cfg["request_extra"] == {"temperature": 0.3}
    assert cfg["context_window"] == 64000
    assert cfg["max_output_tokens"] == 500
    assert cfg["service_tier"] == "priority"
    assert cfg["model_options"] == {"some-model": {"max_output_tokens": 500}}


DEFAULT_CHAT_EXTRA = {"service_tier": "flex", "provider": {"only": ["DeepInfra"]}, "temperature": 0.2}


def chat_parent_settings(connections):
    """Active ChatGPT Responses settings with saved Chat connections, as a parent session leaves them."""
    return {
        "provider": "openai-responses",
        "api_base": "https://api.openai.com/v1",
        "auth": "chatgpt",
        "model": "gpt-6.3-astra",
        "connections": connections,
    }


def chat_profile(url, **extra):
    return {"name": "OpenRouter", "config": {
        "provider": "openai-chat", "api_base": url + "/", "api_key_env": "OPENROUTER_API_KEY",
        "auth": "api_key", "model": "some/model", **extra}}


@pytest.fixture()
def chat_server():
    srv = FakeChat([{"content": "ok"}])
    try:
        yield srv
    finally:
        srv.close()


def chat_child_body(tmp_path, srv, profiles, **overrides):
    """Run a child turn against saved Chat profiles and return the JSON body it sent."""
    session.write_settings(chat_parent_settings(profiles))
    d = session.create(tmp_path, interactive=True, overrides={
        "provider": "openai-chat", "api_base": srv.url, "model": "some/model", **overrides})
    agent = Agent(d)
    agent.start()
    assert agent.submit("hi")[0] == "replied"
    return srv.requests[0]


@pytest.mark.parametrize("profile, explicit, expected, absent", [
    pytest.param(
        {"request_extra": DEFAULT_CHAT_EXTRA}, {},
        {"service_tier": "flex", "provider": {"only": ["DeepInfra"]}, "temperature": 0.2}, (),
        id="connection_default",
    ),
    pytest.param(
        {"request_extra": DEFAULT_CHAT_EXTRA, "model_options": {"some/model": {"request_extra": {
            "service_tier": "default", "provider": {"only": ["Other"]}}}}},
        {}, {"service_tier": "default", "provider": {"only": ["Other"]}}, ("temperature",),
        id="model_override_replaces_default",
    ),
    pytest.param(
        {"request_extra": DEFAULT_CHAT_EXTRA}, {"request_extra": {"temperature": 0.9}},
        {"temperature": 0.9}, ("service_tier", "provider"),
        id="explicit_child_wins",
    ),
])
def test_chat_child_session_inherits_its_connections_request_extra_in_the_request_body(
        tmp_path, chat_server, profile, explicit, expected, absent):
    body = chat_child_body(
        tmp_path, chat_server, {"openrouter": chat_profile(chat_server.url, **profile)}, **explicit)
    for field, value in expected.items():
        assert body.get(field) == value
    for field in absent:
        assert field not in body


@pytest.mark.parametrize("case", ["foreign_endpoint", "ambiguous_connection"])
def test_chat_child_does_not_inherit_request_extra_from_an_unmatched_or_ambiguous_profile(
        tmp_path, chat_server, case):
    if case == "foreign_endpoint":
        profiles = {"other": chat_profile(
            chat_server.url, api_base=chat_server.url + "/v1", request_extra=DEFAULT_CHAT_EXTRA)}
    else:
        profiles = {"first": chat_profile(chat_server.url, request_extra={"service_tier": "flex"}),
                    "second": chat_profile(
                        chat_server.url, request_extra={"provider": {"only": ["DeepInfra"]}})}
    body = chat_child_body(tmp_path, chat_server, profiles)
    assert "service_tier" not in body and "provider" not in body and "temperature" not in body


# ---- cmd_check sends a preset key only to that preset's own host and valid endpoint ------------------------ #
OPENROUTER_KEY = "sk-openrouter-fixture"
AZURE_KEY = "sk-azure-fixture"
FOUNDRY_KEY = "sk-foundry-fixture"
BEDROCK_KEY = "sk-bedrock-fixture"


@pytest.fixture()
def service_keys(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", OPENROUTER_KEY)
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", AZURE_KEY)
    monkeypatch.setenv("ANTHROPIC_FOUNDRY_API_KEY", FOUNDRY_KEY)
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", BEDROCK_KEY)
    monkeypatch.setenv("OTHER_API_KEY", OTHER)
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)


class _StopCheck(BaseException):
    pass


@pytest.fixture()
def check_capture(monkeypatch):
    calls = []

    def capture(token, api_base, provider=providers.RESPONSES, timeout=60):
        calls.append({"token": token, "api_base": api_base, "provider": provider})
        raise _StopCheck()

    monkeypatch.setattr(session, "refresh_models", capture)
    return calls


def run_check(calls, **kwargs):
    args = argparse.Namespace(service=kwargs.pop("service", None), model=None, effort="low", **kwargs)
    with pytest.raises(_StopCheck):
        cli.cmd_check(args)
    return calls[-1]


def test_check_preset_key_follows_only_the_openrouter_address(check_capture, service_keys):
    got = run_check(check_capture, service="openrouter")
    assert got["provider"] == providers.CHAT
    assert got["api_base"] == "https://openrouter.ai/api/v1"
    assert got["token"] == OPENROUTER_KEY
    got = run_check(check_capture, service="openrouter", api_base="https://OPENROUTER.AI:443/api/v1/")
    assert got["token"] == OPENROUTER_KEY
    assert got["api_base"] == "https://OPENROUTER.AI:443/api/v1/"
    got = run_check(check_capture, service="openrouter", api_base="https://evil.example/v1")
    assert got["token"] == ""
    got = run_check(check_capture, service="openrouter", api_base="https://openrouter.ai.evil.com/api/v1")
    assert got["token"] == ""


def test_check_explicit_key_variable_wins_or_suppresses_the_preset_key(check_capture, service_keys):
    got = run_check(check_capture, service="openrouter", api_key_env="OTHER_API_KEY")
    assert got["token"] == OTHER
    got = run_check(check_capture, service="openrouter", api_key_env="")
    assert got["token"] == ""


@pytest.mark.parametrize(("service", "api_base", "provider", "key"), [
    ("azure", "https://contoso.openai.azure.com/openai/v1", providers.RESPONSES, AZURE_KEY),
    ("azure", "https://CONTOSO.OpenAI.Azure.com:443/openai/v1/", providers.RESPONSES, AZURE_KEY),
    ("azure-claude", "https://contoso.services.ai.azure.com/anthropic", providers.ANTHROPIC, FOUNDRY_KEY),
    ("azure-claude", "https://CONTOSO.services.ai.azure.com:443/anthropic/", providers.ANTHROPIC,
     FOUNDRY_KEY),
    ("bedrock", "https://bedrock-runtime.eu-west-1.amazonaws.com/anthropic", providers.ANTHROPIC, BEDROCK_KEY),
    ("bedrock", "https://BEDROCK-RUNTIME.eu-west-1.amazonaws.com:443/anthropic/", providers.ANTHROPIC,
     BEDROCK_KEY),
])
def test_check_templated_presets_send_their_key_to_their_own_host_and_any_region(
        service, api_base, provider, key, check_capture, service_keys):
    got = run_check(check_capture, service=service, api_base=api_base)
    assert got["provider"] == provider
    assert got["token"] == key


@pytest.mark.parametrize(("service", "api_base"), [
    ("azure", "https://contoso.openai.azure.com.evil.com/openai/v1"),
    ("azure", "http://contoso.openai.azure.com/openai/v1"),
    ("azure", "https://contoso.openai.azure.com/other/v1"),
    ("azure-claude", "https://contoso.services.ai.azure.com.evil.com/anthropic"),
    ("azure-claude", "http://contoso.services.ai.azure.com/anthropic"),
    ("azure-claude", "https://contoso.services.ai.azure.com/other"),
    ("bedrock", "https://bedrock-runtime.eu-west-1.amazonaws.com.evil.com/anthropic"),
    ("bedrock", "http://bedrock-runtime.eu-west-1.amazonaws.com/anthropic"),
    ("bedrock", "https://bedrock-runtime.eu-west-1.amazonaws.com/other"),
])
def test_check_templated_presets_never_send_their_key_to_lookalikes_http_or_other_paths(
        service, api_base, check_capture, service_keys):
    got = run_check(check_capture, service=service, api_base=api_base)
    assert got["token"] == ""
