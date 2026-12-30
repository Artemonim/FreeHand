"""Subagent route-policy selection, provider denial, resume proofs and env propagation tests."""
from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest

from fakes import signed_in_store
from freehand.runtime import route_policy, subagent
import test_route_policy as h

relay = h.relay


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    h.clear_policy_env(monkeypatch)
    h.set_stub(monkeypatch)


def _freehand_timeout_agent(tmp_path, relay, monkeypatch, isolated_home, route_args, *,
                            route_model="deepseek-chat", disk_config=None, name="session"):
    models = {"route": {"provider": "Freehand", "model": route_model, "provider_args": route_args}}
    cfg = h.relay_config(relay.script, models, default_model="route", auto_background=False)
    agent = h.make_agent(tmp_path, cfg, name=name, auth="none")
    sid = uuid.uuid4().hex
    work = Path(agent.cfg["workdir"]).resolve()
    h.write_child_session_tree(isolated_home, sid, work, model=route_model, config=disk_config)
    h.set_stub(monkeypatch, SCENARIO="none", SESSION_ID=sid, REPORT_EXIT="124", REPORT_JSON=json.dumps({
        "status": "failed", "session_id": sid, "timeout_kind": "wall", "resume_hint": "",
    }))
    first = h.invoke(agent, {"description": "Start", "prompt": "initial", "model": "route",
                             "mode": "read_only"}, "initial")
    assert first["status"] == "timed_out" and first["resume_id"]
    h.set_stub(monkeypatch, SCENARIO="none")
    return agent, first["resume_id"], sid, work


@pytest.mark.parametrize("corrupt", [
    pytest.param(h.DEEP_JSON, id="deep-nested"),
    pytest.param("{", id="invalid-json"),
])
def test_corrupt_home_config_fails_closed_without_recursion(
        tmp_path, relay, isolated_home, corrupt):
    """A corrupt home config must not crash or be treated as a proven default OpenAI destination."""
    isolated_home.mkdir(parents=True, exist_ok=True)
    (isolated_home / "config.json").write_text(corrupt, encoding="utf-8")
    models = {"route": {"provider": "Freehand", "model": "some-model", "deny_providers": ["openrouter"]}}
    agent = h.make_agent(tmp_path, h.relay_config(relay.script, models, default_model="route"))
    assert subagent.available(agent) is False
    result = h.invoke(agent, {"description": "Inspect", "prompt": "check", "model": "route"})
    assert result["status"] == "error"
    assert h.traces(relay) == []


@pytest.mark.parametrize("where", ["provider_args", "mode_args"])
def test_resume_refuses_retained_openai_model_override(
        tmp_path, relay, monkeypatch, isolated_home, where):
    """A route --model override retained on resume must be denied pre-launch under deny_providers openai."""
    base = ["--provider", "openai-responses", "--api-base", "https://api.deepseek.com/v1", "--auth", "api_key"]
    override = ["--model", "openai/gpt-4o"]
    if where == "provider_args":
        args, mode_args = [*base, *override], None
    else:
        args, mode_args = base, {"read_only": override}
    models = {"route": {"provider": "Freehand", "model": "deepseek-chat", "provider_args": args}}
    if mode_args:
        models["route"]["mode_args"] = mode_args
    cfg = h.relay_config(relay.script, models, default_model="route", auto_background=False)
    agent = h.make_agent(tmp_path, cfg, auth="none")
    sid = uuid.uuid4().hex
    work = Path(agent.cfg["workdir"]).resolve()
    h.write_child_session_tree(isolated_home, sid, work, model="deepseek-chat")
    h.set_stub(monkeypatch, SCENARIO="none", SESSION_ID=sid, REPORT_EXIT="124", REPORT_JSON=json.dumps({
        "status": "failed", "session_id": sid, "timeout_kind": "wall", "resume_hint": "",
    }))
    first = h.invoke(agent, {"description": "Start", "prompt": "initial", "model": "route"}, "initial")
    assert first["status"] == "timed_out" and first["resume_id"]
    resume_id = first["resume_id"]
    h.set_stub(monkeypatch, SCENARIO="none")
    before = len(h.traces(relay))
    allowed = h.invoke(agent, {"description": "Continue", "prompt": "continue",
                               "resume_id": resume_id}, "resume-allowed")
    assert allowed["status"] == "ok" and len(h.traces(relay)) == before + 1
    resume_traces = [trace for trace in h.traces(relay) if trace["prompt"].endswith("continue\n")]
    assert len(resume_traces) == 1
    recorded = resume_traces[0]
    assert recorded["resume"] == sid
    assert "openai/gpt-4o" in recorded["provider_args"]
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, '["openai"]')
    before = len(h.traces(relay))
    denied = h.invoke(agent, {"description": "Continue", "prompt": "denied",
                              "resume_id": resume_id}, "resume-denied")
    assert denied["status"] == "error"
    assert len(h.traces(relay)) == before


