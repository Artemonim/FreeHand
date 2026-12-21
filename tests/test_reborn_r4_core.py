"""R.4 Reborn contracts: one connection source of truth, CLI/subagent binding, switching and rewind proofs."""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import socket
import threading
import time

import pytest

from fake_providers import FakeChat
from fakes import FakeResponses, make_session, say, signed_in_store
from freehand import connections, control, headless, session, textutil
from freehand.runtime import auth, prompt_cache, providers, routes, subagent
from freehand.runtime.agent import Agent
from freehand.server import Hub
from test_reborn_r3_cli import cli_env, run_cli, tree_bytes
from test_server import Client
import test_subagent as delegation
from test_subagent import invoke as subagent_invoke, make_agent, relay_config, traces as relay_traces
import test_workbench as wb
from waiting import wait_until

client = wb.client
relay = delegation.relay

RESPONSES, CHAT = providers.RESPONSES, providers.CHAT
PNG = ("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/"
       "x8AAwMCAO+a0u0AAAAASUVORK5CYII=")


@pytest.fixture()
def loopback_only():
    """Refuse outbound connections and DNS lookups outside loopback so a dropped address cannot reach a service."""
    real_connect, real_getaddrinfo = socket.socket.connect, socket.getaddrinfo

    def guarded_connect(sock, address):
        host = address[0] if isinstance(address, tuple) and address else address
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise AssertionError("test attempted a non-loopback connection")
        return real_connect(sock, address)

    def guarded_getaddrinfo(host, port, *args, **kwargs):
        if host not in ("127.0.0.1", "::1", "localhost", None, ""):
            raise AssertionError("test attempted to resolve a non-loopback host")
        return real_getaddrinfo(host, port, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket.socket, "connect", guarded_connect)
        patch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
        yield


def config_doc(profiles: dict, active: str, **extra) -> dict:
    return {"connections_version": connections.SCHEMA_VERSION,
            "connections": {cid: {"name": p.get("name", cid), "config": p["config"],
                                  **({"models": p["models"]} if "models" in p else {})}
                            for cid, p in profiles.items()},
            "active_connection": active, "session_titles": "off", **extra}


def write_doc(home: Path, doc: dict) -> Path:
    path = home / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    return path


def write_raw(home: Path, raw: bytes | str) -> Path:
    path = home / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(raw, bytes):
        path.write_bytes(raw)
    else:
        path.write_text(raw, encoding="utf-8")
    return path


def home() -> Path:
    return Path(os.environ["FREEHAND_HOME"])


def chat_profile(url: str, model: str = "model-a", **extra) -> dict:
    return {"provider": CHAT, "api_base": url, "model": model, "auth": "none", **extra}


def responses_profile(url: str, model: str = "fake", **extra) -> dict:
    return {"provider": RESPONSES, "api_base": url, "model": model, "auth": "none", **extra}


# ---- missing config / startup migration --------------------------------------------------------------------------- #
def test_fresh_home_startup_returns_defaults_without_config_file_or_lock(tmp_path):
    """Starting without config.json must not create the file or the writer lock meant for existing files."""
    fresh = home()
    assert not (fresh / "config.json").exists()
    hub = Hub(tmp_path)
    assert hub.token
    assert session.migrate_settings()["active_connection"] == "current"
    assert session.read_settings()["active_connection"] == "current"
    assert not (fresh / "config.json").exists()
    assert not (fresh / "config.lock").exists()


def test_cli_startup_migrates_flat_settings_once_with_exact_original_backup(tmp_path):
    """Actual CLI startup upgrades a flat file, keeps its exact bytes as the backup and re-runs idempotently."""
    fresh = home()
    flat = {"provider": CHAT, "api_base": "http://127.0.0.1:9/v1", "auth": "none", "model": "legacy-model",
            "bash_timeout_s": 39, "unknown_setting": "keep", "session_titles": "off"}
    original = (json.dumps(flat, indent=3) + "\n").encode("utf-8")
    path = write_raw(fresh, original)
    env = cli_env(fresh)
    first = run_cli(tmp_path, env, "status")
    assert first.returncode in (0, 1), first.stderr.decode("utf-8", errors="replace")
    migrated = json.loads(path.read_text(encoding="utf-8"))
    backup = fresh / "config.json.pre-reborn.bak"
    assert backup.read_bytes() == original
    assert migrated["connections_version"] == connections.SCHEMA_VERSION
    assert migrated["active_connection"] == "current"
    assert migrated["connections"]["current"]["config"]["model"] == "legacy-model"
    assert migrated["connections"]["current"]["config"]["api_base"] == "http://127.0.0.1:9/v1"
    assert migrated["bash_timeout_s"] == 39 and migrated["unknown_setting"] == "keep"
    for key in ("provider", "api_base", "auth", "model"):
        assert key not in migrated

    migrated_bytes = path.read_bytes()
    second = run_cli(tmp_path, env, "status")
    assert second.returncode in (0, 1), second.stderr.decode("utf-8", errors="replace")
    assert path.read_bytes() == migrated_bytes
    assert backup.read_bytes() == original

    newer = json.dumps({**migrated, "model": "late-flat-model"}, indent=1).encode("utf-8")
    path.write_bytes(newer)
    third = run_cli(tmp_path, env, "status")
    assert third.returncode in (0, 1), third.stderr.decode("utf-8", errors="replace")
    assert backup.read_bytes() == original
    assert "model" not in json.loads(path.read_text(encoding="utf-8"))


def test_damaged_config_and_failed_publication_never_lose_the_source(tmp_path, monkeypatch):
    """Broken JSON is refused untouched; a failed publication leaves the source and a later retry upgrades it."""
    fresh = home()
    broken = b'{"model": "unfinished"'
    path = write_raw(fresh, broken)
    result = run_cli(tmp_path, cli_env(fresh), "status")
    assert result.returncode == 2 and result.stdout == b""
    assert path.read_bytes() == broken
    assert not (fresh / "config.json.pre-reborn.bak").exists()
    with pytest.raises(session.SettingsError):
        session.migrate_settings()
    assert path.read_bytes() == broken

    original = json.dumps({"provider": RESPONSES, "model": "legacy-responses", "session_titles": "off"},
                          indent=2).encode("utf-8")
    path.write_bytes(original)
    original_replace = os.replace

    def refuse_config_publication(source, destination, *args, **kwargs):
        if Path(destination).resolve() == path.resolve():
            raise OSError("fixture publication failure")
        return original_replace(source, destination, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", refuse_config_publication)
        with pytest.raises(session.SettingsError):
            session.migrate_settings()
    assert path.read_bytes() == original
    assert json.loads(path.read_text(encoding="utf-8"))["model"] == "legacy-responses"
    migrated = session.migrate_settings()
    assert migrated["active_connection"] == "current"
    assert migrated["connections"]["current"]["config"]["model"] == "legacy-responses"
    assert (fresh / "config.json.pre-reborn.bak").read_bytes() == original


def test_concurrent_settings_writers_preserve_each_others_updates():
    """Every reader-modify-writer holds the cross-process lock, so no writer drops another's change."""
    fresh = home()
    session.write_settings({"bash_timeout_s": 20})
    barrier = threading.Barrier(8)
    def change(index: int) -> None:
        barrier.wait(30)
        session.save_prompt_cache_profiles({f"model-{index}": {"manual_ttl_s": 100 + index}})
        session.save_keepalive_options({"idle_max_pings": 6})
        session.save_setting("bash_timeout_s", 20 + index)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(change, range(8)))
    settings = session.read_settings()
    profiles = settings["prompt_cache"]["profiles"]
    assert set(profiles) == {f"model-{i}" for i in range(8)}
    assert all(profiles[f"model-{i}"]["manual_ttl_s"] == 100 + i for i in range(8))
    assert settings["bash_timeout_s"] in range(20, 28)
    assert json.loads((fresh / "config.json").read_text(encoding="utf-8"))["connections_version"] == 1


