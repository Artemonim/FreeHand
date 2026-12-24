"""Named service profiles preserve settings, isolate discovery and never invoke model inference."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from freehand import connections, model_catalog, session
from freehand.runtime import auth
import test_workbench as wb

client = wb.client


def post(client, **data):
    return wb.post(client, "connection", **data)


def state(client):
    status, data = wb.get(client, "connections")
    assert status == 200, data
    return data


def add(client, name="Work", config=None, **extra):
    config = config or {"provider": "openai-chat", "api_base": "https://work.example/v1", "model": "custom"}
    status, data = post(client, name=name, config=config, **extra)
    assert status == 200, data
    return data["id"]


def test_read_only_migration_and_legacy_settings_are_preserved(client):
    flat = {"provider": "openai-chat", "model": "legacy", "auth": "none",
            "api_base": "http://localhost:9000/v1", "bash_timeout_s": 39, "unknown": "keep"}
    session.settings_path().write_text(json.dumps(flat), encoding="utf-8")
    before = session.settings_path().read_bytes()
    profiles = state(client)
    assert len(profiles["items"]) == 1 and profiles["active"] == "current"
    assert session.settings_path().read_bytes() == before
    cid = add(client)
    settings = session.read_settings()
    assert session.active_profile(settings)["model"] == "legacy"
    assert settings["unknown"] == "keep" and settings["bash_timeout_s"] == 39
    assert settings["connections"]["current"]["config"]["model"] == "legacy"
    assert post(client, id=cid, operation="activate")[0] == 200
    assert session.new_config(client.hub.cwd, interactive=True)["model"] == "custom"
    assert post(client, id="current", operation="activate")[0] == 200
    assert session.new_config(client.hub.cwd, interactive=True)["model"] == "legacy"


def test_same_model_in_two_connections_is_not_ambiguous(client):
    a = add(client, "A", {"provider": "openai-chat", "api_base": "https://a.example/v1", "model": "shared"},
            key="fake-a")
    b = add(client, "B", {"provider": "openai-chat", "api_base": "https://b.example/v1", "model": "shared"},
            key="fake-b")
    rows = {p["id"]: p for p in state(client)["items"]}
    assert rows[a]["config"]["api_key_env"] != rows[b]["config"]["api_key_env"]
    assert rows[a]["credential"]["source"] == "saved"
    assert "fake-a" not in json.dumps(rows) and "fake-b" not in session.settings_path().read_text()
    if os.name != "nt":
        assert (auth.home() / "auth.json").stat().st_mode & 0o777 == 0o600
    for cid, host in [(a, "a"), (b, "b"), (a, "a")]:
        assert post(client, operation="activate", id=cid)[0] == 200
        cfg = session.new_config(client.hub.cwd, interactive=True)
        assert cfg["connection_id"] == cid and cfg["api_base"] == f"https://{host}.example/v1"


def test_profile_save_and_advanced_and_cli_default_writes_stay_in_sync(client):
    cid = add(client, default=True)
    assert wb.post(client, "advanced", values={"model": "advanced", "reasoning_effort": "low"})[0] == 200
    session.save_setting("model", "cli")
    assert post(client, operation="activate", id="current")[0] == 200
    assert post(client, operation="activate", id=cid)[0] == 200
    assert session.active_profile()["model"] == "cli"
    assert session.active_profile()["reasoning_effort"] == "low"


def test_builtin_default_switch_restores_previously_saved_connection(client):
    client.hub.use_service("openrouter")
    session.save_setting("model", "my-deepseek")
    session.save_setting("request_extra", {"temperature": 0.4})
    client.hub.use_service("openai")
    assert not session.active_profile().get("request_extra")
    client.hub.use_service("openrouter")
    assert session.active_profile()["model"] == "my-deepseek"
    assert session.active_profile()["request_extra"] == {"temperature": 0.4}


def test_delete_requires_nondefault_and_keeps_shared_keys_and_sessions(client):
    cid = add(client, key="fake-key", default=True)
    sid = wb.create(client)
    before = client.hub.controller(sid).agent.cfg.copy()
    assert post(client, operation="delete", id=cid, confirm=True)[0] == 409
    assert post(client, operation="activate", id="current")[0] == 200
    assert post(client, operation="delete", id=cid)[0] == 400
    assert post(client, operation="delete", id=cid, confirm=True)[0] == 200
    assert client.hub.controller(sid).agent.cfg == before
    assert "fake-key" in auth.Store().api_keys().values()


@pytest.mark.parametrize("config", [
    {"provider": "typo"}, {"api_base": "http://remote.example/v1"},
    {"auth": "chatgpt", "api_base": "https://proxy.example/v1"},
    {"provider": "openai-chat", "auth": "chatgpt"}, {"api_key_env": "BAD NAME"},
    {"context_window": True}, {"max_output_tokens": 0},
    {"model_options": {"private": {"headers": {"secret": "not-supported"}}}},
    {"model_options": {"private": {"context_window": -1}}},
])
def test_invalid_profiles_do_not_modify_config_or_credentials(client, config):
    before = session.read_settings()
    assert post(client, name="Broken", config=config, key="fake-key")[0] == 400
    assert session.read_settings() == before
    assert "fake-key" not in auth.Store().api_keys().values()


def test_explicit_discovery_uses_selected_saved_connection_not_active_gateway(client, monkeypatch):
    session.save_setting("gateway", {"api_base": "https://gateway.example/v1", "api_key_env": "GW_KEY"})
    cfg = {"provider": "openai-chat", "api_base": "http://localhost:9000/v1", "auth": "none", "model": "local"}
    cid = add(client, "Local", cfg)
    calls = []
    monkeypatch.setattr(model_catalog, "models_now", lambda config: calls.append(config.copy()) or ["local", "other"])
    monkeypatch.setattr(model_catalog, "list_models", model_catalog.models_now)
    assert wb.post(client, "connection-models", id=cid)[1]["models"] == ["local", "other"]
    assert len(calls) == 1 and calls[0]["api_base"] == cfg["api_base"]
    assert calls[0].get("gateway") is None and calls[0]["auth"] == "none"
    assert session.active_profile()["gateway"]["api_key_env"] == "GW_KEY"


def test_discovery_errors_do_not_echo_secret_response_content(client, monkeypatch):
    cid = add(client)
    def fail(config):
        raise RuntimeError("header Bearer fake-secret")
    monkeypatch.setattr(model_catalog, "models_now", fail)
    monkeypatch.setattr(model_catalog, "list_models", model_catalog.models_now)
    status, result = wb.post(client, "connection-models", id=cid)
    assert status == 502 and "fake-secret" not in json.dumps(result)
    assert "manually" in result["error"]


def test_model_options_apply_to_new_sessions_and_switch_without_sticky_limits(client):
    cfg = {"provider": "openai-chat", "api_base": "http://localhost:9000/v1", "auth": "none", "model": "small",
           "reasoning_effort": "low", "max_output_tokens": 800,
           "model_options": {"small": {"context_window": 32000, "max_output_tokens": 300,
                                       "request_extra": {"temperature": 0.2}},
                             "large": {"context_window": 200000, "reasoning_effort": "high"}}}
    add(client, config=cfg, default=True)
    sid = wb.create(client)
    c = client.hub.controller(sid)
    assert c.agent.cfg["context_window"] == 32000 and c.agent.cfg["max_output_tokens"] == 300
    c.configure("model", "large")
    assert c.agent.cfg["context_window"] == 200000 and c.agent.cfg["max_output_tokens"] == 800
    assert c.agent.cfg["request_extra"] is None and c.agent.cfg["reasoning_effort"] == "high"
    c.configure("model", "small")
    assert c.agent.cfg["max_output_tokens"] == 300 and c.agent.cfg["reasoning_effort"] == "low"


def test_existing_session_gateway_and_discovery_cache_are_not_global(client):
    session.save_setting("gateway", {"api_base": "https://old.example/v1", "api_key_env": "OLD_KEY"})
    original = session.new_config(Path.cwd(), interactive=True)
    key = model_catalog.models_key(original)
    session.save_setting("gateway", {"api_base": "https://new.example/v1", "api_key_env": "NEW_KEY"})
    assert model_catalog.models_key(original) == key
    cid = add(client, config={"provider": "openai-chat", "auth": "none", "model": "local",
                             "api_base": "http://localhost:9000/v1"}, default=True)
    cfg = session.new_config(Path.cwd(), interactive=True)
    assert cfg.get("gateway") is None and cfg["connection_id"] == cid
    assert model_catalog.models_key(cfg) != key


def test_discovery_does_not_send_chatgpt_token_to_custom_or_api_key_connection(client, monkeypatch):
    calls = []
    monkeypatch.setattr(auth.Store, "has_login", lambda self: True)
    monkeypatch.setattr(auth.Store, "access_token", lambda self: pytest.fail("must not access ChatGPT token"))
    monkeypatch.setattr(auth, "list_models", lambda token, base: calls.append((token, base)) or [{"slug": "x"}])
    auth.Store().set_api_key("WORK_KEY", "fake-work")
    for mode, base, expected in [("auto", "https://work.example/v1", "fake-work"),
                                 ("api_key", "https://api.openai.com/v1", "fake-work"),
                                 ("none", "https://work.example/v1", None)]:
        assert model_catalog._fetch_models({"provider": "openai-responses", "api_base": base,
                                 "api_key_env": "WORK_KEY", "auth": mode}) == ["x"]
        assert calls[-1] == (expected, base)


def test_credential_source_environment_precedes_saved_and_remove_only_removes_saved(client, monkeypatch):
    monkeypatch.setenv("PROFILE_TEST_KEY", "fake-env")
    config = {"provider": "openai-chat", "api_key_env": "PROFILE_TEST_KEY", "api_base": "https://work.example/v1"}
    cid = add(client, config=config, key="fake-saved")
    assert next(p for p in state(client)["items"] if p["id"] == cid)["credential"]["source"] == "environment"
    assert post(client, id=cid, name="Work", config=config, remove_key=True)[0] == 200
    assert "PROFILE_TEST_KEY" not in auth.Store().api_keys()
    assert connections.credential(config)["source"] == "environment"


def test_selecting_model_in_old_connection_does_not_overwrite_new_default(client):
    a = add(client, "A", {"provider": "openai-chat", "api_base": "http://localhost:9001/v1", "model": "a"},
            default=True)
    sid = wb.create(client)
    b = add(client, "B", {"provider": "openai-chat", "api_base": "http://localhost:9002/v1", "model": "b"},
            default=True)
    client.hub.controller(sid).configure("model", "a-next")
    cfg = session.new_config(client.hub.cwd, interactive=True)
    assert cfg["connection_id"] == b and cfg["model"] == "b"
    assert session.read_settings()["connections"][a]["config"]["model"] == "a"


def test_current_snapshot_does_not_update_default_after_same_profile_endpoint_changes(client):
    cid = add(client, config={"provider": "openai-chat", "api_base": "http://localhost:9001/v1", "model": "old"},
              default=True)
    sid = wb.create(client)
    assert post(client, id=cid, name="Updated", config={"provider": "openai-chat", "model": "new",
                                                       "api_base": "http://localhost:9002/v1"})[0] == 200
    c = client.hub.controller(sid)
    c.configure("model", "old-only")
    assert c.agent.cfg["api_base"] == "http://localhost:9001/v1"
    assert session.active_profile()["model"] == "new"


def test_legacy_profile_activation_sets_explicit_provider(client):
    session.write_settings({"model": "custom-gpt"})
    client.hub.use_service("openrouter")
    client.hub.use_service("chatgpt")
    assert session.active_profile()["provider"] == "openai-responses"
    assert session.active_profile()["model"] == "custom-gpt"


def test_builtin_account_action_reuses_ui_saved_api_key_profile(client):
    spec = {**session.SERVICES["openrouter"], "auth": "api_key", "model": "custom-deepseek"}
    spec.pop("label")
    cid = add(client, "Saved OpenRouter", spec)
    client.hub.use_service("openrouter")
    assert session.read_settings()["active_connection"] == cid
    assert session.active_profile()["model"] == "custom-deepseek"


def test_key_failure_prevents_config_mutation_and_config_failure_is_explicit(client, monkeypatch):
    def fail(*args):
        raise OSError("fixture disk failure")
    before = session.read_settings()
    with monkeypatch.context() as m:
        m.setattr(auth.Store, "set_api_key", fail)
        status, _ = post(client, name="Fail", config={"model": "should-not-save"}, key="fake-key")
        assert status == 500 and session.read_settings() == before
    with monkeypatch.context() as m:
        m.setattr(session, "_atomic_write_json", fail)
        status, result = post(client, name="Fail", config={"model": "should-not-save"}, key="fake-key")
        assert status == 500 and "may already be saved" in result["error"]
        assert session.read_settings() == before
    assert "fake-key" in auth.Store().api_keys().values()


def test_official_endpoint_status_uses_selected_key_variable_not_builtin_row(client):
    add(client, config={"provider": "openai-responses", "api_key_env": "CUSTOM_OFFICIAL_KEY", "auth": "api_key"},
        key="fake-custom", default=True)
    status, data = client.request("/api/settings")
    assert status == 200 and data["connection_credential"]["source"] == "saved"
    assert data["connection_credential"]["variable"] == "CUSTOM_OFFICIAL_KEY"


def test_model_switch_without_overrides_preserves_explicit_session_effort(client):
    sid = wb.create(client)
    c = client.hub.controller(sid)
    c.configure("reasoning_effort", "low")
    c.configure("model", "another-model")
    assert c.agent.cfg["reasoning_effort"] == "low"


def test_saved_profile_readiness_distinguishes_missing_key_from_explicit_no_auth(client):
    config = {"provider": "openai-chat", "api_base": "http://localhost:9000/v1", "model": "local", "auth": "api_key"}
    cid = add(client, config=config, default=True)
    assert client.request("/api/state")[1]["ready"] is False
    config["auth"] = "none"
    assert post(client, id=cid, name="Local", config=config)[0] == 200
    assert client.request("/api/state")[1]["ready"] is True


def test_model_options_apply_on_a_custom_chat_connection(client):
    add(client, config={"provider": "openai-chat", "model": "claude-private",
                        "api_base": "https://chat.example/v1", "api_key_env": "GW_KEY",
                        "model_options": {"claude-private": {"context_window": 48000, "max_output_tokens": 500}}},
        default=True)
    cfg = session.new_config(client.hub.cwd, interactive=True)
    assert cfg["provider"] == "openai-chat" and cfg["context_window"] == 48000
    assert cfg["max_output_tokens"] == 500


def test_send_reasoning_setting_reaches_new_sessions(client):
    session.save_setting("send_reasoning", True)
    assert session.new_config(client.hub.cwd, interactive=True)["send_reasoning"] is True


# ---- model_options inherited from the unique matching direct connection ------------------------------------- #
@pytest.mark.parametrize("api_base", [None, "https://api.openai.com/v1/", "https://API.OPENAI.COM:443/v1"])
def test_provider_override_inherits_allowlisted_model_options_from_the_unique_official_profile(
        tmp_path, api_base):
    profile = {
        "provider": "openai-responses",
        "model": "gpt-6.3-astra",
        "model_options": {"gpt-6.3-astra": {
            "context_window": 420000, "max_output_tokens": 32000,
            "reasoning_effort": "high", "service_tier": "priority",
            "request_extra": {"temperature": 0.9},
            "api_key_env": "BAD_KEY", "auth": "none", "unknown": "value",
        }},
    }
    if api_base is not None:
        profile["api_base"] = api_base
    session.write_settings({
        "provider": "openai-chat",
        "api_base": "https://openrouter.ai/api/v1",
        "api_key_env": "OPENROUTER_API_KEY",
        "auth": "api_key",
        "model": "deepseek/deepseek-v4.1-flash",
        "connections": {"official": {"name": "OpenAI", "config": profile}},
    })
    session._atomic_write_json(auth.home() / "models.json", {"models": {
        "gpt-6.3-astra": {"context_window": 272000}}})
    cfg = session.new_config(tmp_path, interactive=True,
                             overrides={"provider": "openai-responses", "model": "gpt-6.3-astra"})
    assert cfg["context_window"] == 420000
    assert cfg["context_window"] != 272000
    assert cfg["max_output_tokens"] == 32000
    assert cfg["reasoning_effort"] == "high"
    assert cfg["service_tier"] == "priority"
    assert cfg["model_options"] == {"gpt-6.3-astra": {
        "context_window": 420000, "max_output_tokens": 32000,
        "reasoning_effort": "high", "service_tier": "priority"}}
    assert not cfg.get("request_extra")
    assert cfg["api_key_env"] == "OPENAI_API_KEY" and cfg["auth"] == "auto"


@pytest.mark.parametrize("profiles", [
    {},
    {"chat": {"name": "OpenRouter", "config": {
        "provider": "openai-chat", "api_base": "https://openrouter.ai/api/v1",
        "model_options": {"gpt-6.3-astra": {"context_window": 111}}}}},
    {"first": {"name": "A", "config": {
        "provider": "openai-responses",
        "model_options": {"gpt-6.3-astra": {"context_window": 111}}}},
     "second": {"name": "B", "config": {
        "provider": "openai-responses",
        "model_options": {"gpt-6.3-astra": {"context_window": 222}}}}},
    {"gateway": {"name": "Gateway", "config": {
        "provider": "openai-responses",
        "gateway": {"api_base": "https://gateway.example/v1", "api_key_env": "GW_KEY"},
        "model_options": {"gpt-6.3-astra": {"context_window": 333}}}}},
    {"elsewhere": {"name": "Elsewhere", "config": {
        "provider": "openai-responses", "api_base": "https://api.openai.com/v1/other",
        "model_options": {"gpt-6.3-astra": {"context_window": 444}}}}},
])
def test_ambiguous_gateway_or_off_target_profiles_do_not_supply_model_options(tmp_path, profiles):
    session.write_settings({
        "provider": "openai-chat",
        "api_base": "https://openrouter.ai/api/v1",
        "model": "deepseek/deepseek-v4.1-flash",
        "connections": profiles,
    })
    session._atomic_write_json(auth.home() / "models.json", {"models": {
        "gpt-6.3-astra": {"context_window": 272000}}})
    cfg = session.new_config(tmp_path, interactive=True,
                             overrides={"provider": "openai-responses", "model": "gpt-6.3-astra"})
    assert cfg["model_options"] == {}
    assert cfg["context_window"] == 272000


def test_explicit_connection_or_model_options_override_suppresses_profile_inheritance(tmp_path):
    session.write_settings({
        "provider": "openai-chat",
        "api_base": "https://openrouter.ai/api/v1",
        "model": "deepseek/deepseek-v4.1-flash",
        "connections": {"official": {"name": "OpenAI", "config": {
            "provider": "openai-responses", "model": "gpt-6.3-astra",
            "model_options": {"gpt-6.3-astra": {"context_window": 420000}},
        }}},
    })
    by_connection = session.new_config(tmp_path, interactive=True, overrides={
        "provider": "openai-responses", "model": "gpt-6.3-astra", "connection_id": "manual"})
    assert by_connection["model_options"] == {}
    assert by_connection["context_window"] != 420000
    explicit = session.new_config(tmp_path, interactive=True, overrides={
        "provider": "openai-responses", "model": "gpt-6.3-astra",
        "model_options": {"gpt-6.3-astra": {"context_window": 111}}})
    assert explicit["model_options"] == {"gpt-6.3-astra": {"context_window": 111}}
    assert explicit["context_window"] == 111