def test_allowed_models_filters_schema_and_requires_explicit_route(tmp_path, relay, monkeypatch):
    """allowed_models env narrows schema and rejects default/omitted/disallowed routes before launch."""
    models = {"route-alpha": {"provider": "Pi", "model": "pi/alpha"},
              "route-beta": {"provider": "Pi", "model": "pi/beta"}}
    agent = h.make_agent(tmp_path, h.relay_config(relay.script, models, default_model="route-alpha"))
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_ALLOWED_MODELS, '["route-beta"]')
    assert subagent.available(agent) is True
    props = subagent.tool_spec(agent)["parameters"]["properties"]
    assert props["model"]["enum"] == ["route-beta"]
    assert props["models"]["items"]["enum"] == ["route-beta"]
    assert "route-alpha" not in props["model"]["description"]
    assert subagent.model_required(agent) is True
    omitted = h.invoke(agent, {"description": "Check", "prompt": "ping"})
    assert omitted["status"] == "error"
    disallowed = h.invoke(agent, {"description": "Check", "prompt": "ping", "model": "route-alpha"})
    assert disallowed["status"] == "error"
    assert h.traces(relay) == []
    allowed = h.invoke(agent, {"description": "Check", "prompt": "ping", "model": "route-beta"})
    assert allowed["status"] == "ok"
    assert [trace["model"] for trace in h.traces(relay)] == ["pi/beta"]


def test_allowed_default_model_can_be_omitted(tmp_path, relay, monkeypatch):
    """An allowed configured default_model remains usable when the model argument is omitted."""
    models = {"route-alpha": {"provider": "Pi", "model": "pi/alpha"},
              "route-beta": {"provider": "Pi", "model": "pi/beta"}}
    agent = h.make_agent(tmp_path, h.relay_config(relay.script, models, default_model="route-beta"))
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_ALLOWED_MODELS, '["route-beta"]')
    assert subagent.model_required(agent) is False
    result = h.invoke(agent, {"description": "Check", "prompt": "ping"})
    assert result["status"] == "ok"
    assert [trace["model"] for trace in h.traces(relay)] == ["pi/beta"]


@pytest.mark.parametrize("raw", ["[]", "", "bad json"])
def test_zero_or_corrupt_allowed_models_hides_delegation(tmp_path, relay, monkeypatch, raw):
    """allowed_models [] and corrupt values hide subagent tools/notes and refuse every call."""
    models = {"route": {"provider": "Pi", "model": "pi/route"}}
    cfg = h.relay_config(relay.script, models, default_model="route")
    agent = h.make_agent(tmp_path, cfg, file_tools={"enabled": True})
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_ALLOWED_MODELS, raw)
    agent.load_prompt()
    assert subagent.available(agent) is False
    names = [tool["name"] for tool in agent.tools]
    assert "subagent" not in names and "subagent_jobs" not in names
    assert subagent.PROMPT_NOTE not in agent.prompt
    states = subagent.prepare(agent, {"description": "Check", "prompt": "ping", "model": "route"})
    assert states[0].reason
    result = h.invoke(agent, {"description": "Check", "prompt": "ping", "model": "route"})
    assert result["status"] == "error"
    assert h.traces(relay) == []