def test_migration_preserves_nested_profile_title_reference_and_flat_route(tmp_path):
    """A divergent flat route becomes the default while the saved nested profile keeps its ID and title link."""
    fresh = home()
    nested = chat_profile("https://nested.example/v1", "nested-model", auth="api_key",
                          api_key_env="NESTED_KEY")
    flat = {"provider": CHAT, "api_base": "https://flat.example/v1", "auth": "none", "model": "flat-model"}
    doc = {"connections": {"saved": {"name": "Saved nested", "config": nested}},
           "active_connection": "saved",
           "title_model": {"mode": "fixed", "connection_id": "saved", "model": "nested-model"},
           "session_titles": "off", **flat}
    write_raw(fresh, json.dumps(doc, indent=2))
    migrated = session.migrate_settings()
    assert migrated["connections"]["saved"] == {"name": "Saved nested", "config": nested}
    active = migrated["active_connection"]
    assert active != "saved"
    assert migrated["connections"][active]["config"] == flat
    assert migrated["title_model"]["connection_id"] == "saved"
    assert migrated["title_model"]["model"] == "nested-model"
    for key in flat:
        assert key not in migrated

    absent = {"connections": {"saved": {"name": "Saved nested", "config": nested}},
              "active_connection": "saved", "session_titles": "off"}
    write_raw(fresh, json.dumps(absent, indent=2))
    migrated2 = session.migrate_settings()
    assert migrated2["active_connection"] == "saved" and list(migrated2["connections"]) == ["saved"]
    assert migrated2["connections"]["saved"]["config"] == nested


def test_migration_never_converts_selected_legacy_profile_and_keeps_flat_route(tmp_path):
    """The old selected legacy nested profile stays active and untouched; a supported flat copy is kept apart."""
    fresh = home()
    legacy = {"provider": CHAT, "api_base": "https://legacy.example/v1", "model": "legacy-model",
              "gateway": {"api_base": "https://gateway.example/v1", "api_key_env": "OLD_GW_KEY"}}
    flat = {"provider": CHAT, "api_base": "https://flat.example/v1", "auth": "none", "model": "flat-model"}
    doc = {"connections": {"old": {"name": "Old gateway", "config": legacy}},
           "active_connection": "old",
           "title_model": {"mode": "fixed", "connection_id": "old", "model": "legacy-model"},
           "session_titles": "off", **flat}
    write_raw(fresh, json.dumps(doc, indent=2))
    migrated = session.migrate_settings()
    assert migrated["active_connection"] == "old"
    assert migrated["connections"]["old"] == {"name": "Old gateway", "config": legacy}
    assert migrated["title_model"]["connection_id"] == "old"
    saved_flat = [cid for cid, p in migrated["connections"].items() if p["config"] == flat]
    assert len(saved_flat) == 1 and saved_flat[0] != "old"
    assert migrated["connections"]["old"]["config"]["gateway"] == legacy["gateway"]


def test_switch_provider_refuses_a_101st_profile_without_touching_the_file():
    fresh = home()
    profiles = {f"c{i}": {"name": f"C{i}",
                          "config": chat_profile(f"http://127.0.0.1:{9000 + i}/v1", f"model-{i}")}
                for i in range(connections.MAX_PROFILES)}
    path = write_doc(fresh, config_doc(profiles, "c0"))
    before = path.read_bytes()
    with pytest.raises(session.SettingsError):
        session.set_default_provider(CHAT, {"api_base": "http://127.0.0.1:9999/v1", "model": "new", "auth": "none"})
    assert path.read_bytes() == before
    assert len(session.read_settings()["connections"]) == connections.MAX_PROFILES
    assert session.read_settings()["active_connection"] == "c0"

    dropped = session.set_default_provider(CHAT, dict(profiles["c7"]["config"]))
    assert dropped == []
    after = session.read_settings()
    assert after["active_connection"] == "c7"
    assert len(after["connections"]) == connections.MAX_PROFILES


@pytest.mark.parametrize("layout", ["exact", "sibling", "model", "none"])
def test_prompt_cache_ttl_resolution_is_identical_before_and_after_migration(tmp_path, layout):
    """TTL selection for a route, sibling fallback and model fallback keeps its digest and result after migration."""
    fresh = home()
    profile = {"provider": CHAT, "api_base": "https://service.example/v1", "model": "shared-model",
               "auth": "api_key", "api_key_env": "SERVICE_KEY", "session_titles": "off"}
    write_raw(fresh, json.dumps(profile))
    before_cfg = session.new_config(tmp_path, interactive=True, settings=session.read_settings())
    exact_key = prompt_cache.route_key(before_cfg)
    sibling_cfg = {**before_cfg, "api_base": "https://other.example/v1"}
    sibling_key = prompt_cache.route_key(sibling_cfg)
    assert sibling_key != exact_key
    profiles = {}
    if layout == "exact":
        profiles[exact_key] = {"manual_ttl_s": 321}
    elif layout == "sibling":
        profiles[sibling_key] = {"manual_ttl_s": 654}
    elif layout == "model":
        profiles["shared-model"] = {"manual_ttl_s": 987}
    block = {"profiles": profiles}
    raw = json.dumps({**profile, "prompt_cache": block}, indent=2).encode("utf-8")
    path = write_raw(fresh, raw)
    before_settings = session.read_settings()
    assert path.read_bytes() == raw
    cfg_before = session.new_config(tmp_path, interactive=True, settings=before_settings)
    resolution_before = prompt_cache.profile_resolution(block, cfg_before)
    if layout == "none":
        assert resolution_before["ttl_s"] is None
    else:
        assert resolution_before["ttl_s"] is not None

    session.migrate_settings()
    after_settings = session.read_settings()
    cfg_after = session.new_config(tmp_path, interactive=True, settings=after_settings)
    assert prompt_cache.route_key(cfg_after) == exact_key
    resolution_after = prompt_cache.profile_resolution(after_settings["prompt_cache"], cfg_after)
    assert resolution_after == resolution_before
    assert (fresh / "config.json.pre-reborn.bak").read_bytes() == raw


def test_resume_uses_saved_snapshot_after_default_edit_and_delete(tmp_path):
    """A resumed session keeps its own resolved endpoint and model when the default profile changes or vanishes."""
    fresh = home()
    srv_a = FakeResponses([[say("first reply")], [say("second reply")], [say("third reply")]])
    srv_b = FakeResponses([[say("must not be used")]])
    try:
        profiles = {"a": {"name": "A", "config": responses_profile(srv_a.url, "model-a")},
                    "b": {"name": "B", "config": responses_profile(srv_b.url, "model-b")}}
        path = write_doc(fresh, config_doc(profiles, "a"))
        work = tmp_path / "work"
        work.mkdir()
        env = cli_env(fresh)
        first = run_cli(work, env, "-p", "first question", "--no-tools")
        assert first.returncode == 0, first.stderr.decode("utf-8", errors="replace")
        assert len(srv_a.requests) == 1 and srv_a.requests[0]["model"] == "model-a"
        dirs = sorted(p for p in (fresh / "sessions").iterdir() if p.is_dir())
        assert len(dirs) == 1
        sid = dirs[0].name
        saved = json.loads((dirs[0] / "config.json").read_text(encoding="utf-8"))
        assert saved["connection_id"] == "a" and saved["api_base"] == srv_a.url and saved["model"] == "model-a"

        doc = json.loads(path.read_text(encoding="utf-8"))
        doc["active_connection"] = "b"
        doc["connections"]["a"]["config"] = responses_profile(srv_b.url, "model-changed")
        path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
        edited = path.read_bytes()
        second = run_cli(work, env, "--resume", sid, "-p", "second question", "--no-tools")
        assert second.returncode == 0, second.stderr.decode("utf-8", errors="replace")
        assert len(srv_a.requests) == 2 and srv_a.requests[1]["model"] == "model-a"
        assert srv_b.requests == []
        assert path.read_bytes() == edited

        doc = json.loads(path.read_text(encoding="utf-8"))
        del doc["connections"]["a"]
        path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
        deleted = path.read_bytes()
        third = run_cli(work, env, "--resume", sid, "-p", "third question", "--no-tools")
        assert third.returncode == 0, third.stderr.decode("utf-8", errors="replace")
        assert len(srv_a.requests) == 3 and srv_a.requests[2]["model"] == "model-a"
        assert srv_b.requests == []
        assert path.read_bytes() == deleted
    finally:
        srv_a.close()
        srv_b.close()


# ---- CLI --connection / --auth / overrides ------------------------------------------------------------------------ #
def _cli_profiles(srv_a: FakeChat, srv_b: FakeChat, srv_c: FakeChat) -> dict:
    a = chat_profile(srv_a.url, "model-a", auth="api_key", api_key_env="CLI_A_KEY",
                     context_window=55555, max_output_tokens=111,
                     request_extra={"temperature": 0.25, "top_p": 0.5},
                     model_options={"model-a": {"context_window": 43210, "max_output_tokens": 321},
                                    "model-b": {"context_window": 22222}})
    return {"a-id": {"name": "Shared", "config": a},
            "b-id": {"name": "Shared", "config": chat_profile(srv_b.url, "model-b")},
            "c-id": {"name": "Unique Name", "config": chat_profile(srv_c.url, "model-c")}}


