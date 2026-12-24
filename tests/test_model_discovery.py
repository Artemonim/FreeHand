"""Every model picker shares safe errors and short, offline discovery requests."""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from freehand import cli, model_catalog, session
from freehand.runtime import auth
from waiting import wait_until
import test_connections as conn
import test_workbench as wb

client = wb.client
PRIVATE = "fixture-private-response"


@pytest.fixture
def model_service():
    release = threading.Event()
    paths = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            paths.append(self.path)
            if self.server.silent:
                release.wait(15)
                return
            data = json.dumps({"type": "error", "error": {
                "type": "authentication_error", "message": PRIVATE}}).encode()
            self.send_response(self.server.status, PRIVATE)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.status = 401
    server.silent = False
    server.base = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert all(path.startswith("/v1/models") for path in paths), paths


def configure(client, service, provider="openai-responses"):
    base = service.base + "/v1"
    return conn.add(client, "Discovery fixture", config={
        "provider": provider, "api_base": base, "auth": "api_key", "model": "fixture-model",
    }, key="fixture-only", default=True)


def command():
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    return subprocess.run([sys.executable, "-m", "freehand", "models"],
                          capture_output=True, text=True, env=env, timeout=12)


@pytest.mark.parametrize("provider", ["openai-responses", "openai-chat"])
@pytest.mark.parametrize("status,code,detail", [(401, "unauthorized", "401"),
                                              (404, "unsupported", "manually"),
                                              (405, "unsupported", "manually")])
def test_api_and_cli_use_settings_safe_errors(client, model_service, provider, status, code, detail):
    model_service.status = status
    cid = configure(client, model_service, provider)
    sid = wb.create(client)
    before = session.settings_path().read_bytes()
    status, expected = wb.post(client, "connection-models", id=cid)
    assert status == 502 and expected["code"] == "discovery_" + code
    assert detail in expected["error"] and PRIVATE not in str(expected)
    for route in ["/api/models", f"/api/sessions/{sid}/models"]:
        status, result = client.request(route)
        assert status == 502 and result["code"] == expected["code"]
        assert result["error"] == expected["error"]
        assert PRIVATE not in str(result)
    if os.name != "nt":
        result = command()
        assert result.returncode == 1 and not result.stdout
        assert result.stderr.strip() == expected["error"]
    assert session.settings_path().read_bytes() == before


@pytest.mark.parametrize("error", [LookupError(PRIVATE), KeyError(PRIVATE), RuntimeError(PRIVATE),
                                  TimeoutError(PRIVATE), auth.AuthError(PRIVATE)])
def test_untrusted_exception_text_never_reaches_a_picker(client, monkeypatch, capsys, error):
    conn.add(client, default=True)
    sid = wb.create(client)

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(model_catalog, "models_now", fail)
    for route in ["/api/models", f"/api/sessions/{sid}/models"]:
        status, result = client.request(route)
        assert status == 502 and result["code"].startswith("discovery_")
        assert PRIVATE not in str(result)
    monkeypatch.setattr(auth, "get_json", fail)
    assert cli.cmd_models(argparse.Namespace(provider=None, sync=False)) == 1
    assert capsys.readouterr().err.strip() == result["error"]


def test_missing_kimi_key_keeps_freehands_own_guidance(client, monkeypatch):
    variable = "FREEHAND_FIXTURE_MISSING_MODEL_KEY"
    monkeypatch.delenv(variable, raising=False)
    conn.add(client, config={"provider": "openai-chat", "api_base": "https://api.kimi.ai/coding/v1",
                             "model": "k3.1-pro", "auth": "api_key", "api_key_env": variable}, default=True)
    sid = wb.create(client)
    for route in ["/api/models", f"/api/sessions/{sid}/models"]:
        status, result = client.request(route)
        assert status == 502 and result["code"] == "discovery_credentials"
        assert "freehand login kimi-coding" in result["error"] and variable in result["error"]


def test_chatgpt_cli_bounds_signin_and_model_requests(monkeypatch, capsys):
    session.write_settings({"provider": "openai-responses", "auth": "chatgpt"})
    calls = []

    def record(name, original, result):
        def wrapped(*args, **kwargs):
            bound = inspect.signature(original).bind(*args, **kwargs)
            bound.apply_defaults()
            calls.append((name, bound.arguments["timeout"]))
            return result
        return wrapped

    monkeypatch.setattr(auth.Store, "has_login", lambda self: True)
    monkeypatch.setattr(auth.Store, "access_token", record("token", auth.Store.access_token, "fixture-only"))
    monkeypatch.setattr(auth, "list_models", record("list", auth.list_models, []))
    monkeypatch.setattr(session, "refresh_models", record("metadata", session.refresh_models, []))
    assert cli.cmd_models(argparse.Namespace(provider=None, sync=False)) == 0
    assert calls == [("token", 60), ("list", 5), ("metadata", 5)]
    assert not capsys.readouterr().err


@pytest.mark.posix_only
@pytest.mark.parametrize("provider", ["openai-responses", "openai-chat"])
def test_cli_times_out_without_retrying_a_silent_service(client, model_service, provider):
    configure(client, model_service, provider)
    model_service.silent = True
    start = time.monotonic()
    result = command()
    assert 4 <= time.monotonic() - start < 10
    assert result.returncode == 1 and not result.stdout
    assert result.stderr.strip() == "Connection check timed out. Try again later."


def test_the_model_list_is_kept_and_fetched_again_behind_it_when_old(monkeypatch):
    calls = []
    monkeypatch.setattr(model_catalog, "_fetch_models", lambda cfg: calls.append(1) or [f"m{len(calls)}"])
    cfg = {"provider": "openai-responses", "api_base": "https://example.test/v1", "api_key_env": "K"}
    assert model_catalog.models_now(cfg) == ["m1"] and model_catalog.models_now(cfg) == ["m1"] and len(calls) == 1
    model_catalog.warm_models(cfg)
    monkeypatch.setattr(model_catalog, "WARM", True)
    key = model_catalog.models_key(cfg)
    model_catalog._models_seen[key] = (time.time() - model_catalog.MODELS_FRESH_S - 1, ["m1"])
    assert model_catalog.models_now(cfg) == ["m1"]
    wait_until(lambda: model_catalog._models_seen[key][1] == ["m2"], what="the list fetched again")
    other = {**cfg, "api_base": "https://other.test/v1"}
    model_catalog.warm_models(other)
    wait_until(lambda: model_catalog.models_key(other) in model_catalog._models_seen, what="the warm fetch")
    assert len(calls) == 3