def test_legacy_empty_models_without_policy_stays_available(tmp_path, relay):
    """Legacy enabled models={} without policy keeps available and unenumerated schema."""
    agent = h.make_agent(tmp_path, h.relay_config(relay.script, {}, default_model=None))
    assert subagent.available(agent) is True
    props = subagent.tool_spec(agent)["parameters"]["properties"]
    assert "enum" not in props["model"]
    names = [tool["name"] for tool in agent.tools]
    assert "subagent" in names and "subagent_jobs" in names


def test_allowed_models_fanout_is_atomic(tmp_path, relay, monkeypatch):
    """Any disallowed fan-out target rejects the whole batch before launching any child."""
    models = {"route-alpha": {"provider": "Pi", "model": "pi/alpha"},
              "route-beta": {"provider": "Pi", "model": "pi/beta"}}
    agent = h.make_agent(tmp_path, h.relay_config(relay.script, models, default_model="route-beta"))
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_ALLOWED_MODELS, '["route-beta"]')
    before_dirs = set((agent.h / "subagents").glob("*")) if (agent.h / "subagents").exists() else set()
    mixed = h.invoke(agent, {"description": "Batch", "prompt": "ping",
                             "models": ["route-beta", "route-alpha"]}, "mixed")
    assert mixed["status"] == "error"
    assert h.traces(relay) == []
    after_dirs = set((agent.h / "subagents").glob("*")) if (agent.h / "subagents").exists() else set()
    assert after_dirs == before_dirs
    same = h.invoke(agent, {"description": "Batch", "prompt": "ping",
                            "models": ["route-beta", "route-beta"]}, "same")
    assert same["status"] == "ok" and same["count"] == 2
    assert len(h.traces(relay)) == 2


def test_resume_under_allowed_models_checks_saved_route(tmp_path, relay, monkeypatch):
    """allowed_models must apply to resume_id saved routes before any new child launches."""
    models = {"route-alpha": {"provider": "Pi", "model": "pi/alpha"},
              "route-beta": {"provider": "Pi", "model": "pi/beta"}}
    agent = h.make_agent(tmp_path, h.relay_config(relay.script, models, default_model="route-alpha"))
    first = h.invoke(agent, {"description": "Start", "prompt": "initial"}, "start")
    assert first["status"] == "ok" and first["resume_id"]
    before = len(h.traces(relay))
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_ALLOWED_MODELS, '["route-beta"]')
    denied = h.invoke(agent, {"description": "Continue", "prompt": "continue",
                              "resume_id": first["resume_id"]}, "denied")
    assert denied["status"] == "error"
    assert len(h.traces(relay)) == before
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_ALLOWED_MODELS, '["route-alpha"]')
    allowed = h.invoke(agent, {"description": "Continue", "prompt": "continue",
                               "resume_id": first["resume_id"]}, "allowed")
    assert allowed["status"] == "ok"
    assert len(h.traces(relay)) == before + 1


@pytest.mark.parametrize("env_deny,route_deny", [(None, []), ("[]", []), (None, None)])
def test_empty_deny_is_non_restrictive_for_legacy_flags(tmp_path, relay, monkeypatch, env_deny, route_deny):
    """Empty deny policy does not require destination proof for routes with pass-through flags."""
    models = {"route": {"provider": "Freehand", "model": "some-model", "deny_providers": route_deny,
                        "provider_args": ["--provider", "openai-chat",
                                          "--api-base", "http://127.0.0.1:9/v1", "--custom-flag", "x"]}}
    agent = h.make_agent(tmp_path, h.relay_config(relay.script, models, default_model="route"))
    if env_deny is not None:
        monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, env_deny)
    assert subagent.available(agent) is True
    result = h.invoke(agent, {"description": "Check", "prompt": "ping"})
    assert result["status"] == "ok"
    assert len(h.traces(relay)) == 1