def test_cli_connection_selects_by_id_before_ambiguous_name_and_applies_profile_on_the_wire(tmp_path):
    fresh = home()
    srv_a, srv_b, srv_c = (
        FakeChat([{"content": "from a"}]), FakeChat([{"content": "from b"}]), FakeChat([{"content": "from c"}]))
    try:
        path = write_doc(fresh, config_doc(_cli_profiles(srv_a, srv_b, srv_c), "b-id"))
        before = path.read_bytes()
        work = tmp_path / "work"
        work.mkdir()
        env = cli_env(fresh, CLI_A_KEY="key-from-a")
        result = run_cli(work, env, "--connection", "a-id", "-p", "run a", "--no-tools")
        assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
        assert result.stdout.decode("utf-8").strip() == "from a"
        assert path.read_bytes() == before
        assert len(srv_a.requests) == 1 and srv_b.requests == [] and srv_c.requests == []
        body = srv_a.requests[0]
        assert body["model"] == "model-a"
        assert body["max_tokens"] == 321 and body["temperature"] == 0.25 and body["top_p"] == 0.5
        assert srv_a.headers[0]["authorization"] == "Bearer key-from-a"
        sessions = [p for p in (fresh / "sessions").iterdir() if p.is_dir()]
        cfg = json.loads((sessions[0] / "config.json").read_text(encoding="utf-8"))
        assert cfg["connection_id"] == "a-id" and cfg["api_base"] == srv_a.url
        assert cfg["provider"] == CHAT and cfg["auth"] == "api_key" and cfg["api_key_env"] == "CLI_A_KEY"
        assert cfg["context_window"] == 43210 and cfg["max_output_tokens"] == 321
        assert cfg["request_extra"] == {"temperature": 0.25, "top_p": 0.5}

        unique = run_cli(work, env, "--connection", "Unique Name", "-p", "run unique", "--no-tools")
        assert unique.returncode == 0, unique.stderr.decode("utf-8", errors="replace")
        assert unique.stdout.decode("utf-8").strip() == "from c"
        assert len(srv_c.requests) == 1 and srv_c.requests[0]["model"] == "model-c"
        assert path.read_bytes() == before and json.loads(path.read_text())["active_connection"] == "b-id"
    finally:
        srv_a.close()
        srv_b.close()
        srv_c.close()


def test_cli_connection_rejects_ambiguous_unknown_duplicate_and_resume_flags_without_echo(tmp_path):
    fresh = home()
    srv = FakeChat([{"content": "seed reply"}, {"content": "must not be called"}])
    try:
        path = write_doc(fresh, config_doc({"a-id": {"name": "Shared", "config": chat_profile(srv.url, "m1")},
                                            "b-id": {"name": "Shared", "config": chat_profile(srv.url, "m2")},
                                            "unique-id": {"name": "Unique Profile",
                                                          "config": chat_profile(srv.url, "m3")}},
                                           "a-id"))
        before = path.read_bytes()
        work = tmp_path / "work"
        work.mkdir()
        env = cli_env(fresh)
        secret = "R4_PRIVATE_POSITIONAL_91c2"
        cases = [
            ["--connection", "Shared", "-p", "task"],
            ["--connection", "missing", "-p", secret],
            ["--connection", "a-id", "--connection", "b-id", "-p", secret],
            ["--connection", "a-id", secret],
            ["--connection", "a-id", "--auth", "api_key", "-p", ""],
            ["--continue", "-p", ""],
        ]
        for args in cases:
            result = run_cli(work, env, *args)
            assert result.returncode == 2, (args, result.stdout, result.stderr)
            assert result.stdout == b""
            err = result.stderr.decode("utf-8")
            assert err.strip(), (args, err)
            assert secret not in err, (args, err)
        assert srv.requests == []
        assert path.read_bytes() == before
        assert not (fresh / "sessions").exists() or not any((fresh / "sessions").iterdir())

        seeded = run_cli(work, env, "--connection", "unique-id", "-p", "seed session", "--no-tools")
        assert seeded.returncode == 0, seeded.stderr.decode("utf-8", errors="replace")
        assert seeded.stdout.decode("utf-8").strip() == "seed reply"
        dirs = sorted(p for p in (fresh / "sessions").iterdir() if p.is_dir())
        assert len(dirs) == 1
        sid = dirs[0].name
        requests_before = len(srv.requests)
        assert requests_before == 1
        history_before = tree_bytes(dirs[0])
        for args in [
            ["--resume", sid, "-p", secret, "--connection", "unique-id"],
            ["--resume", sid, "-p", secret, "--auth", "auto"],
        ]:
            result = run_cli(work, env, *args)
            assert result.returncode == 2, (args, result.stdout, result.stderr)
            assert result.stdout == b""
            err = result.stderr.decode("utf-8")
            assert err.strip(), (args, err)
            assert secret not in err, (args, err)
            assert len(srv.requests) == requests_before
            assert path.read_bytes() == before
            assert tree_bytes(dirs[0]) == history_before
            assert sorted(p.name for p in (fresh / "sessions").iterdir() if p.is_dir()) == [sid]
    finally:
        srv.close()


def test_cli_endpoint_override_isolates_old_key_and_chatgpt_requires_the_official_endpoint(tmp_path):
    fresh = home()
    srv_old = FakeChat([{"content": "must not be called"}])
    srv_new = FakeChat([{"content": "new endpoint"}])
    try:
        profiles = {
            "a-id": {"name": "A", "config": chat_profile(srv_old.url, "model-a", auth="api_key",
                                                         api_key_env="CLI_A_KEY")},
            "custom-responses": {"name": "Custom responses",
                                 "config": responses_profile(srv_old.url, "fake", auth="auto")},
        }
        path = write_doc(fresh, config_doc(profiles, "a-id"))
        before = path.read_bytes()
        work = tmp_path / "work"
        work.mkdir()
        env = cli_env(fresh, CLI_A_KEY="key-from-a")
        result = run_cli(work, env, "--connection", "a-id", "--api-base", srv_new.url,
                         "--model", "model-new", "-p", "task", "--no-tools")
        assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
        assert len(srv_new.requests) == 1 and srv_old.requests == []
        assert "authorization" not in srv_new.headers[0]
        assert srv_new.requests[0]["model"] == "model-new"
        assert path.read_bytes() == before
        sessions = sorted(p for p in (fresh / "sessions").iterdir() if p.is_dir())
        cfg = json.loads((sessions[-1] / "config.json").read_text(encoding="utf-8"))
        assert cfg.get("api_key_env") is None
        assert cfg["api_base"] == srv_new.url and cfg["model"] == "model-new"

        for args in (
            ["--connection", "custom-responses", "--auth", "chatgpt", "-p", "must refuse", "--no-tools"],
            ["--provider", CHAT, "--api-base", "https://custom.example/v1", "--model", "m",
             "--auth", "chatgpt", "-p", "must refuse", "--no-tools"],
        ):
            refused = run_cli(work, env, *args)
            assert refused.returncode == 2, refused.stderr.decode("utf-8", errors="replace")
            assert refused.stdout == b""
            assert refused.stderr.decode("utf-8", errors="replace").strip()
        assert len(srv_new.requests) == 1
        assert len([p for p in (fresh / "sessions").iterdir() if p.is_dir()]) == 1
        assert path.read_bytes() == before
    finally:
        srv_old.close()
        srv_new.close()


