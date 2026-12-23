"""Kimi Coding validation, stale-profile repair, strict read/write split and workbench HTTP endpoints."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from freehand import connections, session
from freehand.runtime import auth, providers
from freehand.workbench import WorkbenchError
from test_server import Client

CHAT = "openai-chat"
KIMI_URL = "https://api.kimi.ai/coding/v1"
KIMI_ENV = "KIMI_CODE_API_KEY"
MOONSHOT_ENV = "MOONSHOT_API_KEY"
MOONSHOT_SAVED = "sk-moonshot-saved-sentinel"
MOONSHOT_ENV_TOKEN = "sk-moonshot-env-sentinel"


def base_kimi(**overrides) -> dict:
    cfg = {"provider": CHAT, "api_base": KIMI_URL, "model": "k3.1-pro", "auth": "api_key",
           "api_key_env": KIMI_ENV}
    cfg.update(overrides)
    return cfg


def config_doc(configs: dict[str, dict], active: str) -> dict:
    return {"connections_version": connections.SCHEMA_VERSION,
            "connections": {cid: {"name": f"Profile {cid}", "config": cfg} for cid, cfg in configs.items()},
            "active_connection": active, "session_titles": "off"}


def write_doc(doc: dict) -> Path:
    path = auth.home_path() / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    return path


def read_doc() -> dict:
    return json.loads((auth.home_path() / "config.json").read_text(encoding="utf-8"))


def item_by_id(overview: dict, cid: str) -> dict:
    matches = [item for item in overview["items"] if item["id"] == cid]
    assert len(matches) == 1, (cid, [item["id"] for item in overview["items"]])
    return matches[0]


def test_valid_kimi_ids_hints_and_discovered_allowlist():
    for model in ("k3.2-flash", "k3", "k3-256k", "k3.1-pro", "k3.1-pro-highspeed", "kimi-for-coding",
                  "k3.9-future"):
        assert providers.kimi_model_problem(model, KIMI_URL) is None, model
        for auth_mode in ("api_key", "auto"):
            cfg = base_kimi(model=model, auth=auth_mode)
            assert providers.kimi_problem(cfg, "sk-kimi-token") is None, (model, auth_mode)
            assert connections.validate(cfg) == cfg, (model, auth_mode)
            connections.check_route(cfg)

    assert providers.kimi_model_problem("kimi-k3.1-pro", KIMI_URL) == "Use k3.1-pro for Kimi Coding."
    assert providers.kimi_model_problem("kimi-k3.2-flash", KIMI_URL) == "Use k3.2-flash for Kimi Coding."
    assert providers.kimi_problem(base_kimi(model="kimi-k3.1-pro"), "sk-kimi-token") == (
        "Use k3.1-pro for Kimi Coding.")
    with pytest.raises(WorkbenchError) as exc:
        connections.validate(base_kimi(model="kimi-k3.1-pro"))
    assert str(exc.value) == "Use k3.1-pro for Kimi Coding." and exc.value.status == 400
    with pytest.raises(WorkbenchError):
        connections.check_route(base_kimi(model="kimi-k3.2-flash"))

    # A discovery listing on a different endpoint does not whitelist the Moonshot spelling here.
    session._atomic_write_json(auth.home_path() / "models.json", {"sources": {
        f"{CHAT}|https://other.example/v1": {"models": {"kimi-k3.1-pro": {}}}}})
    assert providers.kimi_model_problem("kimi-k3.1-pro", KIMI_URL) is not None

    session._atomic_write_json(auth.home_path() / "models.json", {"sources": {
        f"{CHAT}|{KIMI_URL}": {"models": {"kimi-k3.1-pro": {"context_window": 131072}}}}})
    assert providers.kimi_model_problem("kimi-k3.1-pro", KIMI_URL) is None
    assert providers.kimi_problem(base_kimi(model="kimi-k3.1-pro"), "sk-kimi-token") is None
    assert connections.validate(base_kimi(model="kimi-k3.1-pro"))["model"] == "kimi-k3.1-pro"


def test_invalid_kimi_auth_rejected_with_early_credential_guard(monkeypatch):
    monkeypatch.setenv(KIMI_ENV, "sk-kimi-present-token")

    def forbidden(*args, **kwargs):
        raise AssertionError("invalid-auth Kimi path touched store, discovery or network")

    monkeypatch.setattr(auth.Store, "api_keys", forbidden)
    monkeypatch.setattr(auth, "get_json", forbidden)
    monkeypatch.setattr(providers, "_post", forbidden)

    for bad_auth in ("", False, "chatgpt", "none", "bogus"):
        cfg = base_kimi(auth=bad_auth)
        problem = providers.kimi_problem(cfg, "sk-kimi-present-token")
        assert isinstance(problem, str) and problem, bad_auth
        with pytest.raises(WorkbenchError) as v_exc:
            connections.validate(cfg)
        assert v_exc.value.status == 400
        with pytest.raises(WorkbenchError) as r_exc:
            connections.check_route(cfg)
        assert r_exc.value.status == 400
        cred = connections.credential(cfg)
        assert cred["ready"] is False and cred["saved"] is False, bad_auth


def test_moonshot_env_rejected_key_env_and_secret_never_leak(monkeypatch):
    monkeypatch.setenv(KIMI_ENV, "sk-kimi-present-token")
    monkeypatch.setenv(MOONSHOT_ENV, MOONSHOT_ENV_TOKEN)
    chat_provider = providers.get(CHAT)
    responses_provider = providers.get(providers.RESPONSES)

    for env_name in ("MOONSHOT_API_KEY", "moonshot_api_key"):
        cfg = base_kimi(api_key_env=env_name)
        assert providers.key_env(cfg, chat_provider) is None
        assert providers.key_env(cfg, responses_provider) is None

        problem = providers.kimi_problem(cfg, MOONSHOT_ENV_TOKEN)
        assert isinstance(problem, str) and KIMI_ENV in problem
        assert MOONSHOT_ENV_TOKEN not in problem and problem is not None
        token_problem = providers.kimi_problem(cfg, providers.api_key(providers.key_env(cfg, chat_provider)))
        assert isinstance(token_problem, str) and KIMI_ENV in token_problem

        for check in (connections.validate, connections.check_route):
            with pytest.raises(WorkbenchError) as exc:
                check(cfg)
            assert exc.value.status == 400 and KIMI_ENV in str(exc.value)
            assert MOONSHOT_ENV_TOKEN not in str(exc.value)

        assert connections.credential(cfg)["ready"] is False


def test_overview_repair_proposals_valid_and_legacy_profiles_untouched(monkeypatch):
    monkeypatch.setenv(KIMI_ENV, "sk-kimi-env-sentinel")
    monkeypatch.setenv(MOONSHOT_ENV, MOONSHOT_ENV_TOKEN)

    stale_cases = {
        "stale_env": (base_kimi(api_key_env=MOONSHOT_ENV), {"api_key_env": KIMI_ENV}, True),
        "stale_model": (base_kimi(model="kimi-k3.1-pro"), {"model": "k3.1-pro"}, False),
        "auth_chatgpt": (base_kimi(auth="chatgpt"), {"auth": "api_key"}, True),
        "auth_none": (base_kimi(auth="none"), {"auth": "api_key"}, True),
        "auth_false": (base_kimi(auth=False), {"auth": "api_key"}, True),
        "auth_empty": (base_kimi(auth=""), {"auth": "api_key"}, True),
        "stale_provider": (base_kimi(provider="openai-responses"), {"provider": CHAT}, False),
        "no_model": ({k: v for k, v in base_kimi().items() if k != "model"}, {"model": "k3.1-pro"}, False),
    }
    valid_cases = {
        "env_absent": {k: v for k, v in base_kimi(model="k3.2-flash").items() if k != "api_key_env"},
        "env_none": base_kimi(api_key_env=None, model="k3.2-flash"),
        "env_empty": base_kimi(api_key_env="", model="k3.2-flash"),
        "env_custom": base_kimi(api_key_env="MY_KIMI_KEY", model="k3.2-flash"),
        "auto_auth": base_kimi(auth="auto", model="k3.2-flash"),
    }
    legacy_cfg = {"provider": "anthropic", "api_base": KIMI_URL, "model": "kimi-k3.1-pro",
                  "auth": "api_key", "api_key_env": KIMI_ENV}
    configs = {cid: cfg for cid, (cfg, _, _) in stale_cases.items()}
    configs.update(valid_cases)
    configs["legacy"] = legacy_cfg
    path = write_doc(config_doc(configs, "env_custom"))
    before = path.read_bytes()

    overview = connections.overview()
    assert isinstance(overview["items"], list) and path.read_bytes() == before

    for cid, (original, expected, not_ready) in stale_cases.items():
        item = item_by_id(overview, cid)
        assert item["config"] == original
        assert "repair" in item, cid
        repair = item["repair"]
        assert isinstance(repair["message"], str) and repair["message"]
        for key, value in expected.items():
            assert repair["config"][key] == value, (cid, key)
        merged = {**item["config"], **repair["config"]}
        assert connections.validate(merged)
        assert providers.kimi_problem(merged, "sk-token") is None
        if not_ready:
            assert item["credential"]["ready"] is False, cid

    assert "KIMI_CODE_API_KEY" in item_by_id(overview, "stale_env")["repair"]["message"]
    assert "k3.1-pro" in item_by_id(overview, "stale_model")["repair"]["message"]
    assert "api_key" in item_by_id(overview, "auth_false")["repair"]["message"]

    for cid in valid_cases:
        item = item_by_id(overview, cid)
        assert "repair" not in item and item["warning"] is None, cid
    legacy_item = item_by_id(overview, "legacy")
    assert "repair" not in legacy_item and legacy_item["warning"]
    assert session.read_settings()["connections"]["auth_false"]["config"]["auth"] is False


@pytest.mark.parametrize("overrides, remove, expected_changes, key_env", [
    ({"api_key_env": MOONSHOT_ENV}, (), {"api_key_env": KIMI_ENV}, KIMI_ENV),
    ({"model": "kimi-k3.1-pro"}, (), {"model": "k3.1-pro"}, KIMI_ENV),
    ({"model": "kimi-k3.1-pro", "api_key_env": "MY_KIMI_KEY"}, (), {"model": "k3.1-pro"}, "MY_KIMI_KEY"),
    ({"auth": "chatgpt"}, (), {"auth": "api_key"}, KIMI_ENV),
    ({"auth": False}, (), {"auth": "api_key"}, KIMI_ENV),
    ({"provider": "openai-responses"}, (), {"provider": CHAT}, KIMI_ENV),
    ({}, ("model",), {"model": "k3.1-pro"}, KIMI_ENV),
])
def test_mutate_applies_repair_saves_named_key_and_preserves_moonshot(
        monkeypatch, overrides, remove, expected_changes, key_env):
    monkeypatch.delenv(KIMI_ENV, raising=False)
    monkeypatch.setenv(MOONSHOT_ENV, MOONSHOT_ENV_TOKEN)
    auth.Store().set_api_key(MOONSHOT_ENV, MOONSHOT_SAVED)

    stale = base_kimi(**overrides)
    for key in remove:
        stale.pop(key, None)
    ok_cfg = {"provider": CHAT, "api_base": "https://gateway.example/v1", "model": "m", "auth": "none"}
    path = write_doc(config_doc({"stale": stale, "ok": ok_cfg}, "ok"))

    item = item_by_id(connections.overview(), "stale")
    assert item["credential"]["ready"] is False
    assert "repair" in item
    merged = {**item["config"], **item["repair"]["config"]}
    for field, value in expected_changes.items():
        assert merged[field] == value
    assert merged["api_key_env"] == key_env

    result = connections.mutate({"operation": "save", "id": "stale", "name": "Repaired Kimi",
                                 "config": merged, "key": "sk-kimi-new"})
    assert result["ok"] is True

    keys = auth.Store().api_keys()
    assert keys.get(key_env) == "sk-kimi-new"
    if key_env != KIMI_ENV:
        assert KIMI_ENV not in keys
    assert keys.get(MOONSHOT_ENV) == MOONSHOT_SAVED
    assert os.environ[MOONSHOT_ENV] == MOONSHOT_ENV_TOKEN

    saved = read_doc()
    saved_cfg = saved["connections"]["stale"]["config"]
    assert saved_cfg["api_key_env"] == key_env and saved_cfg["auth"] == "api_key"
    assert saved_cfg["provider"] == CHAT
    assert providers.kimi_model_problem(saved_cfg["model"], KIMI_URL) is None
    assert saved["connections"]["ok"]["config"] == ok_cfg and saved["active_connection"] == "ok"
    assert MOONSHOT_SAVED not in path.read_text(encoding="utf-8")
    assert MOONSHOT_ENV_TOKEN not in path.read_text(encoding="utf-8")

    after = item_by_id(connections.overview(), "stale")
    assert "repair" not in after and after["credential"]["ready"] is True
    assert after["credential"]["variable"] == key_env


def test_http_connection_endpoints_reject_unrepaired_and_apply_repair(tmp_path, monkeypatch):
    monkeypatch.setenv(MOONSHOT_ENV, MOONSHOT_ENV_TOKEN)
    monkeypatch.delenv(KIMI_ENV, raising=False)
    client = Client(tmp_path / "project")
    try:
        auth.Store().set_api_key(MOONSHOT_ENV, MOONSHOT_SAVED)
        stale = base_kimi(api_key_env=MOONSHOT_ENV, model="kimi-k3.1-pro")
        ok_cfg = {"provider": CHAT, "api_base": "https://gateway.example/v1", "model": "m", "auth": "none"}
        path = write_doc(config_doc({"stale": stale, "ok": ok_cfg}, "ok"))
        original_bytes = path.read_bytes()

        direct_item = item_by_id(connections.overview(), "stale")
        with pytest.raises(WorkbenchError) as direct_exc:
            connections.mutate({"operation": "save", "id": "stale", "name": direct_item["name"],
                                "config": direct_item["config"], "key": "sk-direct-unrepaired"})
        assert direct_exc.value.status == 400
        assert "sk-direct-unrepaired" not in auth.Store().api_keys().values()
        assert path.read_bytes() == original_bytes

        status, overview = client.request("/api/workbench/connections")
        assert status == 200
        item = item_by_id(overview, "stale")
        assert "repair" in item

        status, err = client.request("/api/workbench/connection", {
            "operation": "save", "id": "stale", "name": item["name"], "config": item["config"],
            "key": "sk-http-unrepaired"})
        assert status == 400 and isinstance(err, dict) and "error" in err
        keys = auth.Store().api_keys()
        assert KIMI_ENV not in keys and "sk-http-unrepaired" not in keys.values()
        assert keys.get(MOONSHOT_ENV) == MOONSHOT_SAVED
        assert path.read_bytes() == original_bytes

        repaired = {**item["config"], **item["repair"]["config"]}
        status, body = client.request("/api/workbench/connection", {
            "operation": "save", "id": "stale", "name": "Kimi repaired", "config": repaired,
            "key": "sk-http-kimi"})
        assert status == 200 and body["ok"] is True

        keys = auth.Store().api_keys()
        assert keys[KIMI_ENV] == "sk-http-kimi"
        assert keys.get(MOONSHOT_ENV) == MOONSHOT_SAVED
        assert os.environ[MOONSHOT_ENV] == MOONSHOT_ENV_TOKEN

        status, after_overview = client.request("/api/workbench/connections")
        assert status == 200
        after = item_by_id(after_overview, "stale")
        assert "repair" not in after and after["credential"]["ready"] is True
        assert after["config"]["model"] == "k3.1-pro" and after["config"]["api_key_env"] == KIMI_ENV
    finally:
        client.close()


def test_strict_read_write_split_materialize_and_stale_edit_rejection():
    stale_auth = base_kimi(auth="chatgpt")
    stale_env = base_kimi(api_key_env=MOONSHOT_ENV)
    ok_cfg = base_kimi(model="k3.2-flash", reasoning_effort="low")
    path = write_doc(config_doc({"stale": stale_auth, "stale_env": stale_env, "ok": ok_cfg}, "ok"))

    loaded = session.read_settings()
    assert loaded["connections"]["stale"]["config"]["auth"] == "chatgpt"
    assert loaded["connections"]["stale_env"]["config"]["api_key_env"] == MOONSHOT_ENV

    with session.edit_settings() as data:
        data["bash_timeout_s"] = 77
    saved = read_doc()
    assert saved["bash_timeout_s"] == 77
    assert saved["connections"]["stale"]["config"] == stale_auth
    assert saved["connections"]["stale_env"]["config"] == stale_env

    with session.edit_settings() as data:
        data["connections"]["ok"]["config"]["reasoning_effort"] = "high"
    assert read_doc()["connections"]["ok"]["config"]["reasoning_effort"] == "high"
    assert read_doc()["connections"]["stale"]["config"] == stale_auth

    extra_valid = {"provider": CHAT, "api_base": "https://gateway.example/v1", "model": "m2", "auth": "none"}
    with session.edit_settings() as data:
        data["connections"]["added"] = {"name": "Added", "config": dict(extra_valid)}
    assert read_doc()["connections"]["added"]["config"] == extra_valid
    assert read_doc()["connections"]["stale"]["config"] == stale_auth

    for field, value in (("auth", "none"), ("model", "kimi-k3.2-flash")):
        before = path.read_bytes()
        with pytest.raises(session.SettingsError):
            with session.edit_settings() as data:
                data["connections"]["stale"]["config"][field] = value
        assert path.read_bytes() == before
        assert session.read_settings()["connections"]["stale"]["config"] == stale_auth

    raw = read_doc()
    with pytest.raises(WorkbenchError):
        connections.materialize(raw)
    repaired_view = connections.materialize(raw, repair_kimi_auth=True)
    assert repaired_view["connections"]["stale"]["config"]["auth"] == "chatgpt"

    with pytest.raises(WorkbenchError):
        connections.check_route(stale_auth)
    with pytest.raises(WorkbenchError):
        connections.check_route(stale_env)

    before = path.read_bytes()
    for cid, req_model in (("stale", None), ("stale", "k3.2-flash"), ("stale_env", None)):
        req = {"operation": "activate", "id": cid}
        if req_model is not None:
            req["model"] = req_model
        with pytest.raises(WorkbenchError) as exc:
            connections.mutate(req)
        assert exc.value.status == 400 and path.read_bytes() == before
    assert session.read_settings()["active_connection"] == "ok"


def test_model_less_activation_and_default_provider_switch_strictness():
    ok_cfg = base_kimi(model="k3.2-flash", reasoning_effort="high")
    model_less = {k: v for k, v in base_kimi().items() if k != "model"}
    broken_model = base_kimi(model="kimi-k3.1-pro")
    broken_env = base_kimi(api_key_env=MOONSHOT_ENV)
    broken_chatgpt = base_kimi(auth="chatgpt")
    path = write_doc(config_doc({
        "ok": ok_cfg, "model_less": model_less, "broken_model": broken_model,
        "broken_env": broken_env, "broken_chatgpt": broken_chatgpt,
    }, "ok"))

    result = connections.mutate({"operation": "activate", "id": "model_less", "model": "k3.2-flash"})
    assert result["ok"] is True
    saved = read_doc()
    assert saved["active_connection"] == "model_less"
    assert saved["connections"]["model_less"]["config"] == {
        "provider": CHAT, "api_base": KIMI_URL, "auth": "api_key", "api_key_env": KIMI_ENV,
        "model": "k3.2-flash"}
    assert saved["connections"]["ok"]["config"] == ok_cfg

    before = path.read_bytes()
    bad_activations = [
        {"operation": "activate", "id": "model_less", "model": "kimi-k3.1-pro"},
        {"operation": "activate", "id": "broken_model"},
        {"operation": "activate", "id": "broken_env", "model": "k3.2-flash"},
    ]
    for req in bad_activations:
        with pytest.raises(WorkbenchError) as exc:
            connections.mutate(req)
        assert exc.value.status == 400 and path.read_bytes() == before
    assert session.read_settings()["active_connection"] == "model_less"

    # Unrelated broken profiles do not block valid default-provider switches, including preset switching.
    session.set_default_provider(CHAT, {"api_base": KIMI_URL, "api_key_env": KIMI_ENV, "model": "k3.1-pro"})
    active = session.active_profile()
    assert active["api_base"] == KIMI_URL and active["api_key_env"] == KIMI_ENV
    connections.check_route(active)

    session.set_default_provider(CHAT, {"api_base": KIMI_URL, "api_key_env": "MY_OTHER_KIMI_KEY",
                                        "model": "k3.1-pro"})
    fresh = session.active_profile()
    assert fresh["model"] == "k3.1-pro" and fresh["api_key_env"] == "MY_OTHER_KIMI_KEY"

    session.set_default_provider(providers.RESPONSES, {"model": "gpt-6.1-sol", "api_key_env": "OPENAI_API_KEY"})
    assert session.active_profile()["provider"] == providers.RESPONSES
    raw_after_switches = path.read_bytes()
    after_doc = read_doc()
    assert after_doc["connections"]["broken_chatgpt"]["config"] == broken_chatgpt
    assert after_doc["connections"]["broken_env"]["config"] == broken_env

    keys_before = dict(auth.Store().api_keys())
    with pytest.raises(session.SettingsError):
        session.set_default_provider(CHAT, {
            "api_base": KIMI_URL, "api_key_env": KIMI_ENV, "model": "kimi-k3.1-pro", "auth": "api_key",
        }, credential=(KIMI_ENV, "sk-must-not-be-written"))
    assert auth.Store().api_keys() == keys_before
    assert "sk-must-not-be-written" not in auth.Store().api_keys().values()
    assert path.read_bytes() == raw_after_switches

    raw = read_doc()
    target = {"api_base": KIMI_URL, "api_key_env": KIMI_ENV, "model": "k3.1-pro", "auth": "api_key"}
    with pytest.raises(ValueError):
        connections.switch_provider(raw, CHAT, target)
    updated, _ = connections.switch_provider(raw, CHAT, target, normalized=True)
    assert updated["active_connection"] in updated["connections"]
    connections.check_route(session.active_profile(updated))
    assert path.read_bytes() == raw_after_switches