def test_deny_providers_alias_rename_cannot_hide_codex(tmp_path, relay, monkeypatch):
    """A renamed route targeting Codex is omitted from schema and refused before launch under openai deny."""
    models = {
        "totally-local-helper": {"provider": "Codex", "model": "gpt-x",
                                 "provider_args": ["--sandbox", "read-only"]},
        "allowed-route": {"provider": "Freehand", "model": "anthropic/claude",
                          "provider_args": ["--provider", "openai-chat",
                                            "--api-base", "https://openrouter.ai/api/v1",
                                            "--model", "anthropic/claude", "--auth", "api_key"]},
    }
    agent = h.make_agent(tmp_path, h.relay_config(relay.script, models, default_model="allowed-route"))
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, '["openai"]')
    assert subagent.available(agent) is True
    enum = subagent.tool_spec(agent)["parameters"]["properties"]["model"]["enum"]
    assert enum == ["allowed-route"]
    denied = h.invoke(agent, {"description": "Check", "prompt": "ping",
                              "model": "totally-local-helper"})
    assert denied["status"] == "error"
    assert h.traces(relay) == []
    allowed = h.invoke(agent, {"description": "Check", "prompt": "ping", "model": "allowed-route"})
    assert allowed["status"] == "ok"
    assert len(h.traces(relay)) == 1


@pytest.mark.parametrize("args,deny", [
    (["--provider", "openai-responses", "--api-base", "https://api.openai.com/v1",
      "--model", "some-model", "--auth", "api_key", "--api-key-env", "TEST_ROUTE_KEY"], "openai"),
    (["--provider", "openai-chat", "--api-base", "https://openrouter.ai/api/v1",
      "--model", "openai/gpt-x", "--auth", "api_key"], "openai"),
    (["--provider", "openai-chat", "--api-base", "https://api.deepseek.com/v1",
      "--model", "deepseek-chat", "--auth", "chatgpt"], "chatgpt"),
])
def test_deny_providers_freehand_identity_matrix(tmp_path, relay, monkeypatch, args, deny):
    """Official OpenAI hosts, openai/ model overrides and chatgpt auth are denied before launch."""
    models = {"route": {"provider": "Freehand", "model": "deepseek-chat", "provider_args": args}}
    agent = h.make_agent(tmp_path, h.relay_config(relay.script, models, default_model="route"))
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, json.dumps([deny]))
    assert subagent.available(agent) is False
    result = h.invoke(agent, {"description": "Check", "prompt": "ping", "model": "route"})
    assert result["status"] == "error"
    assert h.traces(relay) == []


@pytest.mark.parametrize("base,model,provider", [
    ("https://openrouter.ai/api/v1", "anthropic/claude", "openai-chat"),
    ("https://api.kimi.ai/coding/v1", "kimi-k2", "openai-chat"),
])
def test_deny_openai_positive_controls_launch(tmp_path, relay, monkeypatch, base, model, provider):
    """OpenRouter non-OpenAI models and Kimi Coding remain allowed under deny openai."""
    args = ["--provider", provider, "--api-base", base, "--model", model, "--auth", "api_key"]
    models = {"route": {"provider": "Freehand", "model": model, "provider_args": args}}
    agent = h.make_agent(tmp_path, h.relay_config(relay.script, models, default_model="route"))
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, '["openai"]')
    assert subagent.available(agent) is True
    result = h.invoke(agent, {"description": "Check", "prompt": "ping", "model": "route"})
    assert result["status"] == "ok"
    assert len(h.traces(relay)) == 1


def test_deny_connection_id_and_request_extra_model_identity(tmp_path, relay, monkeypatch, isolated_home):
    """Saved connection IDs and request_extra.model slugs are denied by policy before launch."""
    connections = {
        "cid-openrouter": {"name": "Work Router", "config": {
            "provider": "openai-chat", "api_base": "https://openrouter.ai/api/v1",
            "model": "anthropic/claude", "auth": "api_key",
        }},
        "cid-extra": {"name": "Extra Router", "config": {
            "provider": "openai-chat", "api_base": "https://openrouter.ai/api/v1",
            "model": "anthropic/claude", "auth": "api_key",
            "request_extra": {"model": "openai/gpt-4o"},
        }},
    }
    isolated_home.mkdir(parents=True, exist_ok=True)
    (isolated_home / "config.json").write_text(json.dumps({
        "connections": connections, "active_connection": "cid-openrouter",
    }), encoding="utf-8")
    models = {
        "by-connection": {"provider": "Freehand", "model": "anthropic/claude",
                          "connection": "cid-openrouter"},
        "by-extra": {"provider": "Freehand", "model": "anthropic/claude"},
    }
    agent = h.make_agent(tmp_path, h.relay_config(relay.script, models, default_model="by-connection"))
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, '["CID-OPENROUTER"]')
    assert subagent.available(agent) is False
    result = h.invoke(agent, {"description": "Check", "prompt": "ping", "model": "by-connection"})
    assert result["status"] == "error"
    assert h.traces(relay) == []
    (isolated_home / "config.json").write_text(json.dumps({
        "connections": connections, "active_connection": "cid-extra",
    }), encoding="utf-8")
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, '["openai"]')
    agent.cfg["subagent"]["models"] = {"by-extra": models["by-extra"]}
    assert subagent.available(agent) is False
    result = h.invoke(agent, {"description": "Check", "prompt": "ping", "model": "by-extra"})
    assert result["status"] == "error"
    assert h.traces(relay) == []