def test_cli_model_and_effort_overrides_replace_inherited_chat_extras_and_blank_model_refuses(tmp_path):
    fresh = home()
    srv = FakeChat([{"content": "overridden reply"}])
    try:
        profile = chat_profile(srv.url, "old-model", auth="none",
                               request_extra={"model": "stale-model", "reasoning_effort": "max",
                                              "reasoning": {"effort": "max", "summary": "auto"},
                                              "temperature": 0.3},
                               model_options={"old-model": {"context_window": 10000},
                                              "new-model": {"context_window": 22222}})
        path = write_doc(fresh, config_doc({"a-id": {"name": "A", "config": profile}}, "a-id"))
        before = path.read_bytes()
        work = tmp_path / "work"
        work.mkdir()
        env = cli_env(fresh)
        result = run_cli(work, env, "--connection", "a-id", "--model", "new-model", "--effort", "low",
                         "-p", "use overrides", "--no-tools")
        assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
        body = srv.requests[0]
        assert body["model"] == "new-model"
        assert body["reasoning_effort"] == "low" and body["temperature"] == 0.3
        assert body["reasoning"] == {"effort": "low", "summary": "auto"}
        cfg = json.loads((sorted(p for p in (fresh / "sessions").iterdir() if p.is_dir())[0] /
                          "config.json").read_text(encoding="utf-8"))
        assert cfg["context_window"] == 22222
        assert cfg["request_extra"] == {"reasoning_effort": "low", "reasoning": {"effort": "low",
                                        "summary": "auto"}, "temperature": 0.3}

        blank = run_cli(work, env, "--connection", "a-id", "--model", "   ", "-p", "blank", "--no-tools")
        assert blank.returncode == 2 and blank.stdout == b""
        assert path.read_bytes() == before
        assert len([p for p in (fresh / "sessions").iterdir() if p.is_dir()]) == 1
        assert len(srv.requests) == 1
    finally:
        srv.close()


# ---- Agent.switch_api partial route ------------------------------------------------------------------------------- #
def _switch_session(tmp_path: Path, url: str, **config) -> Path:
    base = {"provider": RESPONSES, "auth": "api_key", "api_key_env": "SERVICE_KEEP_KEY",
            "connection_id": "saved-connection", "reasoning_effort": "low",
            "context_window": 123456, "max_output_tokens": 4321, "service_tier": "priority",
            "request_extra": {"temperature": 0.1}, "model_options": {"kept-model": {"context_window": 9999}},
            "model_defaults": {"context_window": 123456, "max_output_tokens": 4321,
                               "request_extra": {"temperature": 0.1}, "reasoning_effort": "low"}}
    base.update(config)
    return make_session(tmp_path, url, **base)


def test_switch_api_partial_same_destination_preserves_route_and_uses_it_offline(tmp_path, monkeypatch):
    """A model-only switch_api stays on the same endpoint, key and limits, and the next turn still reaches it."""
    srv = FakeResponses([[say("after partial switch")]])
    try:
        monkeypatch.setenv("SERVICE_KEEP_KEY", "key-for-same-service")
        h = _switch_session(tmp_path, srv.url, model="kept-model")
        agent = Agent(h)
        agent.start()
        agent.switch_api("kept-model-2", RESPONSES)
        cfg = json.loads((h / "config.json").read_text(encoding="utf-8"))
        assert cfg["model"] == "kept-model-2" and cfg["provider"] == RESPONSES
        assert cfg["api_base"] == srv.url and cfg["api_key_env"] == "SERVICE_KEEP_KEY"
        assert cfg["auth"] == "api_key" and cfg["connection_id"] == "saved-connection"
        assert cfg["context_window"] == 123456 and cfg["max_output_tokens"] == 4321
        assert cfg["service_tier"] == "priority" and cfg["request_extra"] == {"temperature": 0.1}
        assert cfg["model_options"] == {"kept-model": {"context_window": 9999}}
        assert cfg["reasoning_effort"] == "low" and cfg["model_defaults"] == {
            "context_window": 123456, "max_output_tokens": 4321,
            "request_extra": {"temperature": 0.1}, "reasoning_effort": "low"}

        resumed = Agent(h)
        resumed.start()
        assert resumed.submit("offline follow-up") == ("replied", "after partial switch")
        assert len(srv.requests) == 1
        assert srv.requests[0]["model"] == "kept-model-2"
        assert srv.headers[0]["Authorization"] == "Bearer key-for-same-service"
        assert srv.requests[0]["max_output_tokens"] == 4321
        # * request_extra is Chat Completions only, so the Responses wire must not receive it.
        assert "temperature" not in srv.requests[0]
    finally:
        srv.close()


def test_switch_api_partial_explicit_equivalent_base_preserves_and_changed_destination_isolates(tmp_path, monkeypatch):
    """A normalized equivalent address keeps settings; another service gets a fresh snapshot without the old key."""
    srv_a = FakeResponses([[say("unknown")]])
    srv_b = FakeResponses([[say("isolated answer")]])
    try:
        monkeypatch.setenv("SERVICE_KEEP_KEY", "old-service-secret")
        h = _switch_session(tmp_path / "same", srv_a.url, model="kept-model")
        agent = Agent(h)
        agent.start()
        agent.switch_api("same-model", RESPONSES, api_base=srv_a.url + "/")
        cfg = json.loads((h / "config.json").read_text(encoding="utf-8"))
        assert cfg["api_base"] == srv_a.url + "/"
        assert cfg["api_key_env"] == "SERVICE_KEEP_KEY" and cfg["api_key_env"] is not None
        assert cfg["context_window"] == 123456 and cfg["max_output_tokens"] == 4321
        assert cfg["request_extra"] == {"temperature": 0.1} and cfg["service_tier"] == "priority"

        moved = Agent(h)
        moved.start()
        moved.switch_api("moved-model", RESPONSES, api_base=srv_b.url)
        moved_cfg = json.loads((h / "config.json").read_text(encoding="utf-8"))
        assert moved_cfg["model"] == "moved-model" and moved_cfg["api_base"] == srv_b.url
        assert moved_cfg.get("api_key_env") != "SERVICE_KEEP_KEY"
        assert moved_cfg.get("context_window") != 123456
        assert moved_cfg.get("max_output_tokens") != 4321
        assert moved_cfg.get("request_extra") != {"temperature": 0.1}
        assert moved_cfg.get("service_tier") != "priority"
        assert moved_cfg.get("model_options") != {"kept-model": {"context_window": 9999}}

        resumed = Agent(h)
        resumed.start()
        assert resumed.submit("new endpoint turn") == ("replied", "isolated answer")
        assert len(srv_b.requests) == 1
        assert srv_b.requests[0]["model"] == "moved-model"
        assert "old-service-secret" not in json.dumps(srv_b.headers[0])
        assert "authorization" not in {k.lower(): v for k, v in srv_b.headers[0].items()}
        assert srv_b.requests[0].get("max_output_tokens") != 4321
        assert srv_b.requests[0].get("service_tier") != "priority"
    finally:
        srv_a.close()
        srv_b.close()


def test_switch_api_named_key_change_keeps_custom_address_and_sends_new_key(tmp_path, monkeypatch, loopback_only):
    """Changing only the named key variable stays on the same custom service and sends that new key offline."""
    srv = FakeResponses([[say("after key switch")]])
    try:
        with monkeypatch.context() as patch:
            patch.setenv("SERVICE_KEEP_KEY", "old-service-secret")
            patch.setenv("NEW_SERVICE_KEY", "new-service-secret")
            h = _switch_session(tmp_path, srv.url, model="kept-model")
            agent = Agent(h)
            agent.start()
            agent.switch_api("new-model", RESPONSES, api_key_env="NEW_SERVICE_KEY")
            cfg = json.loads((h / "config.json").read_text(encoding="utf-8"))
            assert cfg.get("api_base") == srv.url
            assert cfg["model"] == "new-model" and cfg["provider"] == RESPONSES
            assert cfg.get("auth") == "api_key" and cfg.get("connection_id") == "saved-connection"
            assert cfg["api_key_env"] == "NEW_SERVICE_KEY"
            assert cfg["context_window"] == 123456 and cfg["max_output_tokens"] == 4321
            assert cfg["service_tier"] == "priority" and cfg["request_extra"] == {"temperature": 0.1}
            assert cfg["model_options"] == {"kept-model": {"context_window": 9999}}
            assert cfg["reasoning_effort"] == "low" and cfg["model_defaults"] == {
                "context_window": 123456, "max_output_tokens": 4321,
                "request_extra": {"temperature": 0.1}, "reasoning_effort": "low"}

            resumed = Agent(h)
            resumed.start()
            assert resumed.submit("offline follow-up") == ("replied", "after key switch")
            assert len(srv.requests) == 1
            assert srv.requests[0]["model"] == "new-model"
            assert srv.headers[0]["Authorization"] == "Bearer new-service-secret"
            assert "old-service-secret" not in json.dumps(srv.headers[0])
            assert srv.requests[0]["max_output_tokens"] == 4321
            assert "temperature" not in srv.requests[0]
    finally:
        srv.close()


