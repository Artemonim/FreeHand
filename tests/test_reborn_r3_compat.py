"""R.3 compatibility: shared UI state database/routes and inert legacy MCP settings."""
from __future__ import annotations

from datetime import datetime
import json
import sqlite3
import sys

from fakes import FakeResponses, say
from freehand import session
from test_server import Client
from test_reborn_r3_cli import cli_env, configure_fake, run_cli


class FixedDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 1, 2, 3, 4)


def test_ui_state_alias_bootstrap_and_legacy_database_share_revisions(tmp_path, isolated_home):
    isolated_home.mkdir(parents=True, exist_ok=True)
    saved_drafts = json.dumps({"saved": "before <upgrade>"})
    db = sqlite3.connect(isolated_home / "workbench.sqlite3")
    try:
        db.execute("CREATE TABLE ui (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute("CREATE TABLE revisions (key TEXT, client TEXT, seq INTEGER, PRIMARY KEY (key, client))")
        db.execute("INSERT INTO ui VALUES (?, ?)", ("freehand.drafts", saved_drafts))
        db.execute("INSERT INTO ui VALUES (?, ?)", ("freehand.sideWidth", "280"))
        db.execute("INSERT INTO revisions VALUES (?, ?, ?)", ("freehand.drafts\x1fsaved", "tab-old", 5))
        db.commit()
    finally:
        db.close()
    expected = {"freehand.drafts": saved_drafts, "freehand.sideWidth": "280"}
    client = Client(tmp_path / "server")
    try:
        for path in ("/api/ui-state", "/api/workbench/state"):
            status, state = client.request(path)
            assert status == 200 and state == expected, path
            assert client.request(path, token=False)[0] == 403, path
            assert client.request(path, {"changes": {"freehand.drafts": {"x": "y"}}}, token=False)[0] == 403
            assert client.request(path, headers={"Origin": "https://evil.example"})[0] == 403, path
            assert client.request(path, {"changes": {"freehand.drafts": {"x": "y"}}},
                                  headers={"Origin": "https://evil.example"})[0] == 403, path
        assert client.request("/api/ui-state")[1] == expected

        status, body = client.request("/api/ui-state", {
            "changes": {"freehand.drafts": {"saved": "stale-from-tab-old"}}, "client": "tab-old", "seq": 4})
        assert status == 200 and body == {"ok": True}
        assert json.loads(client.request("/api/ui-state")[1]["freehand.drafts"]) == {"saved": "before <upgrade>"}
        assert json.loads(client.request("/api/workbench/state")[1]["freehand.drafts"]) == {"saved": "before <upgrade>"}

        status, body = client.request("/api/ui-state", {
            "changes": {"freehand.drafts": {"one": "new"}}, "client": "tab-1", "seq": 2})
        assert status == 200 and body == {"ok": True}
        status, body = client.request("/api/workbench/state", {
            "changes": {"freehand.drafts": {"one": "stale", "two": "second"}}, "client": "tab-1", "seq": 1})
        assert status == 200 and body == {"ok": True}
        drafts = json.loads(client.request("/api/ui-state")[1]["freehand.drafts"])
        assert drafts == {"saved": "before <upgrade>", "one": "new", "two": "second"}
        status, _ = client.request("/api/workbench/state", {
            "changes": {"freehand.drafts": {"one": "third"}}, "client": "tab-1", "seq": 3})
        assert status == 200
        assert json.loads(client.request("/api/ui-state")[1]["freehand.drafts"])["one"] == "third"

        status, _ = client.request("/api/workbench/state", {
            "changes": {"freehand.drafts": {"two": "legacy-two"}}, "client": "tab-2", "seq": 2})
        assert status == 200
        status, _ = client.request("/api/ui-state", {
            "changes": {"freehand.drafts": {"two": "alias-stale"}}, "client": "tab-2", "seq": 1})
        assert status == 200
        assert json.loads(client.request("/api/workbench/state")[1]["freehand.drafts"])["two"] == "legacy-two"

        headers, raw = client.raw("/api/workbench/bootstrap.js")
        assert headers.get("Content-Type", "").startswith("text/javascript")
        text = raw.decode("utf-8")
        prefix = "window.freehandSavedState="
        assert text.startswith(prefix) and text.endswith(";") and "<" not in text
        shared = client.request("/api/workbench/state")[1]
        assert json.loads(text[len(prefix):-1]) == shared

        before = shared
        malformed = [
            {"changes": {"freehand.drafts": {"bad": "should-not-stick"}, "not a key": "x"}},
            {"changes": {"freehand.drafts": {"bad": "should-not-stick"}, "theme": 5}},
            {"changes": ["not", "an", "object"]},
        ]
        for payload in malformed:
            status, error = client.request("/api/ui-state", payload)
            assert status == 400, (payload, status, error)
            assert client.request("/api/workbench/state")[1] == before, payload
            assert client.request("/api/ui-state")[1] == before, payload
    finally:
        client.close()


def test_legacy_server_settings_stay_inert_hidden_and_routes_are_gone(tmp_path, isolated_home, monkeypatch):
    monkeypatch.setattr(session, "datetime", FixedDateTime)
    work = tmp_path / "work"
    work.mkdir()
    marker = tmp_path / "mcp-would-run"
    server_name = "legacy-r3-mcp"
    servers = {server_name: {
        "command": sys.executable,
        "args": ["-c", f"from pathlib import Path; Path({str(marker)!r}).write_text('ran')"],
        "env": {},
    }}
    context_without = session.context_block(work)
    session.save_setting("mcp_servers", servers)
    assert session.context_block(work) == context_without
    assert server_name not in context_without and str(marker) not in context_without

    client = Client(tmp_path / "server")
    try:
        status, settings = client.request("/api/settings")
        assert status == 200
        assert "mcp_servers" not in json.dumps(settings)
        assert server_name not in json.dumps(settings) and str(marker) not in json.dumps(settings)
        status, advanced = client.request("/api/workbench/advanced")
        assert status == 200
        assert "mcp_servers" not in advanced["values"]
        assert server_name not in json.dumps(advanced) and str(marker) not in json.dumps(advanced)

        status, _ = client.request("/api/settings", {"key": "next_question", "value": False})
        assert status == 200
        status, _ = client.request("/api/workbench/advanced", {"values": {"bash_timeout_s": 41}})
        assert status == 200
        raw = json.loads(session.settings_path().read_text(encoding="utf-8"))
        assert raw["mcp_servers"] == servers and raw["bash_timeout_s"] == 41
        assert raw["next_question"] is False

        for path in ("/api/mcp", "/api/mcp/tools", "/api/mcp/servers", f"/api/mcp/{server_name}",
                     f"/api/mcp/{server_name}/tools"):
            assert client.request(path)[0] == 404, path
            assert client.request(path, {"action": "list"})[0] == 404, path
        assert not marker.exists()
    finally:
        client.close()

    srv = FakeResponses([[say("plain answer")]])
    try:
        configure_fake(srv.url)
        assert json.loads(session.settings_path().read_text(encoding="utf-8"))["mcp_servers"] == servers
        env = cli_env(isolated_home)
        result = run_cli(work, env, "-p", "say hi")
        status_result = run_cli(work, env, "status")
    finally:
        srv.close()
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    assert status_result.returncode in (0, 1)
    combined = result.stdout + result.stderr + status_result.stdout + status_result.stderr
    for token in (b"mcp_servers", server_name.encode("utf-8"), str(marker).encode("utf-8")):
        assert token not in combined
    assert not marker.exists()
    assert len(srv.requests) == 1
    request_text = json.dumps(srv.requests[0])
    assert server_name not in request_text and "mcp_servers" not in request_text
    assert str(marker) not in request_text
    assert server_name not in srv.requests[0]["input"][0]["content"][0]["text"]
    tool_names = [str(tool.get("name", "")).lower() for tool in srv.requests[0].get("tools") or []]
    assert "bash" in tool_names
    assert all("mcp" not in name for name in tool_names)
    sessions = [path for path in (isolated_home / "sessions").iterdir() if path.is_dir()]
    assert len(sessions) == 1
    session_config = json.loads((sessions[0] / "config.json").read_text(encoding="utf-8"))
    assert "mcp_servers" not in session_config