@pytest.mark.parametrize("deny", ["chatgpt", "openai"])
def test_chatgpt_plan_signin_is_denied_by_chatgpt_and_openai(tmp_path, relay, monkeypatch,
                                                              isolated_home, deny):
    """A ChatGPT plan sign-in on the official endpoint carries chatgpt and openai identity tags."""
    signed_in_store(isolated_home)
    args = ["--provider", "openai-responses", "--api-base", "https://api.openai.com/v1",
            "--model", "some-model"]
    models = {"route": {"provider": "Freehand", "model": "some-model", "provider_args": args}}
    agent = h.make_agent(tmp_path, h.relay_config(relay.script, models, default_model="route"))
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, json.dumps([deny]))
    assert subagent.available(agent) is False
    result = h.invoke(agent, {"description": "Check", "prompt": "ping", "model": "route"})
    assert result["status"] == "error"
    assert h.traces(relay) == []


def test_api_key_official_responses_is_not_chatgpt_denied(tmp_path, relay, monkeypatch, isolated_home):
    """With an API key, the official Responses route is tagged openai but not chatgpt."""
    signed_in_store(isolated_home)
    monkeypatch.setenv("TEST_ROUTE_KEY", "fixture-key")
    args = ["--provider", "openai-responses", "--api-base", "https://api.openai.com/v1",
            "--model", "some-model", "--auth", "api_key", "--api-key-env", "TEST_ROUTE_KEY"]
    models = {"route": {"provider": "Freehand", "model": "some-model", "provider_args": args}}
    agent = h.make_agent(tmp_path, h.relay_config(relay.script, models, default_model="route"))
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, '["chatgpt"]')
    assert subagent.available(agent) is True
    allowed = h.invoke(agent, {"description": "Check", "prompt": "ping", "model": "route"})
    assert allowed["status"] == "ok"
    assert len(h.traces(relay)) == 1
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, '["openai"]')
    assert subagent.available(agent) is False
    denied = h.invoke(agent, {"description": "Check", "prompt": "ping", "model": "route"})
    assert denied["status"] == "error"
    assert len(h.traces(relay)) == 1


@pytest.mark.parametrize("reassign", [
    {"provider": "Codex", "model": "gpt-x"},
    {"provider": "Freehand", "model": "some-model", "provider_args": [
        "--provider", "openai-responses", "--api-base", "https://api.openai.com/v1",
        "--model", "some-model", "--auth", "api_key", "--api-key-env", "TEST_ROUTE_KEY",
    ]},
])
def test_entry_deny_providers_checks_own_target_and_blocks_batch(tmp_path, relay, reassign):
    """An entry's own deny_providers guards its target and blocks a fan-out batch atomically on reassignment."""
    kimi_args = ["--provider", "openai-chat", "--api-base", "https://api.kimi.ai/coding/v1",
                 "--model", "kimi-k2", "--auth", "api_key", "--api-key-env", "TEST_ROUTE_KEY"]
    models = {
        "Leader safe": {"provider": "Freehand", "model": "deepseek/deepseek-v4.1",
                        "allow_delegation": True, "provider_args": kimi_args,
                        "deny_providers": ["openai", "chatgpt", "codex"]},
        "route-beta": {"provider": "Pi", "model": "pi/beta"},
    }
    agent = h.make_agent(tmp_path, h.relay_config(relay.script, models, default_model="Leader safe"))
    assert subagent.available(agent) is True
    props = subagent.tool_spec(agent)["parameters"]["properties"]
    assert "Leader safe" in props["model"]["description"]
    allowed = h.invoke(agent, {"description": "Lead", "prompt": "ping", "model": "Leader safe"}, "lead")
    assert allowed["status"] == "ok"
    assert len(h.traces(relay)) == 1
    agent.cfg["subagent"]["models"]["Leader safe"] = {**reassign, "allow_delegation": True,
                                                           "deny_providers": ["openai", "chatgpt", "codex"]}
    props = subagent.tool_spec(agent)["parameters"]["properties"]
    enum = props["model"].get("enum", [])
    assert "Leader safe" not in enum
    assert "Leader safe" not in props["model"]["description"]
    before_traces = len(h.traces(relay))
    before_entries = set((agent.h / "subagents").glob("*")) if (agent.h / "subagents").exists() else set()
    batch = h.invoke(agent, {"description": "Batch", "prompt": "ping",
                             "models": ["route-beta", "Leader safe"]}, "batch")
    assert batch["status"] == "error"
    assert len(h.traces(relay)) == before_traces
    after_entries = set((agent.h / "subagents").glob("*")) if (agent.h / "subagents").exists() else set()
    assert after_entries == before_entries