# ---- auth matrix (A3 Rejected premise) --------------------------------------------------------------------------- #
def test_effective_auth_matrix_signed_auto_is_plan_unsigned_auto_is_key_services_are_key():
    """Effective credential source follows login state and address; an unsigned auto never becomes a sign-in."""
    fresh = home()
    auto = {"provider": RESPONSES, "auth": "auto"}
    assert connections.credential(auto)["source"] == ""
    assert connections.identity(auto)[3] == "auto"
    unsigned = {"provider": RESPONSES, "auth": "auto", "api_key_env": "OPENAI_API_KEY"}
    auth.Store().set_api_key("OPENAI_API_KEY", "fixture-key")
    assert connections.credential(unsigned)["source"] == "saved"
    assert connections.identity(unsigned)[3] == "auto"
    signed_in_store(fresh)
    credential = connections.credential(auto)
    assert credential["source"] == "sign-in" and credential["ready"] is True
    assert connections.identity(auto)[3] == "auto"
    assert connections.identity({**auto}) != connections.identity({**auto, "auth": "chatgpt"})
    explicit = connections.credential({**auto, "auth": "chatgpt"})
    assert explicit["source"] == "sign-in"

    for service, config, env in (
        ("openrouter", {"provider": CHAT, "api_base": "https://openrouter.ai/api/v1",
                        "api_key_env": "OPENROUTER_API_KEY"}, "OPENROUTER_API_KEY"),
        ("kimi-coding", {"provider": CHAT, "api_base": "https://api.kimi.ai/coding/v1",
                         "model": "k3.1-pro", "api_key_env": "KIMI_CODE_API_KEY"}, "KIMI_CODE_API_KEY"),
    ):
        assert connections.identity(config)[3] == "api_key", service
        assert connections.identity({**config, "auth": "auto"})[3] == "api_key", service
        assert connections.identity(config) == connections.identity({**config, "auth": "auto"}), service
        assert connections.credential(config)["source"] == ""
        auth.Store().set_api_key(env, "fixture-service-key")
        assert connections.credential(config)["source"] == "saved", service
        assert connections.credential({**config, "auth": "auto"})["source"] == "saved", service


# ---- subagent connection ---------------------------------------------------------------------------------------- #
def test_subagent_connection_validation_keeps_legacy_settings_and_rejects_new_conflicts(isolated_home):
    profile = {"provider": "Freehand", "model": "fh/model", "connection": "profile-a",
               "provider_args": ["--provider", "openai-chat"], "mode_args": {"read_only": ["--no-tools"]}}
    subagent.validate_config({"models": {"ok": profile}})
    for bad in ({**profile, "provider": "Pi"}, {**profile, "connection": "--flag"}):
        with pytest.raises(ValueError):
            subagent.validate_config({"models": {"bad": bad}})
    session.save_subagent_settings({"action": "update", "values": {"enabled": True}})
    for bad in (
        {**profile, "provider_args": ["--connection", "profile-b"]},
        {**profile, "connection": "profile-a", "provider_args": ["--connection", "profile-b"]},
        {**profile, "connection": "profile-a", "provider_args": ["--auth", "bogus"]},
        {**profile, "connection": "profile-a", "provider_args": ["--connection=other"]},
    ):
        before = session.read_settings()["subagent"]
        with pytest.raises(ValueError):
            session.save_subagent_settings({"action": "add", "alias": "bad", "route": bad})
        assert session.read_settings()["subagent"] == before


def test_freehand_subagent_connection_is_sent_new_and_stripped_with_new_only_flags_on_resume(tmp_path, relay):
    """A bound connection reaches a new child; a resumed child keeps process options without new-only flags."""
    models = {"fh": {"provider": "Freehand", "model": "fh/model", "connection": "profile-a",
                     "provider_args": ["--provider", "openai-chat", "--auth", "api_key",
                                       "--effort", "high", "--no-subagent"]}}
    agent = make_agent(tmp_path, relay_config(relay.script, models, default_model="fh"))
    first = subagent_invoke(agent, {"description": "New", "prompt": "first", "mode": "read_write"}, "first")
    assert first["status"] == "ok" and first["resume_id"]
    resumed = subagent_invoke(agent, {"description": "Resumed", "prompt": "second", "mode": "read_write",
                                      "resume_id": first["resume_id"]}, "resumed")
    assert resumed["status"] == "ok"
    traces = relay_traces(relay)
    new_trace = next(t for t in traces if t["prompt"].endswith("first\n"))
    assert "--connection" in new_trace["provider_args"]
    assert new_trace["provider_args"][new_trace["provider_args"].index("--connection") + 1] == "profile-a"
    assert "--auth" in new_trace["provider_args"]
    assert new_trace["provider_args"][new_trace["provider_args"].index("--auth") + 1] == "api_key"
    assert "--effort" in new_trace["provider_args"] and "--no-subagent" in new_trace["provider_args"]
    resume_trace = next(t for t in traces if t["prompt"].endswith("second\n"))
    new_only = {"--connection", "--auth", "--provider", "--api-base", "--api-key-env", "--command-shell"}
    assert not new_only.intersection(resume_trace["provider_args"])
    assert resume_trace["provider_args"] == ["--effort", "high", "--no-subagent"]
    assert not {"profile-a", "api_key", "openai-chat"}.intersection(resume_trace["provider_args"])


# ---- A1: journal/origin conflict refusal in Controller rewind and branch ------------------------------------------ #
def _turns_with_texts(tmp_path: Path, texts: list[str], replies: list[str], *, compaction: dict | None = None):
    srv = FakeResponses([[say(reply)] for reply in replies])
    fresh = home()
    settings = responses_profile(srv.url, "fake")
    write_doc(fresh, config_doc({"r": {"name": "R", "config": settings}}, "r",
                                compaction=compaction or {"enabled": False}))
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    d = session.create(work, interactive=True)
    c = control.Controller(d, work)
    try:
        for text in texts:
            c.send(text)
            wait_until(lambda: not c.busy, what=f"the reply for {text!r}")
        return srv, work, d, c
    except BaseException:
        c.close()
        srv.close()
        raise


def _human_texts(item: dict) -> str:
    return textutil.user_item_text(item).strip()


def _remove_human_user(d: Path, text: str, occurrence: int = 0) -> None:
    path = d / "transcript.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    found = 0
    kept = []
    for item in data["items"]:
        if item.get("role") == "user" and item.get("type") == "message":
            human = _human_texts(item)
            if human == text or human.endswith("\n" + text):
                if found == occurrence:
                    found += 1
                    continue
                found += 1
        kept.append(item)
    assert found > occurrence
    data["items"] = kept
    path.write_text(json.dumps(data), encoding="utf-8")


def test_rewind_and_branch_refuse_when_manual_deletion_shifts_matching_journal_messages(tmp_path):
    """With complete origins, a removed earlier matching message must block the cut instead of silently choosing C."""
    srv, work, d, c = _turns_with_texts(tmp_path, ["please continue", "continue", "continue now"],
                                        ["first reply", "second reply", "third reply"])
    try:
        origins = json.loads((d / ".state" / "meta.json").read_text(encoding="utf-8"))["user_origins"]
        assert origins["complete"] is True and len(origins["digests"]) == 3
        _remove_human_user(d, "please continue")
        removed_items = json.loads((d / "transcript.json").read_text(encoding="utf-8"))["items"]
        remaining = [_human_texts(item) for item in removed_items
                     if item.get("role") == "user" and item.get("type") == "message"]
        assert any(text == "continue" for text in remaining) and "continue now" in remaining
        assert not any(text.endswith("please continue") for text in remaining)
        c.close()
        reopened = control.Controller(d, work)
        try:
            before = tree_bytes(d)
            with pytest.raises(control.ControlError):
                reopened.rewind(1, "conversation")
            assert tree_bytes(d) == before
            scripts_before = sorted(p.name for p in session.sessions_dir().iterdir() if p.is_dir())
            with pytest.raises(control.ControlError):
                reopened.branch(0)
            assert sorted(p.name for p in session.sessions_dir().iterdir() if p.is_dir()) == scripts_before
        finally:
            reopened.close()
    finally:
        srv.close()


def test_rewind_refuses_after_compaction_retires_a_matching_message_from_origins(tmp_path):
    """Compaction legitimately drops A from the registry, but the journal still proves the ordinal shifted."""
    response_script = [[say("first reply " + "y" * 1000)], [say("second reply")], [say("third reply")],
                       [say("checkpoint summary")]]
    srv = FakeResponses(response_script)
    fresh = home()
    compaction = {"enabled": True, "threshold_tokens": 100, "keep_recent_tokens": 200}
    settings = responses_profile(srv.url, "fake")
    try:
        write_doc(fresh, config_doc({"r": {"name": "R", "config": settings}}, "r",
                                   compaction={"enabled": False}))
        work = tmp_path / "work"
        work.mkdir()
        d = session.create(work, interactive=True)
        agent = Agent(d)
        agent.log_to_stderr = False
        agent.start()
        for index, text in enumerate(["please continue " + "x" * 8000, "continue", "continue now"]):
            assert agent.submit(text) == ("replied", response_script[index][0]["content"][0]["text"])
        agent.cfg["compaction"] = compaction
        assert agent.compact_context() is True
        c = control.Controller(d, work)
        try:
            meta = json.loads((d / ".state" / "meta.json").read_text(encoding="utf-8"))
            digests = meta["user_origins"]["digests"]
            assert meta["user_origins"]["complete"] is True and len(digests) == 2
            items = json.loads((d / "transcript.json").read_text(encoding="utf-8"))["items"]
            humans = [textutil.user_item_text(item).strip() for item in items
                      if item.get("role") == "user" and item.get("type") == "message"]
            assert any(text == "continue" for text in humans) and "continue now" in humans
            assert not any(text.startswith("please continue") for text in humans)
            before = tree_bytes(d)
            with pytest.raises(control.ControlError):
                c.rewind(1, "conversation")
            assert tree_bytes(d) == before
        finally:
            c.close()
    finally:
        srv.close()


def test_rewind_repeated_digest_refuses_and_unrelated_deletion_still_allows_good_cut(tmp_path):
    """A duplicate digest deletion blocks a split; deleting an unrelated message does not block the requested cut."""
    srv, work, d, c = _turns_with_texts(
        tmp_path, ["intro", "continue", "continue", "tail"],
        ["one", "two", "three", "four"])
    try:
        _remove_human_user(d, "continue", 0)
        c.close()
        reopened = control.Controller(d, work)
        try:
            with pytest.raises(control.ControlError):
                reopened.rewind(1, "conversation")
        finally:
            reopened.close()
    finally:
        srv.close()

    srv2, work2, d2, c2 = _turns_with_texts(
        tmp_path / "second", ["please continue", "unrelated question", "continue", "continue now"],
        ["one", "two", "three", "four"])
    try:
        _remove_human_user(d2, "unrelated question")
        c2.close()
        reopened = control.Controller(d2, work2)
        try:
            result = reopened.rewind(2, "conversation")
            assert result["text"] == "continue"
            humans = [textutil.user_item_text(item) for item in reopened.agent.items
                      if item.get("role") == "user" and item.get("type") == "message"]
            assert any("please continue" in text for text in humans)
            assert not any(text.strip() == "continue" for text in humans[1:])
        finally:
            reopened.close()
    finally:
        srv2.close()


def test_rewind_cuts_rejected_attachment_message_after_unrelated_manual_deletion(tmp_path):
    """Deleting an unrelated earlier message must not let a rejected-image marker block the requested cut."""
    srv = FakeResponses([
        [say("one")],
        ("error", 400, {"error": {"message": "This model does not support image input"}}),
        [say("two")],
        [say("three")],
    ])
    fresh = home()
    try:
        write_doc(fresh, config_doc({"r": {"name": "R", "config": responses_profile(srv.url, "fake")}}, "r",
                                    compaction={"enabled": False}))
        work = tmp_path / "work"
        work.mkdir()
        d = session.create(work, interactive=True)
        c = control.Controller(d, work)
        try:
            c.send("intro")
            wait_until(lambda: not c.busy, what="the intro reply")
            c.send("hello", images=[("pic.png", base64.b64decode(PNG.split(",", 1)[1]))])
            wait_until(lambda: not c.busy, what="the rejected-image reply")
            c.send("tail")
            wait_until(lambda: not c.busy, what="the tail reply")
        finally:
            c.close()
        assert len(srv.requests) == 4
        assert "input_image" in json.dumps(srv.requests[1]["input"])
        assert providers.IMAGE_REMOVED not in json.dumps(srv.requests[1]["input"])
        assert providers.IMAGE_REMOVED in json.dumps(srv.requests[2]["input"])
        meta = json.loads((d / ".state" / "meta.json").read_text(encoding="utf-8"))
        assert meta["user_origins"]["complete"] is True
        assert len(meta["user_origins"]["digests"]) == 3
        items = json.loads((d / "transcript.json").read_text(encoding="utf-8"))["items"]
        assert providers.IMAGE_REMOVED in json.dumps(items, ensure_ascii=False)
        assert not any(part.get("type") == "input_image" for item in items
                       for part in (item.get("content") if isinstance(item.get("content"), list) else [])
                       if isinstance(part, dict))
        _remove_human_user(d, "intro")
        remaining = [_human_texts(item) for item in json.loads(
            (d / "transcript.json").read_text(encoding="utf-8"))["items"]
            if item.get("role") == "user" and item.get("type") == "message"]
        assert any(providers.IMAGE_REMOVED in text for text in remaining)
        assert any(text == "tail" for text in remaining)
        assert not any(text.endswith("intro") for text in remaining)
        reopened = control.Controller(d, work)
        try:
            result = reopened.rewind(1, "conversation")
            assert result["text"] == "hello"
            kept = json.loads((d / "transcript.json").read_text(encoding="utf-8"))["items"]
            assert "hello" not in json.dumps(kept, ensure_ascii=False)
            assert "tail" not in json.dumps(kept, ensure_ascii=False)
            assert any(item.get("role") == "assistant" and "one" in json.dumps(item) for item in kept)
        finally:
            reopened.close()
    finally:
        srv.close()


def test_rewind_distinguishes_literal_image_marker_after_deletion_and_refuses_lost_message(tmp_path):
    """A literal marker preserves B when selecting C and cuts before B after deleting A; losing B refuses first."""
    literal = "hello " + providers.IMAGE_REMOVED
    srv = FakeResponses([
        [say("one")],
        ("error", 400, {"error": {"message": "This model does not support image input"}}),
        [say("two")],
        [say("three")],
    ] * 4)
    fresh = home()
    try:
        write_doc(fresh, config_doc({"r": {"name": "R", "config": responses_profile(srv.url, "fake")}}, "r",
                                    compaction={"enabled": False}))

        def send_three(label: str) -> tuple[Path, Path]:
            work = tmp_path / label
            work.mkdir()
            d = session.create(work, interactive=True)
            c = control.Controller(d, work)
            try:
                c.send("intro")
                wait_until(lambda: not c.busy, what=f"the {label} intro reply")
                c.send("hello", images=[("pic.png", base64.b64decode(PNG.split(",", 1)[1]))])
                wait_until(lambda: not c.busy, what=f"the {label} rejected-image reply")
                c.send(literal)
                wait_until(lambda: not c.busy, what=f"the {label} literal-marker reply")
            finally:
                c.close()
            return work, d

        full_work, full_d = send_three("full")
        reopened = control.Controller(full_d, full_work)
        try:
            result = reopened.rewind(2, "conversation")
            assert result["text"] == literal
            kept = json.loads((full_d / "transcript.json").read_text(encoding="utf-8"))["items"]
            humans = [_human_texts(item) for item in kept
                      if item.get("role") == "user" and item.get("type") == "message"]
            assert len(humans) == 2 and any(text.endswith("intro") for text in humans)
            assert any(text == literal for text in humans)
            assert any(item.get("role") == "assistant" and "two" in json.dumps(item) for item in kept)
            assert not any(item.get("role") == "assistant" and "three" in json.dumps(item) for item in kept)
        finally:
            reopened.close()

        lost_work, lost_d = send_three("lost")
        _remove_human_user(lost_d, literal)
        reopened = control.Controller(lost_d, lost_work)
        try:
            before = tree_bytes(lost_d)
            with pytest.raises(control.ControlError):
                reopened.rewind(1, "conversation")
            assert tree_bytes(lost_d) == before
        finally:
            reopened.close()

        work, d = send_three("deleted")
        origins = json.loads((d / ".state" / "meta.json").read_text(encoding="utf-8"))["user_origins"]
        assert origins["complete"] is True and len(origins["digests"]) == 3
        _remove_human_user(d, "intro")
        remaining = [_human_texts(item) for item in json.loads(
            (d / "transcript.json").read_text(encoding="utf-8"))["items"]
            if item.get("role") == "user" and item.get("type") == "message"]
        assert remaining == [literal, literal]
        reopened = control.Controller(d, work)
        try:
            result = reopened.rewind(1, "conversation")
            assert result["text"] == "hello"
            kept = json.loads((d / "transcript.json").read_text(encoding="utf-8"))["items"]
            assert "hello" not in json.dumps(kept, ensure_ascii=False)
            assert providers.IMAGE_REMOVED not in json.dumps(kept, ensure_ascii=False)
            assert any(item.get("role") == "assistant" and "one" in json.dumps(item) for item in kept)
            assert not any(item.get("role") == "assistant"
                           and ("two" in json.dumps(item) or "three" in json.dumps(item)) for item in kept)
        finally:
            reopened.close()
        assert len(srv.requests) == 12

        # * Selecting the literal C after deleting A must keep split rejected-image B and its reply.
        reverse_work, reverse_d = send_three("reverse")
        _remove_human_user(reverse_d, "intro")
        reopened = control.Controller(reverse_d, reverse_work)
        try:
            result = reopened.rewind(2, "conversation")
            assert result["text"] == literal
            kept = json.loads((reverse_d / "transcript.json").read_text(encoding="utf-8"))["items"]
            humans = [item for item in kept
                      if item.get("role") == "user" and item.get("type") == "message"]
            assert len(humans) == 1
            assert _human_texts(humans[0]) == literal
            parts = [part.get("text") for part in humans[0].get("content", [])]
            assert parts == ["hello", providers.IMAGE_REMOVED]
            assert "".join(parts) == "hello" + providers.IMAGE_REMOVED
            assert "".join(parts) != literal
            assert any(item.get("role") == "assistant" and "two" in json.dumps(item) for item in kept)
            assert not any(item.get("role") == "assistant" and "three" in json.dumps(item) for item in kept)
        finally:
            reopened.close()
        assert len(srv.requests) == 16
    finally:
        srv.close()