@pytest.mark.parametrize("raw", ["", "not json"])
def test_corrupt_deny_providers_blocks_all_routes(tmp_path, relay, monkeypatch, raw):
    """Corrupt deny_providers env resolves to deny-all and refuses delegation."""
    models = {"route": {"provider": "Pi", "model": "pi/route"}}
    agent = h.make_agent(tmp_path, h.relay_config(relay.script, models, default_model="route"))
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, raw)
    assert subagent.available(agent) is False
    result = h.invoke(agent, {"description": "Check", "prompt": "ping", "model": "route"})
    assert result["status"] == "error"
    assert h.traces(relay) == []


def test_external_route_refused_when_allowed_tools_is_non_null(tmp_path, relay, monkeypatch):
    """External non-Freehand routes are excluded when inherited allowed_tools is non-null."""
    models = {
        "external": {"provider": "Pi", "model": "pi/model"},
        "freehand": {"provider": "Freehand", "model": "some-model",
                     "provider_args": ["--provider", "openai-chat",
                                       "--api-base", "https://openrouter.ai/api/v1",
                                       "--model", "anthropic/claude", "--auth", "api_key"]},
    }
    agent = h.make_agent(tmp_path, h.relay_config(relay.script, models, default_model="freehand"))
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_ALLOWED_TOOLS, '["subagent", "shell"]')
    assert subagent.available(agent) is True
    enum = subagent.tool_spec(agent)["parameters"]["properties"]["model"]["enum"]
    assert enum == ["freehand"]
    denied = h.invoke(agent, {"description": "Check", "prompt": "ping", "model": "external"})
    assert denied["status"] == "error"
    assert h.traces(relay) == []
    allowed = h.invoke(agent, {"description": "Check", "prompt": "ping", "model": "freehand"})
    assert allowed["status"] == "ok"
    assert len(h.traces(relay)) == 1


def test_relay_gets_intersected_policy_env_and_legacy_retry_parity(tmp_path, relay, monkeypatch):
    """Child env intersects tools/models, unions deny and keeps identical values on legacy retry."""
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_ALLOWED_MODELS, '["route-alpha", "route-beta"]')
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_ALLOWED_TOOLS,
                       '["subagent", "shell", "read_file"]')
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, '["openai"]')
    args = ["--provider", "openai-chat", "--api-base", "https://openrouter.ai/api/v1",
            "--model", "anthropic/claude", "--auth", "api_key"]
    models = {"route-alpha": {
        "provider": "Freehand", "model": "test/fh", "provider_args": args,
        "allowed_models": ["route-alpha", "route-gamma"],
        "allowed_tools": ["read_file", "powershell"],
        "deny_providers": ["chatgpt"],
    }}
    agent = h.make_agent(tmp_path, h.relay_config(relay.script, models, default_model="route-alpha"))
    result = h.invoke(agent, {"description": "Check", "prompt": "ping", "model": "route-alpha"}, "first")
    assert result["status"] == "ok"
    first = h.traces(relay)[-1]
    assert json.loads(first["allowed_models"]) == ["route-alpha"]
    assert set(json.loads(first["allowed_tools"])) == {"read_file", "powershell"}
    assert set(json.loads(first["deny_providers"])) == {"openai", "chatgpt"}

    h.set_stub(monkeypatch, SCENARIO="legacy")
    retried = h.invoke(agent, {"description": "Restricted", "prompt": "no tools",
                               "model": "route-alpha", "mode": "no_tools"}, "legacy")
    assert retried["status"] == "ok"
    legacy = [t for t in h.traces(relay) if t["prompt"].endswith("no tools\n")]
    assert len(legacy) == 2
    for trace in legacy:
        assert json.loads(trace["allowed_models"]) == ["route-alpha"]
        assert set(json.loads(trace["allowed_tools"])) == {"read_file", "powershell"}
        assert set(json.loads(trace["deny_providers"])) == {"openai", "chatgpt"}