def test_rewind_legacy_incomplete_origins_keep_heuristic_without_substituting_missing_ordinals():
    """Legacy incomplete origins keep note barriers, refuse missing ordinals and preserve the 4-argument caller."""
    note = {"role": "user", "content": [{"type": "input_text", "text": "[harness] status"}]}
    first = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "continue"}]}
    second = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "continue now"}]}
    items = [first, note, second]
    legacy = {"version": 1, "complete": False, "digests": []}
    assert textutil.rewind_cut_point(items, None, "continue", 1, origins=legacy) == 2
    assert textutil.rewind_cut_point(items, None, "continue", 2, origins=legacy) is None
    assert textutil.rewind_cut_point(items, None, "continue", 2) == 2
    view = {"type": "message", "role": "user", "content": [
        {"type": "input_text", "text": "[harness] view_image pic.png"}]}
    assert textutil.rewind_cut_point([first, view, second], {"items": 1}, "continue", 0) == 0


def test_rewind_rejected_image_markers_keep_literal_text_and_drop_only_proven_suffix():
    """Search ignores only rejected-image markers proven by journal text/images; literal markers stay searchable."""
    marker = providers.IMAGE_REMOVED
    second = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "continue now"}]}
    literal = "literal " + marker
    merged = {"type": "message", "role": "user",
              "content": [{"type": "input_text", "text": literal + marker}]}
    literal_users = [{"kind": "user", "text": literal, "images": 1}]
    literal_origins = {"version": 1, "complete": True, "digests": [textutil.user_digest(merged, RESPONSES)]}
    assert textutil.rewind_cut_point([merged, second], {"items": 1}, literal, 0,
                                     origins=literal_origins, users=literal_users, provider=RESPONSES) == 0
    assert textutil.rewind_cut_point([merged, second], {"items": 1}, marker, 0,
                                     origins=literal_origins, users=literal_users, provider=RESPONSES) == 0
    injected = {"type": "message", "role": "user",
                "content": [{"type": "input_text", "text": "hello" + marker}]}
    injected_users = [{"kind": "user", "text": "hello", "images": 1}]
    injected_origins = {"version": 1, "complete": True, "digests": [textutil.user_digest(injected, RESPONSES)]}
    assert textutil.rewind_cut_point([injected], None, "hello", 0,
                                     origins=injected_origins, users=injected_users, provider=RESPONSES) == 0
    assert textutil.rewind_cut_point([injected], None, marker, 0,
                                     origins=injected_origins, users=injected_users, provider=RESPONSES) is None


def test_rewind_rejected_image_markers_refuse_ambiguous_evidence_and_duplicate_digests():
    """Unproven marker multiplicity and a duplicated digest across membership both block the cut before mutation."""
    marker = providers.IMAGE_REMOVED
    unproven = {"type": "message", "role": "user",
                "content": [{"type": "input_text", "text": "hello" + marker + marker}]}
    origins = {"version": 1, "complete": True, "digests": [textutil.user_digest(unproven, RESPONSES)]}
    assert textutil.rewind_cut_point([unproven], None, marker, 0, origins=origins,
                                     users=[{"kind": "user", "text": "hello", "images": 1}],
                                     provider=RESPONSES) is None
    same_text = "continue"
    human = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": same_text}]}
    duplicate = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": same_text}]}
    origins2 = {"version": 1, "complete": True, "digests": [textutil.user_digest(human, RESPONSES)]}
    assert textutil.rewind_cut_point([human, duplicate], {"items": 1}, same_text, 0,
                                     origins=origins2, provider=RESPONSES) is None


# ---- controller pending route / lease / recovery ------------------------------------------------------------------ #
def test_busy_controller_pending_route_uses_immutable_snapshot_after_profile_edit(client, monkeypatch):
    """A pick while busy resolves one snapshot; editing the profile afterwards cannot redirect the handoff."""
    gate = threading.Event()
    entered = threading.Event()
    srv_a = FakeResponses([[say("first reply")]])
    srv_b = FakeChat([{"content": "pending route reply"}, {"content": "next turn reply"}])
    srv_b2 = FakeChat([{"content": "must not be used"}])
    try:
        original_script = srv_a.script
        def hold(body):
            entered.set()
            gate.wait(30)
            return original_script[0]
        srv_a.script = [hold]
        profiles = {"a": {"name": "A", "config": responses_profile(srv_a.url, "model-a")},
                    "b": {"name": "B", "config": chat_profile(srv_b.url, "picked-model")}}
        write_doc(home(), config_doc(profiles, "a"))
        session.set_trust(client.hub.cwd, True)
        sid = client.request("/api/sessions", {})[1]["id"]
        c = client.hub.controller(sid)
        c.send("start busy turn")
        assert entered.wait(30)
        wait_until(lambda: c.busy, what="the running turn")
        c.configure("route", {"connection_id": "b", "model": "picked-model"})
        state = c.state()
        assert c.pending and state["pending"]["connection_id"] == "b"
        assert state["pending"]["model"] == "picked-model"
        assert session.read_settings()["active_connection"] == "a"

        edited = chat_profile(srv_b2.url, "edited-model")
        changed = client.request("/api/workbench/connection",
                                 {"id": "b", "name": "B edited", "config": edited})
        assert changed[0] == 200, changed
        assert c.state()["pending"]["model"] == "picked-model"
        gate.set()
        wait_until(lambda: not c.busy, what="the pending route handoff")
        cfg = c.agent.cfg
        assert cfg["connection_id"] == "b" and cfg["model"] == "picked-model"
        assert cfg["api_base"] == srv_b.url and cfg["provider"] == CHAT
        assert session.read_settings()["active_connection"] == "a"
        c.send("next turn")
        wait_until(lambda: not c.busy, what="the turn on the pending destination")
        assert len(srv_b.requests) == 1 and srv_b.requests[0]["model"] == "picked-model"
        assert srv_b2.requests == []
        transcript = json.loads((c.dir / "transcript.json").read_text(encoding="utf-8"))["items"]
        assert any(item.get("role") == "user" and "start busy turn" in json.dumps(item) for item in transcript)
        assert any(item.get("role") == "user" and "next turn" in json.dumps(item) for item in transcript)
    finally:
        srv_a.close()
        srv_b.close()
        srv_b2.close()


@pytest.mark.parametrize("interrupt", [False, True], ids=["error", "interrupt"])
def test_route_conversion_rolls_back_on_error_interrupt_and_recovers_idempotently(tmp_path, monkeypatch,
                                                                                     interrupt):
    """A failed or interrupted dialect switch restores every original byte; a crashed record recovers twice."""
    srv = FakeResponses([[say("hello")]])
    try:
        work = tmp_path / "work"
        work.mkdir()
        write_doc(home(), config_doc({"r": {"name": "R", "config": responses_profile(srv.url, "model-a")}}, "r"))
        d = session.create(work, interactive=True)
        c = control.Controller(d, work)
        c.send("first")
        wait_until(lambda: not c.busy, what="the first turn")
        c.close()
        srv.close()
        srv = None
        cfg_before = (d / "config.json").read_bytes()
        transcript_before = (d / "transcript.json").read_bytes()
        meta_before = (d / ".state" / "meta.json").read_bytes()
        last_good_before = (d / ".state" / "transcript.last_good.json").read_bytes()

        def write_routes() -> None:
            write_doc(home(), config_doc({
                "r": {"name": "R", "config": responses_profile("http://127.0.0.1:9/v1", "model-a")},
                "chat": {"name": "Chat", "config": chat_profile("https://chat.example/v1", "chat-model",
                                                               auth="api_key", api_key_env="CHAT_KEY")}},
                "r"))

        write_routes()
        monkeypatch.setenv("CHAT_KEY", "fixture-chat-key")

        original_replace = os.replace
        failed = []

        def refuse_session_config(source, destination, *args, **kwargs):
            if (not failed and Path(destination).resolve() == (d / "config.json").resolve()
                    and (d / ".state" / "route-change.json").exists()):
                failed.append(True)
                if interrupt:
                    raise KeyboardInterrupt()
                raise OSError("fixture route publication failure")
            return original_replace(source, destination, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", refuse_session_config)
            c2 = control.Controller(d, work)
            expected = KeyboardInterrupt if interrupt else control.ControlError
            try:
                with pytest.raises(expected):
                    c2.configure("route", {"connection_id": "chat", "model": "chat-model"})
            finally:
                c2.close()
        assert (d / "config.json").read_bytes() == cfg_before
        assert (d / "transcript.json").read_bytes() == transcript_before
        assert (d / ".state" / "meta.json").read_bytes() == meta_before
        assert (d / ".state" / "transcript.last_good.json").read_bytes() == last_good_before
        assert not (d / ".state" / "route-change.json").exists()
        assert not list((d / ".state").glob("route-before-*.bak"))

        # * Leaving the conversion context unexited simulates a crash with the recovery record still on disk.
        held = routes.conversion(d)
        held.__enter__()
        (d / "config.json").write_text(json.dumps({"model": "half"}), encoding="utf-8")
        (d / "transcript.json").write_text(json.dumps({"items": []}), encoding="utf-8")
        assert (d / ".state" / "route-change.json").exists()
        sid = d.name
        crashed_api = Client(tmp_path / "crashed-api")
        try:
            status, view = crashed_api.request(f"/api/sessions/{sid}")
            assert status == 200 and view["state"]["id"] == sid
        finally:
            crashed_api.close()
        assert (d / "config.json").read_bytes() == cfg_before
        assert (d / "transcript.json").read_bytes() == transcript_before
        assert not (d / ".state" / "route-change.json").exists()
        assert not list((d / ".state").glob("route-before-*.bak"))

        second_api = Client(tmp_path / "second-api")
        try:
            assert second_api.request(f"/api/sessions/{sid}")[0] == 200
        finally:
            second_api.close()
        assert (d / "config.json").read_bytes() == cfg_before
        assert (d / "transcript.json").read_bytes() == transcript_before

        write_routes()
        routed_api = Client(tmp_path / "routed-api")
        try:
            before_route = (d / "config.json").read_bytes()
            status, problem = routed_api.request(f"/api/sessions/{sid}/config",
                                                 {"key": "route",
                                                  "value": {"connection_id": "missing", "model": "x"}})
            assert status in (400, 409), problem
            assert (d / "config.json").read_bytes() == before_route
            status, result = routed_api.request(f"/api/sessions/{sid}/config",
                                                {"key": "route",
                                                 "value": {"connection_id": "chat", "model": "chat-model"}})
            assert status == 200, result
            cfg = json.loads((d / "config.json").read_text(encoding="utf-8"))
            assert cfg["provider"] == CHAT and cfg["model"] == "chat-model"
            assert cfg["connection_id"] == "chat" and cfg["api_base"] == "https://chat.example/v1"
        finally:
            routed_api.close()
    finally:
        if srv is not None:
            srv.close()


def test_two_clients_share_flags_and_accounting_only_journal_rows_do_not_hide_changes(tmp_path):
    """A second client sees preference handoffs; only a complete accounting batch skips invalidation."""
    srv = FakeResponses([[say("ready")]])
    try:
        write_doc(home(), config_doc({"r": {"name": "R", "config": responses_profile(srv.url, "fake")}}, "r"))
        one = Client(tmp_path / "one")
        two = Client(tmp_path / "two")
        try:
            session.set_trust(one.hub.cwd, True)
            sid = one.request("/api/sessions", {})[1]["id"]
            seen = []
            one.events(sid, seen)
            assert one.request(f"/api/sessions/{sid}/message", {"text": "question"}) == (200, {"result": "started"})
            wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the first turn")
            detail_two = two.request(f"/api/sessions/{sid}")
            assert detail_two[0] == 200
            c_one = one.hub.controller(sid)
            c_two = two.hub.controller(sid)
            turn = c_two.suggestion_turn
            assert turn is not None
            events = []
            c_two.listeners.append(events.append)
            journal = c_two.dir / "log" / "journal.jsonl"
            with journal.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"ts": time.time(), "turn": 1, "kind": "model_call"}) + "\n")
            c_two.state()
            assert c_two.suggestion_turn == turn
            assert not [e for e in events if e.get("type") == "external"]

            with journal.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"ts": 1, "kind": "keepalive"}) + "\n" + "not-json\n")
            before_size = c_two.journal_size
            c_two.state()
            assert c_two.suggestion_turn is None, (before_size, c_two.journal_size, journal.stat().st_size, events)
            assert c_two.journal_size == journal.stat().st_size

            c_one.configure("next_question", True)
            assert two.request(f"/api/sessions/{sid}")[1]["state"]["next_question"] is True
            c_one.configure("next_question", False)
            assert two.request(f"/api/sessions/{sid}")[1]["state"]["next_question"] is False
        finally:
            one.close()
            two.close()
    finally:
        srv.close()


def test_headless_cold_interrupt_before_turn_keeps_history_and_one_terminal_result(tmp_path, monkeypatch):
    """Ctrl+C while a resumed headless process loads does not rewrite history or duplicate the finish record."""
    srv = FakeResponses([[say("first answer")]])
    try:
        write_doc(home(), config_doc({"r": {"name": "R", "config": responses_profile(srv.url, "fake")}}, "r"))
        work = tmp_path / "work"
        work.mkdir()
        d = session.create(work, interactive=True)
        agent = Agent(d)
        agent.log_to_stderr = False
        agent.start()
        assert agent.submit("first question") == ("replied", "first answer")
        transcript_before = (d / "transcript.json").read_bytes()
        meta_before = (d / ".state" / "meta.json").read_bytes()
        journal_before = (d / "log" / "journal.jsonl").read_bytes()
        finish_count = journal_before.count(b'"kind": "finish"')

        original_read_bytes = Path.read_bytes
        interrupted = []

        def interrupt_config_read(path):
            if not interrupted and Path(path).resolve() == (d / "config.json").resolve():
                interrupted.append(True)
                raise KeyboardInterrupt()
            return original_read_bytes(path)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "read_bytes", interrupt_config_read)
            out = io.StringIO()
            rc, summary = headless.run_headless(d, stderr=io.StringIO(), json_out=out, message="second question")
        assert (rc, summary) == (130, "")
        events = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        assert events[0]["type"] == "session" and events[0]["resumed"] is True
        results = [event for event in events if event["type"] == "result"]
        assert len(results) == 1 and results[0] is events[-1]
        assert results[0]["status"] == "interrupted" and results[0]["session"] == str(d)
        assert (d / "transcript.json").read_bytes() == transcript_before
        assert (d / ".state" / "meta.json").read_bytes() == meta_before
        assert (d / "log" / "journal.jsonl").read_bytes().count(b'"kind": "finish"') == finish_count
    finally:
        srv.close()