def test_resume_provider_proof_disk_allowed_and_denied(tmp_path, relay, monkeypatch, isolated_home):
    """Resume checks the real child config on disk; an allowed DeepSeek config launches, OpenAI fails closed."""
    agent, resume_id, sid, work = _freehand_timeout_agent(
        tmp_path, relay, monkeypatch, isolated_home,
        ["--provider", "openai-responses", "--api-base", "https://api.deepseek.com/v1",
         "--model", "deepseek-chat", "--auth", "api_key"],
    )
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, '["openai"]')
    before = len(h.traces(relay))
    allowed = h.invoke(agent, {"description": "Continue", "prompt": "continue",
                               "resume_id": resume_id}, "allowed")
    assert allowed["status"] == "ok"
    assert len(h.traces(relay)) == before + 1
    h.write_child_session_tree(isolated_home, sid, work, model="deepseek-chat", config={
        "provider": "openai-responses", "api_base": "https://api.openai.com/v1",
        "model": "deepseek-chat", "workdir": str(work), "auth": "api_key",
    })
    before = len(h.traces(relay))
    denied = h.invoke(agent, {"description": "Continue", "prompt": "denied",
                              "resume_id": resume_id}, "denied")
    assert denied["status"] == "error"
    assert len(h.traces(relay)) == before


def test_resume_legacy_binding_requires_provable_disk_under_deny(tmp_path, relay, monkeypatch,
                                                                   isolated_home):
    """Legacy binding without policy resumes only with provable allowed disk config under non-empty deny."""
    agent, resume_id, sid, work = _freehand_timeout_agent(
        tmp_path, relay, monkeypatch, isolated_home,
        ["--provider", "openai-responses", "--api-base", "https://api.deepseek.com/v1",
         "--model", "deepseek-chat", "--auth", "api_key"],
    )
    catalog_path = agent.h / "subagents" / "sessions.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    catalog[resume_id].pop("policy", None)
    catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, '["openai"]')
    allowed = h.invoke(agent, {"description": "Continue", "prompt": "continue",
                               "resume_id": resume_id}, "allowed")
    assert allowed["status"] == "ok"
    (isolated_home / "sessions" / sid / "config.json").unlink()
    before = len(h.traces(relay))
    denied = h.invoke(agent, {"description": "Continue", "prompt": "denied",
                              "resume_id": resume_id}, "denied")
    assert denied["status"] == "error"
    assert len(h.traces(relay)) == before


def test_resume_stored_policy_fallback_and_external_policy(tmp_path, relay, monkeypatch, isolated_home):
    """Stored compact policy proves Freehand fallback and external resume only when allowed and known."""
    agent, resume_id, _sid, _work = _freehand_timeout_agent(
        tmp_path, relay, monkeypatch, isolated_home,
        ["--provider", "openai-responses", "--api-base", "https://api.deepseek.com/v1",
         "--model", "deepseek-chat", "--auth", "api_key"],
    )
    catalog_path = agent.h / "subagents" / "sessions.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    policy = catalog[resume_id]["policy"]
    assert set(policy) <= {"known", "provider", "protocol", "host", "connection", "auth", "model", "tags", "mode"}
    assert policy["known"] is True and policy["provider"] == "Freehand"
    # * Remove disk config so the stored descriptor is the only proof left.
    for path in (isolated_home / "sessions" / _sid).glob("*"):
        if path.is_file():
            path.unlink()
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, '["openai"]')
    allowed = h.invoke(agent, {"description": "Continue", "prompt": "continue",
                               "resume_id": resume_id}, "allowed")
    assert allowed["status"] == "ok"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    catalog[resume_id]["policy"] = {**policy, "tags": ["freehand", "openai"]}
    catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
    before = len(h.traces(relay))
    denied = h.invoke(agent, {"description": "Continue", "prompt": "denied",
                              "resume_id": resume_id}, "denied")
    assert denied["status"] == "error"
    assert len(h.traces(relay)) == before

    external_agent = h.make_agent(
        tmp_path / "external",
        h.relay_config(relay.script, {"ext": {"provider": "Pi", "model": "pi/model"}},
                       default_model="ext"), name="external")
    first = h.invoke(external_agent, {"description": "Start", "prompt": "initial"}, "ext-start")
    assert first["status"] == "ok" and first["resume_id"]
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, '["pi"]')
    before = len(h.traces(relay))
    denied_ext = h.invoke(external_agent, {"description": "Continue", "prompt": "continue",
                                           "resume_id": first["resume_id"]}, "ext-denied")
    assert denied_ext["status"] == "error"
    assert len(h.traces(relay)) == before


def test_resume_empty_deny_needs_no_proof(tmp_path, relay, monkeypatch, isolated_home):
    """An explicit empty deny env does not require destination proof on legacy resume."""
    agent, resume_id, sid, _work = _freehand_timeout_agent(
        tmp_path, relay, monkeypatch, isolated_home,
        ["--provider", "openai-responses", "--api-base", "https://api.deepseek.com/v1",
         "--model", "deepseek-chat", "--auth", "api_key"],
    )
    catalog_path = agent.h / "subagents" / "sessions.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    catalog[resume_id].pop("policy", None)
    catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
    for path in (isolated_home / "sessions" / sid).glob("*"):
        if path.is_file():
            path.unlink()
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, "[]")
    before = len(h.traces(relay))
    resumed = h.invoke(agent, {"description": "Continue", "prompt": "continue",
                               "resume_id": resume_id}, "resume")
    assert resumed["status"] == "ok"
    assert len(h.traces(relay)) == before + 1


def test_catalog_policy_and_denial_errors_store_no_secrets(tmp_path, relay, monkeypatch):
    """Stored resume policy and error results never expose URL userinfo/query or API-key values."""
    password = "SUPERSECRET_PASSWORD_123"
    query = "SUPERSECRET_QUERY_456"
    url = f"https://user:{password}@api.openai.com/v1?api_key={query}"
    args = ["--provider", "openai-responses", "--api-base", url, "--model", "some-model",
            "--auth", "api_key", "--api-key-env", "TEST_ROUTE_KEY"]
    models = {"route": {"provider": "Freehand", "model": "some-model", "provider_args": args}}
    agent = h.make_agent(tmp_path, h.relay_config(relay.script, models, default_model="route"))
    result = h.invoke(agent, {"description": "Check", "prompt": "ping"}, "start")
    assert result["status"] == "ok" and result["resume_id"]
    catalog = json.loads((agent.h / "subagents" / "sessions.json").read_text(encoding="utf-8"))
    binding = catalog[result["resume_id"]]
    policy = binding["policy"]
    assert set(policy) <= {"known", "provider", "protocol", "host", "connection", "auth", "model", "tags", "mode"}
    serialized = json.dumps({"binding": binding, "result": result}, sort_keys=True)
    for secret in (password, query, "user:"):
        assert secret not in serialized
    assert "?" not in serialized
    monkeypatch.setenv(route_policy.ENV_SUBAGENT_DENY_PROVIDERS, '["openai"]')
    before = len(h.traces(relay))
    denied = h.invoke(agent, {"description": "Check", "prompt": "ping"}, "denied")
    assert denied["status"] == "error"
    assert len(h.traces(relay)) == before
    denied_text = json.dumps(denied, sort_keys=True)
    for secret in (password, query, "user:"):
        assert secret not in denied_text
    assert "?" not in denied_text
