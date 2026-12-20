"""R.2 Reborn contracts: legacy read/continue, Kimi Coding, prompt-cache golden routes and legacy UIs."""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from html.parser import HTMLParser
from pathlib import Path

import pytest

from fake_providers import FakeChat
from fakes import FakeResponses, say, send_json
from freehand import cli, connections, session
from freehand.runtime import auth, prompt_cache, providers
from repl_driver import wait_until
from test_provider_http import route_https_to_loopback
from test_server import Client
import browser_ui as browser
import test_web_e2e as e2e
import test_web_model_settings as model_settings
import test_workbench as wb
from test_web_workbench import start

chrome_page = e2e.chrome_page

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a0u0AAAAASUVORK5CYII=")
PNG_B64 = base64.b64encode(PNG).decode("ascii")
SECOND_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")
SECOND_PNG_B64 = base64.b64encode(SECOND_PNG).decode("ascii")
DECOY = b"\xff\xd8\xff\xe0not-the-saved-cwd-image"
LOCAL_CONFIG = {"provider": "openai-chat", "api_base": "http://127.0.0.1:9/v1", "auth": "none",
                "model": "local", "api_key_env": "OPENAI_API_KEY"}
IMAGE_MARKER = "image not sent"


def content_state(directory: Path) -> dict[str, bytes]:
    return {p.relative_to(directory).as_posix(): p.read_bytes()
            for p in sorted(directory.rglob("*")) if p.is_file() and not p.name.endswith(".lock")}


def session_dirs() -> list[str]:
    root = session.sessions_dir()
    return sorted(p.name for p in root.iterdir() if p.is_dir()) if root.is_dir() else []


class _ExportedUsers(HTMLParser):
    """Read visible user entries and their attached image URLs from the HTML export."""

    def __init__(self):
        super().__init__()
        self.users: list[tuple[str, list[str]]] = []
        self._text: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "div" and attrs.get("class") == "you":
            self._text = []
            self.users.append(("", []))
        elif tag == "img" and attrs.get("class") == "att" and self.users and self._text is None:
            self.users[-1][1].append(str(attrs.get("src") or ""))

    def handle_data(self, data):
        if self._text is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "div" and self._text is not None:
            self.users[-1] = ("".join(self._text), self.users[-1][1])
            self._text = None


def exported_users(html: bytes) -> list[tuple[str, list[str]]]:
    parser = _ExportedUsers()
    parser.feed(html.decode("utf-8"))
    return parser.users


class FakeModels:
    """Real HTTP boundary for model discovery; every GET records its path and Authorization header."""

    def __init__(self, *models: str) -> None:
        self.models = models
        self.paths: list[str] = []
        self.headers: list[dict[str, str]] = []
        srv = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                srv.paths.append(self.path)
                srv.headers.append({key.lower(): value for key, value in self.headers.items()})
                send_json(self, 200, {"data": [{"id": model} for model in srv.models]})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def make_legacy(tmp_path, sid, provider, items, *, plain=False, journal=None, images=None,
                source_name=None, config_extra=None, work=None, title="Legacy session"):
    work = work or (tmp_path / "saved-work")
    work.mkdir(parents=True, exist_ok=True)
    d = session.sessions_dir() / sid
    (d / ".state").mkdir(parents=True, exist_ok=True)
    if provider == "anthropic":
        config = {"provider": "anthropic", "model": "claude-opus-5-5",
                  "api_base": "https://api.anthropic.com", "workdir": str(work)}
    elif provider == "copilot":
        config = {"provider": "copilot", "model": "auto", "workdir": str(work)}
    else:
        config = {"provider": provider, "model": "gpt-elder", "api_base": "https://api.openai.com/v1",
                  "workdir": str(work)}
    config.update(config_extra or {})
    (d / "config.json").write_text(json.dumps(config), encoding="utf-8")
    (d / "session.json").write_text(json.dumps({
        "id": sid, "title": title, "cwd": str(work), "created": 1732500000,
        "interactive": True, "project": str(work),
    }), encoding="utf-8")
    (d / "transcript.json").write_text(json.dumps(items if plain else {"items": items}), encoding="utf-8")
    (d / ".state" / "meta.json").write_text(json.dumps({
        "turn": 1, "status": "idle", "transcript_provider": source_name or provider,
    }), encoding="utf-8")
    if journal is not None:
        (d / "log").mkdir(exist_ok=True)
        (d / "log" / "journal.jsonl").write_text(
            "".join(json.dumps(event) + "\n" for event in journal), encoding="utf-8")
    if images:
        (d / "images").mkdir(exist_ok=True)
        for name, data in images.items():
            (d / "images" / name).write_bytes(data)
    return d, work


def configure_profiles(profiles: dict[str, dict], active: str) -> None:
    flat = dict(profiles[active]["config"])
    session.write_settings({**flat, "active_connection": active, "connections": profiles})


def local_profiles() -> dict[str, dict]:
    return {"local": {"name": "Local", "config": dict(LOCAL_CONFIG)}}


def destination_server(destination: str):
    if destination == providers.CHAT:
        return FakeChat([{"content": "continued"}])
    return FakeResponses([[say("continued")]])


def add_destination(client: Client, name: str, provider: str, srv_url: str, *, model="target-model") -> str:
    status, made = wb.post(client, "connection", name=name, config={
        "provider": provider, "api_base": srv_url, "model": model, "auth": "none",
        "api_key_env": "OPENAI_API_KEY",
    })
    assert status == 200, made
    return made["id"]


def complete_turn(client: Client, sid: str, text: str) -> list[dict]:
    seen: list[dict] = []
    client.events(sid, seen)
    status, body = client.request(f"/api/sessions/{sid}/message", {"text": text})
    assert (status, body) == (200, {"result": "started"}), body
    wait_until(lambda: any(e.get("type") == "idle" for e in seen), what="the turn to end")
    return seen


def wire_tool_call(body: dict, provider: str) -> tuple[dict, str]:
    if provider == providers.RESPONSES:
        call = next(item for item in body["input"] if item.get("type") == "function_call")
        return json.loads(call["arguments"]), call["call_id"]
    message = next(msg for msg in body["messages"] if msg.get("tool_calls"))
    call = message["tool_calls"][0]
    return json.loads(call["function"]["arguments"]), call["id"]


def test_r2_a01_picture_belongs_only_to_the_user_message_that_carried_it(tmp_path):
    """R2-A01: two users in a journal-less legacy transcript share one stored image without timestamps."""
    items = [
        {"role": "user", "content": [
            {"type": "text", "text": "first with picture"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG_B64}},
        ]},
        {"role": "user", "content": [{"type": "text", "text": "second without picture"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "both seen"}]},
    ]
    source, _ = make_legacy(tmp_path, "20260101-000001-aaaaaa", "anthropic", items, images={"0001.png": PNG})
    configure_profiles(local_profiles(), "local")
    client = Client(tmp_path / "server")
    try:
        status, view = client.request(f"/api/sessions/{source.name}")
        assert status == 200
        assert view["state"]["legacy"]
        users = [entry for entry in view["history"] if entry["type"] == "user"]
        assert [entry["text"] for entry in users] == ["first with picture", "second without picture"]
        assert [entry["pictures"] for entry in users] == [["0001.png"], []]

        status, made = client.request(f"/api/sessions/{source.name}/continue", {"connection_id": "local"})
        assert status == 200, made
        status, continued = client.request(f"/api/sessions/{made['id']}")
        assert status == 200 and continued["state"]["continued_from"] == source.name
        users = [entry for entry in continued["history"] if entry["type"] == "user"]
        assert [entry["text"] for entry in users] == ["first with picture", "second without picture"]
        assert [entry["pictures"] for entry in users] == [["0001.png"], []]
    finally:
        client.close()


def test_rewound_legacy_picture_exports_the_remaining_image_from_http_to_html(tmp_path):
    """A rewound legacy journal keeps image slots: history and export must both show the replacement picture."""
    kept_items = [
        {"role": "user", "content": [
            {"type": "text", "text": "kept question"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": SECOND_PNG_B64}},
        ]},
        {"role": "assistant", "content": [{"type": "text", "text": "kept reply"}]},
    ]
    journal = [
        {"ts": 1000.0, "turn": 1, "kind": "user", "text": "withdrawn question", "images": 1},
        {"ts": 1001.0, "turn": 1, "kind": "assistant", "text": "withdrawn reply"},
        {"ts": 1002.0, "turn": 2, "kind": "rewind", "users": 0},
        {"ts": 1003.0, "turn": 2, "kind": "user", "text": "kept question", "images": 1},
        {"ts": 1004.0, "turn": 2, "kind": "assistant", "text": "kept reply"},
    ]
    source, _ = make_legacy(tmp_path, "20260101-000013-777777", "anthropic", kept_items, journal=journal,
                            images={"0001.png": PNG, "0002.png": SECOND_PNG})
    configure_profiles(local_profiles(), "local")
    client = Client(tmp_path / "server")
    try:
        status, made = client.request(f"/api/sessions/{source.name}/continue", {"connection_id": "local"})
        assert status == 200, made
        ids = (source.name, made["id"])
        status, continued = client.request(f"/api/sessions/{made['id']}")
        assert status == 200 and continued["state"]["continued_from"] == source.name
        for sid in ids:
            status, view = client.request(f"/api/sessions/{sid}")
            assert status == 200
            users = [entry for entry in view["history"] if entry["type"] == "user"]
            assert [entry["text"] for entry in users] == ["kept question"]
            assert [entry["pictures"] for entry in users] == [["0002.png"]]
            assert [entry["text"] for entry in view["history"] if entry["type"] == "assistant"] == ["kept reply"]
            headers, served = client.raw(f"/api/sessions/{sid}/images/0002.png")
            assert headers.get("Content-Type") == "image/png" and served == SECOND_PNG
        for sid in ids:
            headers, html = client.raw(f"/api/sessions/{sid}/export")
            assert headers.get("Content-Type", "").startswith("text/html")
            assert b"kept question" in html and b"withdrawn question" not in html
            assert PNG_B64.encode("ascii") not in html, "export embeds the withdrawn picture"
            assert f"data:image/png;base64,{SECOND_PNG_B64}".encode("ascii") in html
    finally:
        client.close()


def test_legacy_anthropic_and_copilot_open_read_only_through_web_and_cli_export(tmp_path, capsys):
    anthropic_items = [
        {"role": "user", "content": [
            {"type": "text", "text": "Anthropic question"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG_B64}},
        ]},
        {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "anthropic hidden thought", "signature": "sig"},
            {"type": "text", "text": "Anthropic answer"},
            {"type": "tool_use", "id": "toolu_1", "name": "bash", "input": {"command": "echo ok"}},
        ]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1",
                                      "content": [{"type": "text", "text": "Anthropic tool output"}]}]},
        {"role": "assistant", "content": [{"type": "text", "text": "Anthropic final"}]},
    ]
    anthropic, _ = make_legacy(tmp_path, "20260101-000002-bbbbbb", "anthropic", anthropic_items,
                               images={"0001.png": PNG})
    output = anthropic / "log" / "outputs" / "1.txt"
    output.parent.mkdir(parents=True)
    output.write_text("$ echo ok\nAnthropic tool output\n", encoding="utf-8")
    journal = [
        {"ts": 1000.0, "turn": 1, "kind": "user", "text": "Anthropic question", "images": 1},
        {"ts": 1001.0, "turn": 1, "kind": "assistant", "text": "Anthropic answer"},
        {"ts": 1002.0, "turn": 1, "kind": "tool_call", "tool": "bash", "call_id": "c1", "turn": 1,
         "args": json.dumps({"command": "echo ok"})},
        {"ts": 1003.0, "turn": 1, "kind": "tool_result", "tool": "bash", "call_id": "c1", "turn": 1,
         "exit_code": 0, "duration_s": 0.1, "output": str(output)},
        {"ts": 1004.0, "turn": 1, "kind": "assistant", "text": "Anthropic final"},
        {"ts": 1005.0, "turn": 1, "kind": "turn_end", "status": "done"},
    ]
    (anthropic / "log" / "journal.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in journal), encoding="utf-8")
    copilot_items = [
        {"role": "user", "content": [
            {"type": "text", "text": "Copilot question"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + PNG_B64}},
        ]},
        {"role": "assistant", "content": "Copilot answer", "reasoning_content": "copilot hidden thought"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_cp", "type": "function",
             "function": {"name": "bash", "arguments": json.dumps({"command": "echo cp"})}},
        ]},
        {"role": "tool", "tool_call_id": "call_cp", "content": [{"type": "text", "text": "Copilot tool output"}]},
        {"role": "assistant", "content": "Copilot final"},
    ]
    copilot, _ = make_legacy(tmp_path, "20260101-000003-cccccc", "copilot", copilot_items, plain=True,
                             images={"0001.png": PNG})
    snapshots = {anthropic.name: content_state(anthropic), copilot.name: content_state(copilot)}
    client = Client(tmp_path / "server")
    try:
        status, data = client.request(f"/api/sessions/{anthropic.name}")
        assert status == 200 and data["state"]["legacy"]
        history = data["history"]
        assert [e["text"] for e in history if e["type"] == "user"] == ["Anthropic question"]
        assert [e["text"] for e in history if e["type"] == "assistant"] == ["Anthropic answer", "Anthropic final"]
        tool = next(e for e in history if e["type"] == "tool")
        assert tool["name"] == "bash" and tool["output"] == "Anthropic tool output"
        assert next(e for e in history if e["type"] == "user")["pictures"] == ["0001.png"]
        status, data = client.request(f"/api/sessions/{copilot.name}")
        assert status == 200 and data["state"]["legacy"]
        assert [e["text"] for e in data["history"] if e["type"] == "user"] == ["Copilot question"]
        assert [e["text"] for e in data["history"] if e["type"] == "assistant"] == [
            "Copilot answer", "Copilot final"]

        for sid, marker in ((anthropic.name, "Anthropic question"), (copilot.name, "Copilot question")):
            headers, html = client.raw(f"/api/sessions/{sid}/export")
            assert headers.get("Content-Type", "").startswith("text/html") and marker.encode() in html
            headers, body = client.raw(f"/api/sessions/{sid}/export?format=md")
            assert marker.encode() in body
            for action, payload in [
                ("message", {"text": "should be refused"}),
                ("config", {"key": "model", "value": "other"}),
                ("shell", {"command": "echo should not run"}),
            ]:
                status, refusal = client.request(f"/api/sessions/{sid}/{action}", payload)
                assert status == 409 and refusal.get("error"), (action, refusal)
            assert cli.main(["--resume", sid, "-p", "headless continue"]) == 2
            if sys.platform == "win32":
                assert cli.main(["sessions", "export", sid]) == 2   # * native Windows routes sessions to WSL
            else:
                assert cli.main(["sessions", "export", sid]) == 0
                assert marker in capsys.readouterr().out
    finally:
        client.close()
    assert content_state(anthropic) == snapshots[anthropic.name]
    assert content_state(copilot) == snapshots[copilot.name]


def test_corrupt_transcript_shows_last_good_but_never_continues_and_empty_journal_is_rebuilt(tmp_path):
    good_items = [{"role": "user", "content": [{"type": "text", "text": "last accepted question"}]},
                  {"role": "assistant", "content": [{"type": "text", "text": "last accepted answer"}]}]
    damaged, _ = make_legacy(tmp_path, "20260101-000004-dddddd", "anthropic", good_items)
    (damaged / "transcript.json").write_text("{not valid json", encoding="utf-8")
    (damaged / ".state" / "transcript.last_good.json").write_text(
        json.dumps({"items": good_items}), encoding="utf-8")
    configure_profiles(local_profiles(), "local")
    snapshot = content_state(damaged)
    before_settings = session.settings_path().read_bytes()
    before_sessions = session_dirs()
    client = Client(tmp_path / "server")
    try:
        status, view = client.request(f"/api/sessions/{damaged.name}")
        assert status == 200 and view["state"]["legacy"]
        assert [e["text"] for e in view["history"] if e["type"] == "assistant"] == ["last accepted answer"]
        headers, body = client.raw(f"/api/sessions/{damaged.name}/export?format=md")
        assert b"last accepted answer" in body
        status, refusal = client.request(f"/api/sessions/{damaged.name}/continue", {"connection_id": "local"})
        assert status == 409 and refusal.get("error")
        assert session_dirs() == before_sessions
        assert session.settings_path().read_bytes() == before_settings
        assert content_state(damaged) == snapshot
    finally:
        client.close()

    # * A legacy journal-less session with an empty journal rebuilds its events before the fork boundary.
    items = [{"role": "user", "content": [{"type": "text", "text": "empty journal question"}]},
             {"role": "assistant", "content": [{"type": "text", "text": "empty journal answer"}]}]
    rebuilt, _ = make_legacy(tmp_path, "20260101-000005-eeeeee", "anthropic", items)
    (rebuilt / "log").mkdir()
    (rebuilt / "log" / "journal.jsonl").write_text("", encoding="utf-8")
    recorded, _ = make_legacy(tmp_path, "20260101-000006-ffffff", "anthropic", items, journal=[
        {"ts": 5000.0, "turn": 1, "kind": "user", "text": "recorded question"},
        {"ts": 5001.0, "turn": 1, "kind": "assistant", "text": "recorded answer"},
    ])
    original_journal = (recorded / "log" / "journal.jsonl").read_bytes()
    client = Client(tmp_path / "server")
    try:
        status, made = client.request(f"/api/sessions/{rebuilt.name}/continue", {"connection_id": "local"})
        assert status == 200, made
        new_dir = session.sessions_dir() / made["id"]
        events = [json.loads(line) for line in (new_dir / "log" / "journal.jsonl").read_text().splitlines()]
        assert [e.get("text") for e in events if e.get("kind") in ("user", "assistant")] == [
            "empty journal question", "empty journal answer"]
        assert events[-1]["kind"] == "fork"
        status, made = client.request(f"/api/sessions/{recorded.name}/continue", {"connection_id": "local"})
        assert status == 200, made
        new_bytes = (session.sessions_dir() / made["id"] / "log" / "journal.jsonl").read_bytes()
        assert new_bytes.startswith(original_journal)
        assert new_bytes.rstrip().endswith(b'{"kind":"fork"}')
        status, view = client.request(f"/api/sessions/{made['id']}")
        assert [e["text"] for e in view["history"] if e["type"] == "user"] == ["recorded question"]
    finally:
        client.close()


def test_bad_continuation_choices_held_lease_and_disk_failure_leave_no_partial_copy(
        tmp_path, monkeypatch):
    items = [{"role": "user", "content": [{"type": "text", "text": "legacy text"}]},
             {"role": "assistant", "content": [{"type": "text", "text": "legacy reply"}]}]
    source, _ = make_legacy(tmp_path, "20260101-000007-111111", "anthropic", items)
    profiles = {
        "local": {"name": "Local", "config": dict(LOCAL_CONFIG)},
        "nomodel": {"name": "No model", "config": {"provider": "openai-chat", "api_base": "http://127.0.0.1:9/v1",
                                                   "auth": "none"}},
        "noendpoint": {"name": "No endpoint", "config": {"provider": "openai-chat", "model": "m", "auth": "none"}},
        "nokey": {"name": "Kimi without key", "config": {
            "provider": "openai-chat", "api_base": "https://api.kimi.ai/coding/v1", "model": "k3.1-pro",
            "auth": "api_key", "api_key_env": "KIMI_CODE_API_KEY"}},
        "old": {"name": "Old Claude", "config": {"provider": "anthropic", "model": "claude-opus-5-5"}},
    }
    configure_profiles(profiles, "local")
    monkeypatch.delenv("KIMI_CODE_API_KEY", raising=False)
    snapshot = content_state(source)
    before_settings = session.settings_path().read_bytes()
    before_sessions = session_dirs()
    client = Client(tmp_path / "server")
    try:
        for cid in ("nomodel", "noendpoint", "nokey", "old"):
            status, refusal = client.request(f"/api/sessions/{source.name}/continue", {"connection_id": cid})
            assert status == 409 and refusal.get("error"), (cid, status, refusal)
        assert session_dirs() == before_sessions
        assert session.settings_path().read_bytes() == before_settings
        assert content_state(source) == snapshot

        with session.exclusive_lock(source):
            status, refusal = client.request(f"/api/sessions/{source.name}/continue", {"connection_id": "local"})
            assert status == 409 and refusal.get("error")
        assert session_dirs() == before_sessions

        original_rename = Path.rename

        def full_disk(self, target):
            if Path(target).parent == session.sessions_dir():
                raise OSError(28, "No space left on device")
            return original_rename(self, target)

        monkeypatch.setattr(Path, "rename", full_disk)
        status, refusal = client.request(f"/api/sessions/{source.name}/continue", {"connection_id": "local"})
        assert status == 409 and refusal.get("error")
        assert session_dirs() == before_sessions
        assert not list(auth.home().glob("continue-*"))
        assert session.settings_path().read_bytes() == before_settings
        assert content_state(source) == snapshot
    finally:
        client.close()


def test_old_profiles_are_visible_with_warning_and_activation_keeps_flat_gateway_snapshot(tmp_path):
    old_gateway = {"api_base": "https://profile-gateway.example/v1", "api_key_env": "OLD_GW"}
    flat_gateway = {"api_base": "https://flat-gateway.example/v1", "api_key_env": "FLAT_GW"}
    supported = {"provider": "openai-chat", "api_base": "https://work.example/v1", "model": "work",
                 "auth": "api_key", "api_key_env": "WORK_KEY"}
    settings = {
        "provider": "openai-responses", "model": "gpt-old", "gateway": flat_gateway,
        "active_connection": "old",
        "connections": {
            "old": {"name": "Old Gateway", "config": {
                "provider": "openai-responses", "model": "gpt-old", "gateway": old_gateway}},
            "work": {"name": "Work", "config": supported},
        },
    }
    session.write_settings(settings)
    before = session.settings_path().read_bytes()
    client = Client(tmp_path / "server")
    try:
        status, shown = client.request("/api/settings")
        assert status == 200 and shown["warning"] and shown["provider"] == "openai-responses"
        assert session.settings_path().read_bytes() == before
        status, overview = client.request("/api/workbench/connections")
        assert status == 200
        rows = {row["id"]: row for row in overview["items"]}
        assert rows["old"]["warning"] and rows["old"]["credential"]["ready"] is False
        assert rows["work"]["warning"] is None
        assert client.request("/api/sessions", {})[0] == 409
        cfg = session.new_config(client.hub.cwd, interactive=True)
        assert cfg["provider"] == "openai-responses" and cfg.get("gateway") == flat_gateway
        assert session.settings_path().read_bytes() == before

        status, made = wb.post(client, "connection", id="work", operation="activate")
        assert status == 200, made
        after = session.read_settings()
        preserved = {json.dumps(profile["config"].get("gateway"), sort_keys=True)
                     for profile in after["connections"].values() if profile["config"].get("gateway")}
        assert json.dumps(old_gateway, sort_keys=True) in preserved
        assert json.dumps(flat_gateway, sort_keys=True) in preserved
        assert after["active_connection"] != "old"
        assert after["provider"] == "openai-chat" and after["api_base"] == "https://work.example/v1"

        # ! With no free slot, a mismatched flat legacy snapshot is refused instead of overwritten.
        full = {"provider": "openai-responses", "model": "gpt-old", "gateway": flat_gateway,
                "active_connection": "old",
                "connections": {"old": {"name": "Old", "config": {
                    "provider": "openai-responses", "model": "gpt-old", "gateway": old_gateway}},
                    **{f"slot-{i}": {"name": f"Slot {i}", "config": dict(LOCAL_CONFIG)} for i in range(99)}}}
        session.write_settings(full)
        full_bytes = session.settings_path().read_bytes()
        status, refusal = wb.post(client, "connection", id="slot-0", operation="activate")
        assert status == 400 and refusal.get("error"), refusal
        assert session.settings_path().read_bytes() == full_bytes
    finally:
        client.close()


def anthropic_image_items(absolute_image: str) -> list[dict]:
    return [
        {"role": "user", "content": [
            {"type": "text", "text": "Look at these"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG_B64},
             "path": "gone-but-source-wins.png"},
            {"type": "image", "source": {"type": "base64"}, "path": "rel.png"},
            {"type": "image", "path": "rel.png"},
            {"type": "image", "path": absolute_image},
            {"type": "image", "path": "~/home-image.png"},
            {"type": "image", "path": "gone.png"},
            {"type": "image", "path": "note.txt"},
            {"type": "image", "path": os.devnull},
            {"type": "image", "path": "bad\x00name.png"},
            {"type": "image", "source": {"type": "url", "url": "https://example.invalid/image.png"}},
            {"type": "text", "text": "after images"},
        ]},
        {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "anthropic-secret-reasoning", "signature": "sig"},
            {"type": "text", "text": "Calling tool"},
            {"type": "tool_use", "id": "toolu_1", "name": "bash",
             "input": {"command": "true", "nested": {"type": "image", "path": "rel.png"}}},
        ]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": [
            {"type": "text", "text": "kept tool result"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG_B64}},
            {"type": "image", "path": "rel.png"},
            {"type": "image", "path": "gone.png"},
            {"type": "image", "source": {"type": "url", "url": "https://example.invalid/tool.png"}},
        ]}]},
        {"role": "assistant", "content": [{"type": "text", "text": "Anthropic done"}]},
    ]


@pytest.mark.parametrize("legacy_case", ["inline-without-journal-or-files", "partial-inherited-files"])
def test_continued_legacy_uploads_keep_separate_picture_bindings_across_rewind(tmp_path, legacy_case):
    """R2-C01: new uploads never fill missing legacy image slots; history and HTML agree before and after rewind."""
    old_url = f"data:image/png;base64,{PNG_B64}"
    new_url = f"data:image/png;base64,{SECOND_PNG_B64}"
    if legacy_case == "inline-without-journal-or-files":
        items = [
            {"role": "user", "content": [
                {"type": "text", "text": "legacy question"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG_B64}},
            ]},
            {"role": "assistant", "content": [{"type": "text", "text": "legacy answer"}]},
        ]
        journal, images = None, None
        legacy_users = [("legacy question", [])]
        legacy_urls = [("legacy question", [])]
    else:
        items = [
            {"role": "user", "content": [
                {"type": "text", "text": "legacy one"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG_B64}},
            ]},
            {"role": "assistant", "content": [{"type": "text", "text": "legacy reply one"}]},
            {"role": "user", "content": [
                {"type": "text", "text": "legacy two"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG_B64}},
            ]},
            {"role": "assistant", "content": [{"type": "text", "text": "legacy reply two"}]},
        ]
        journal = [
            {"ts": 1000.0, "turn": 1, "kind": "user", "text": "legacy one", "images": 1},
            {"ts": 1001.0, "turn": 1, "kind": "assistant", "text": "legacy reply one"},
            {"ts": 1002.0, "turn": 2, "kind": "user", "text": "legacy two", "images": 1},
            {"ts": 1003.0, "turn": 2, "kind": "assistant", "text": "legacy reply two"},
        ]
        images = {"0001.png": PNG}
        legacy_users = [("legacy one", ["0001.png"]), ("legacy two", [])]
        legacy_urls = [("legacy one", [old_url]), ("legacy two", [])]
    source, _ = make_legacy(tmp_path, "20260101-000014-888888", "anthropic", items,
                            journal=journal, images=images)
    source_snapshot = content_state(source)
    configure_profiles(local_profiles(), "local")
    srv = destination_server(providers.CHAT)
    new_text = "fresh uploaded picture"
    observed: dict[str, object] = {}
    try:
        client = Client(tmp_path / "server")
        try:
            cid = add_destination(client, "Destination", providers.CHAT, srv.url)
            status, source_view = client.request(f"/api/sessions/{source.name}")
            assert status == 200 and source_view["state"]["legacy"]
            observed["source_history"] = [(entry["text"], entry["pictures"])
                                          for entry in source_view["history"] if entry["type"] == "user"]
            status, made = client.request(f"/api/sessions/{source.name}/continue", {"connection_id": cid})
            assert status == 200, made
            new_id = made["id"]
            status, view = client.request(f"/api/sessions/{new_id}")
            assert status == 200 and view["state"]["continued_from"] == source.name
            observed["continue_history"] = [(entry["text"], entry["pictures"])
                                            for entry in view["history"] if entry["type"] == "user"]
            headers, html = client.raw(f"/api/sessions/{new_id}/export")
            assert headers.get("Content-Type", "").startswith("text/html")
            observed["continue_html"] = exported_users(html)

            seen: list[dict] = []
            client.events(new_id, seen)
            status, body = client.request(f"/api/sessions/{new_id}/message", {
                "text": new_text, "images": [{"name": "fresh.png", "data": SECOND_PNG_B64}]})
            assert (status, body) == (200, {"result": "started"}), body
            wait_until(lambda: any(e.get("type") == "idle" for e in seen), what="the uploaded turn to end")
            assert len(srv.requests) == 1 and SECOND_PNG_B64 in json.dumps(srv.requests[0])
        finally:
            client.close()

        reopened = Client(tmp_path / "server-reopen")
        try:
            status, view = reopened.request(f"/api/sessions/{new_id}")
            assert status == 200
            users = [entry for entry in view["history"] if entry["type"] == "user"]
            observed["before_rewind_history"] = [(entry["text"], entry["pictures"]) for entry in users]
            headers, html = reopened.raw(f"/api/sessions/{new_id}/export")
            assert headers.get("Content-Type", "").startswith("text/html")
            observed["before_rewind_html"] = exported_users(html)
            uploaded = next(entry for entry in users if entry["text"] == new_text)
            served_new = []
            for name in uploaded["pictures"]:
                headers, data = reopened.raw(f"/api/sessions/{new_id}/images/{name}")
                served_new.append((headers.get("Content-Type"), data))
            observed["new_pictures_served"] = served_new
            observed["new_url_count"] = html.count(new_url.encode("ascii"))

            status, rewound = reopened.request(f"/api/sessions/{new_id}/rewind", {
                "n": uploaded["n"], "what": "conversation"})
            assert status == 200 and rewound.get("conversation") is True, rewound
            status, view = reopened.request(f"/api/sessions/{new_id}")
            assert status == 200
            observed["after_rewind_history"] = [(entry["text"], entry["pictures"])
                                                for entry in view["history"] if entry["type"] == "user"]
            headers, html = reopened.raw(f"/api/sessions/{new_id}/export")
            assert headers.get("Content-Type", "").startswith("text/html")
            observed["after_rewind_html"] = exported_users(html)
            observed["after_rewind_has_new_url"] = new_url.encode("ascii") in html
            observed["served_old"] = [reopened.raw(f"/api/sessions/{new_id}/images/{name}")[1]
                                      for _, names in legacy_users for name in names]
            status, source_view = reopened.request(f"/api/sessions/{source.name}")
            assert status == 200 and source_view["state"]["legacy"]
            observed["source_after"] = [(entry["text"], entry["pictures"])
                                        for entry in source_view["history"] if entry["type"] == "user"]
        finally:
            reopened.close()
    finally:
        srv.close()

    assert observed["source_history"] == legacy_users
    assert observed["continue_history"] == legacy_users
    assert observed["continue_html"] == legacy_urls

    before = observed["before_rewind_history"]
    assert before[:len(legacy_users)] == legacy_users
    assert [text for text, _ in before] == [text for text, _ in legacy_users] + [new_text]
    assert observed["new_pictures_served"] == [("image/png", SECOND_PNG)]
    new_name = before[-1][1][0]
    assert new_name not in {name for _, names in legacy_users for name in names}
    assert observed["before_rewind_html"] == legacy_urls + [(new_text, [new_url])]
    assert observed["new_url_count"] == 1

    assert observed["after_rewind_history"] == legacy_users
    assert observed["after_rewind_html"] == legacy_urls
    assert observed["after_rewind_has_new_url"] is False
    assert observed["served_old"] == [PNG for _, names in legacy_users for _ in names]
    assert observed["source_after"] == legacy_users
    assert content_state(source) == source_snapshot


@pytest.mark.parametrize("destination", [providers.RESPONSES, providers.CHAT])
def test_anthropic_legacy_continuation_materializes_images_offline(tmp_path, monkeypatch, destination):
    work = tmp_path / "saved-work"
    work.mkdir()
    (work / "rel.png").write_bytes(PNG)
    (work / "abs.png").write_bytes(PNG)
    home_image = Path.home() / "home-image.png"
    home_image.write_bytes(PNG)
    (work / "note.txt").write_text("plain text, not an image", encoding="utf-8")
    decoy_root = tmp_path / "process-cwd"
    decoy_root.mkdir()
    (decoy_root / "rel.png").write_bytes(DECOY)
    monkeypatch.chdir(decoy_root)
    source, _ = make_legacy(tmp_path, "20260101-000008-222222", "anthropic",
                             anthropic_image_items(str(work / "abs.png")), work=work)
    source_snapshot = content_state(source)
    srv = destination_server(destination)
    try:
        configure_profiles(local_profiles(), "local")
        client = Client(tmp_path / "server")
        try:
            cid = add_destination(client, "Destination", destination, srv.url)
            before_settings = session.settings_path().read_bytes()
            status, made = client.request(f"/api/sessions/{source.name}/continue", {"connection_id": cid})
            assert status == 200, made
            new_dir = session.sessions_dir() / made["id"]
            new_cfg = json.loads((new_dir / "config.json").read_text(encoding="utf-8"))
            assert new_cfg["provider"] == destination and new_cfg["api_base"] == srv.url
            assert new_cfg["model"] == "target-model" and "gateway" not in new_cfg
            assert session.settings_path().read_bytes() == before_settings
            assert content_state(source) == source_snapshot

            complete_turn(client, made["id"], "follow up")
            assert len(srv.requests) == 1
            body = srv.requests[0]
            wire = json.dumps(body)
            transcript = (new_dir / "transcript.json").read_text(encoding="utf-8")
            for blob in (wire, transcript):
                assert blob.count(PNG_B64) == 7
                assert base64.b64encode(DECOY).decode("ascii") not in blob
                assert "https://example.invalid/image.png" in blob
                assert "https://example.invalid/tool.png" in blob
                assert "Look at these" in blob and "after images" in blob
                assert "kept tool result" in blob and "Anthropic done" in blob
                assert blob.count(IMAGE_MARKER) == 5
                assert "anthropic-secret-reasoning" not in blob
                assert "follow up" in blob
            arguments, call_id = wire_tool_call(body, destination)
            assert arguments == {"command": "true", "nested": {"type": "image", "path": "rel.png"}}
            assert call_id == "toolu_1"
            if destination == providers.RESPONSES:
                output = next(item for item in body["input"] if item.get("type") == "function_call_output")
                assert output["call_id"] == "toolu_1" and "kept tool result" in output["output"]
            else:
                tool = next(msg for msg in body["messages"] if msg.get("role") == "tool")
                assert tool["tool_call_id"] == "toolu_1" and "kept tool result" in tool["content"]
            status, source_view = client.request(f"/api/sessions/{source.name}")
            assert status == 200 and source_view["state"]["legacy"]
        finally:
            client.close()
    finally:
        srv.close()


@pytest.mark.parametrize("destination", [providers.RESPONSES, providers.CHAT])
def test_copilot_legacy_continuation_normalizes_chat_parts_and_drops_vendor_reasoning(
        tmp_path, destination):
    image_one = "data:image/png;base64," + PNG_B64
    image_two = "data:image/png;base64," + base64.b64encode(DECOY).decode("ascii")
    items = [
        {"role": "user", "content": [
            {"type": "input_text", "text": "prefix"},
            {"type": "image_url", "image_url": {"image_url": {"url": image_one}}},
            {"type": "text", "text": "suffix"},
        ]},
        {"role": "assistant", "content": "did it", "reasoning_content": "vendor-secret-reasoning",
         "reasoning": "vendor-secret-reasoning-2", "reasoning_details": [{"text": "vendor-secret-details"}],
         "tool_calls": [{"id": "call_cp", "type": "function",
                         "function": {"name": "bash", "arguments": json.dumps({"command": "true"})}}]},
        {"role": "tool", "tool_call_id": "call_cp", "content": [
            {"type": "input_text", "text": "tool-result-text"},
            {"type": "image_url", "image_url": {"image_url": {"url": image_two}}},
        ]},
        {"role": "user", "content": "final text"},
    ]
    source, _ = make_legacy(tmp_path, "20260101-000009-333333", "copilot", items, plain=True)
    srv = destination_server(destination)
    try:
        configure_profiles(local_profiles(), "local")
        client = Client(tmp_path / "server")
        try:
            cid = add_destination(client, "Destination", destination, srv.url)
            status, made = client.request(f"/api/sessions/{source.name}/continue", {"connection_id": cid})
            assert status == 200, made
            complete_turn(client, made["id"], "follow up")
            assert len(srv.requests) == 1
            body = srv.requests[0]
            wire = json.dumps(body)
            transcript = (session.sessions_dir() / made["id"] / "transcript.json").read_text(encoding="utf-8")
            for blob in (wire, transcript):
                assert image_one in blob and image_two in blob
                for text in ("prefix", "suffix", "tool-result-text", "final text", "did it"):
                    assert text in blob
                for secret in ("vendor-secret-reasoning", "vendor-secret-details"):
                    assert secret not in blob
            arguments, call_id = wire_tool_call(body, destination)
            assert arguments == {"command": "true"} and call_id == "call_cp"
            if destination == providers.CHAT:
                user = next(msg for msg in body["messages"] if msg.get("role") == "user"
                            and isinstance(msg["content"], list) and "prefix" in json.dumps(msg["content"]))
                assert [part["type"] for part in user["content"]] == ["text", "image_url", "text"]
            else:
                user = next(item for item in body["input"] if item.get("role") == "user"
                            and "prefix" in json.dumps(item["content"]))
                assert [part["type"] for part in user["content"]] == [
                    "input_text", "input_image", "input_text"]
        finally:
            client.close()
    finally:
        srv.close()


@pytest.mark.parametrize("destination", [providers.RESPONSES, providers.CHAT])
def test_gateway_legacy_continuation_uses_selected_endpoint_without_reasoning(tmp_path, destination):
    items = [
        {"type": "reasoning", "id": "rs1", "summary": [], "encrypted_content": "old-gateway-secret-reasoning"},
        {"type": "message", "role": "user", "content": [
            {"type": "input_text", "text": "Gateway question"},
            {"type": "input_image", "image_url": "data:image/png;base64," + PNG_B64},
        ]},
        {"type": "message", "role": "assistant",
         "content": [{"type": "output_text", "text": "Gateway answer"}]},
        {"type": "function_call", "call_id": "call_g", "name": "bash", "arguments": json.dumps({"command": "true"})},
        {"type": "function_call_output", "call_id": "call_g", "output": "gw tool output"},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Gateway final"}]},
    ]
    source, _ = make_legacy(
        tmp_path, "20260101-000010-444444", providers.RESPONSES, items, source_name=providers.RESPONSES,
        config_extra={"gateway": {"api_base": "https://old-gateway.example/v1", "api_key_env": "OLD_GW_KEY"}})
    srv = destination_server(destination)
    try:
        configure_profiles(local_profiles(), "local")
        client = Client(tmp_path / "server")
        try:
            cid = add_destination(client, "Destination", destination, srv.url)
            status, made = client.request(f"/api/sessions/{source.name}/continue", {"connection_id": cid})
            assert status == 200, made
            new_dir = session.sessions_dir() / made["id"]
            new_cfg = json.loads((new_dir / "config.json").read_text(encoding="utf-8"))
            assert "gateway" not in new_cfg and new_cfg["api_base"] == srv.url
            complete_turn(client, made["id"], "follow up")
            assert len(srv.requests) == 1 and srv.paths[0].endswith("/chat/completions" if destination == "openai-chat"
                                                                  else "/responses")
            wire = json.dumps(srv.requests[0])
            transcript = (new_dir / "transcript.json").read_text(encoding="utf-8")
            for blob in (wire, transcript):
                assert "Gateway question" in blob and "Gateway answer" in blob and "Gateway final" in blob
                assert PNG_B64 in blob and "gw tool output" in blob
                assert "old-gateway-secret-reasoning" not in blob
                assert "old-gateway.example" not in blob
            arguments, call_id = wire_tool_call(srv.requests[0], destination)
            assert arguments == {"command": "true"} and call_id == "call_g"
        finally:
            client.close()
    finally:
        srv.close()


def test_continuation_survives_restart_and_interactive_cli_selects_a_connection(
        tmp_path, isolated_home):
    items = [{"role": "user", "content": [{"type": "text", "text": "restart question"}]},
             {"role": "assistant", "content": [{"type": "text", "text": "restart answer"}]}]
    source, _ = make_legacy(tmp_path, "20260101-000011-555555", "anthropic", items)
    meta_path = source / ".state" / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    origins = {"version": 1, "complete": False, "digests": ["a" * 64]}
    meta["user_origins"] = origins
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    source_snapshot = content_state(source)
    profiles = {
        "local": {"name": "Local Chat", "config": dict(LOCAL_CONFIG), "models": ["local"]},
        "old": {"name": "Old Claude", "config": {"provider": "anthropic", "model": "claude-opus-5-5"}},
    }
    configure_profiles(profiles, "old")
    before_settings = session.settings_path().read_bytes()
    client = Client(tmp_path / "server")
    try:
        status, made = client.request(f"/api/sessions/{source.name}/continue", {"connection_id": "local"})
        assert status == 200, made
        continued_id = made["id"]
        new_meta = json.loads((session.sessions_dir() / continued_id / ".state" / "meta.json")
                              .read_text(encoding="utf-8"))
        assert new_meta["user_origins"] == origins
    finally:
        client.close()
    assert session.settings_path().read_bytes() == before_settings
    restarted = Client(tmp_path / "server2")
    try:
        status, view = restarted.request(f"/api/sessions/{continued_id}")
        assert status == 200 and view["state"]["continued_from"] == source.name
        assert [e["text"] for e in view["history"] if e["type"] == "user"] == ["restart question"]
    finally:
        restarted.close()
    before_interactive = session_dirs()
    work = Path(json.loads((source / "session.json").read_text(encoding="utf-8"))["cwd"])
    if sys.platform == "win32":
        # * Native Windows has no chooser without a console: the public CLI refuses instead of copying.
        env = {key: value for key, value in os.environ.items() if not key.endswith("_API_KEY")}
        env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), FREEHAND_HOME=str(isolated_home),
                   PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
        result = subprocess.run([sys.executable, "-m", "freehand", "--resume", source.name], cwd=work,
                                env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
        assert result.returncode == 2, result.stderr
        assert session_dirs() == before_interactive
    else:
        from pty_driver import Pty, environment
        term = Pty(["--resume", source.name], work, environment(tmp_path, isolated_home))
        try:
            term.wait_for("Local Chat")
            term.send("1\n")
            wait_until(lambda: len(session_dirs()) == len(before_interactive) + 1,
                       what="the interactive choice to create a session")
            created = next(name for name in session_dirs() if name not in before_interactive)
            header = json.loads((session.sessions_dir() / created / "session.json")
                                .read_text(encoding="utf-8"))
            assert header["continued_from"] == source.name
            cfg = json.loads((session.sessions_dir() / created / "config.json").read_text(encoding="utf-8"))
            assert cfg["provider"] == "openai-chat" and cfg["model"] == "local"
            assert cfg["api_base"] == LOCAL_CONFIG["api_base"]
            wait_until(lambda: term.mode(1049) is True and term.mode(2004) is True,
                       what="the interactive prompt to accept input")
            term.send("\x04")
            assert term.wait_exit() == 0
        finally:
            term.close()
    assert session.settings_path().read_bytes() == before_settings
    assert content_state(source) == source_snapshot


def test_kimi_cli_route_wire_key_model_and_mandatory_thinking(tmp_path, monkeypatch, capsys):
    srv = FakeChat([{"content": "kimi low"}, {"content": "kimi forced"}])
    route_https_to_loopback(srv, monkeypatch, host="api.kimi.ai")
    monkeypatch.setenv("KIMI_CODE_API_KEY", "sk-kimi-code-fixture")
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-moonshot-never-sent")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    session.write_settings({
        "provider": "openai-chat", "api_base": "https://api.kimi.ai/coding/v1", "model": "k3.1-pro",
        "auth": "api_key", "api_key_env": "KIMI_CODE_API_KEY", "reasoning_effort": "low",
    })
    assert cli.main(["-p", "hello kimi", "--no-tools"]) == 0
    assert srv.paths == ["/coding/v1/chat/completions"]
    assert srv.headers[0]["authorization"] == "Bearer sk-kimi-code-fixture"
    assert "sk-moonshot-never-sent" not in json.dumps(srv.headers[0])
    first = srv.requests[0]
    assert first["model"] == "k3.1-pro" and first["thinking"] == {"type": "enabled"}
    assert first["reasoning_effort"] == "low"

    session.write_settings({
        "provider": "openai-chat", "api_base": "https://api.kimi.ai/coding/v1", "model": "k3.1-pro",
        "auth": "api_key", "api_key_env": "KIMI_CODE_API_KEY", "reasoning_effort": "low",
        "request_extra": {"enable_thinking": False, "thinking": {"type": "disabled"}, "reasoning_effort": "none"},
    })
    assert cli.main(["-p", "hello again", "--no-tools"]) == 0
    second = srv.requests[1]
    assert second["model"] == "k3.1-pro" and second["thinking"] == {"type": "enabled"}
    assert second["reasoning_effort"] in ("low", "high", "max")
    assert "enable_thinking" not in second
    assert srv.paths == ["/coding/v1/chat/completions"] * 2
    assert srv.headers[1]["authorization"] == "Bearer sk-kimi-code-fixture"
    srv.close()


def test_kimi_missing_or_mixed_key_and_wrong_model_id_refuse_before_request(tmp_path, monkeypatch, capsys):
    srv = FakeChat([{"content": "must not be called"}])
    route_https_to_loopback(srv, monkeypatch, host="api.kimi.ai")
    monkeypatch.delenv("KIMI_CODE_API_KEY", raising=False)
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-moonshot-never-sent")
    monkeypatch.chdir(tmp_path)
    try:
        session.write_settings({
            "provider": "openai-chat", "api_base": "https://api.kimi.ai/coding/v1", "model": "k3.1-pro",
            "auth": "api_key", "api_key_env": "KIMI_CODE_API_KEY",
        })
        assert cli.main(["-p", "missing key", "--no-tools"]) == 2
        missing = capsys.readouterr().err
        assert "kimi-coding" in missing or "KIMI_CODE_API_KEY" in missing
        assert srv.requests == []

        session.write_settings({
            "provider": "openai-chat", "api_base": "https://api.kimi.ai/coding/v1", "model": "k3.1-pro",
            "auth": "api_key", "api_key_env": "MOONSHOT_API_KEY",
        })
        monkeypatch.setenv("KIMI_CODE_API_KEY", "sk-kimi-code-fixture")
        assert cli.main(["-p", "mixed key", "--no-tools"]) == 2
        assert srv.requests == []

        session.write_settings({
            "provider": "openai-chat", "api_base": "https://api.kimi.ai/coding/v1", "model": "kimi-k3.1-pro",
            "auth": "api_key", "api_key_env": "KIMI_CODE_API_KEY",
        })
        assert cli.main(["-p", "wrong model", "--no-tools"]) == 2
        assert "k3.1-pro" in capsys.readouterr().err
        assert srv.requests == []
        assert not (session.sessions_dir().exists() and list(session.sessions_dir().iterdir()))
    finally:
        srv.close()


def test_web_kimi_session_hits_coding_endpoint_and_public_service_catalog(tmp_path, monkeypatch):
    srv = FakeChat([{"content": "web kimi"}])
    route_https_to_loopback(srv, monkeypatch, host="api.kimi.ai")
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-moonshot-never-sent")
    monkeypatch.delenv("KIMI_CODE_API_KEY", raising=False)
    auth.Store().set_api_key("KIMI_CODE_API_KEY", "sk-kimi-web-fixture")
    session.write_settings({
        "provider": "openai-chat", "api_base": "https://api.kimi.ai/coding/v1", "model": "k3.1-pro",
        "auth": "api_key", "api_key_env": "KIMI_CODE_API_KEY", "reasoning_effort": "max",
    })
    process = tmp_path / "process"
    client = Client(process)
    session.set_trust(client.hub.cwd, True)
    try:
        overview = client.request("/api/workbench/connections")[1]
        presets = {preset["id"]: preset for preset in overview["presets"]}
        assert {"openai", "openrouter", "kimi-coding"} <= presets.keys()
        assert not ({"anthropic", "copilot", "bedrock", "vertex", "azure"} & presets.keys())
        assert presets["openai"]["config"]["provider"] == providers.RESPONSES
        assert presets["openrouter"]["config"]["provider"] == providers.CHAT
        assert presets["kimi-coding"]["config"] == {
            "provider": "openai-chat", "api_base": "https://api.kimi.ai/coding/v1", "model": "k3.1-pro",
            "api_key_env": "KIMI_CODE_API_KEY", "auth": "api_key"}

        status, made = client.request("/api/sessions", {})
        assert status == 200, made
        complete_turn(client, made["id"], "hello web")
        assert srv.paths == ["/coding/v1/chat/completions"]
        assert srv.headers[0]["authorization"] == "Bearer sk-kimi-web-fixture"
        assert "sk-moonshot-never-sent" not in json.dumps(srv.headers[0])
        body = srv.requests[0]
        assert body["model"] == "k3.1-pro" and body["thinking"] == {"type": "enabled"}
        assert body["reasoning_effort"] == "max"
    finally:
        client.close()
        srv.close()


GOLDEN_ROUTES = [
    pytest.param(
        {
            "provider": "openai-chat", "api_base": "https://openrouter.ai/api/v1", "auth": "api_key",
            "api_key_env": "OPENROUTER_API_KEY", "model": "anthropic/claude-opus-5.5",
            "request_extra": {"service_tier": "flex"},
        },
        "anthropic/claude-opus-5.5", "858b8d03b1baaa38e8ee96d54b9f8775f6bc52c3a94a789702728fa2b9c56990",
        "OPENROUTER_API_KEY", id="openrouter-flex",
    ),
    pytest.param(
        {
            "provider": "openai-chat", "api_base": "https://openrouter.ai/api/v1", "auth": "api_key",
            "api_key_env": "OPENROUTER_API_KEY", "model": "anthropic/claude-opus-5.5",
            "request_extra": {"service_tier": "fast"},
        },
        "anthropic/claude-opus-5.5", "f03a759c6cc671ace43dee99ce38a1b391a9ea7b162066261f8569a870deae34",
        "OPENROUTER_API_KEY", id="openrouter-fast-priority",
    ),
    pytest.param(
        {
            "provider": "openai-responses", "api_base": "https://api.openai.com/v1", "auth": "api_key",
            "api_key_env": "OPENAI_API_KEY", "model": "gpt-6.1-sol", "service_tier": "flex",
        },
        "gpt-6.1-sol", "6522fd34bdf31af92326bd2ee843c6ae2b20c06402c4fcd3af8240ed0bb92435",
        "OPENAI_API_KEY", id="responses-flex",
    ),
    pytest.param(
        {
            "provider": "openai-chat", "api_base": "http://localhost:9000/v1", "auth": "none",
            "api_key_env": "OPENAI_API_KEY", "model": "local",
        },
        "local", "c9e829599f721fe1e6aa9e0b87bb100d1ed9ef1b524ef47f89d680fd87f8bf11",
        None, id="local-chat",
    ),
]


@pytest.mark.parametrize(("config", "model", "digest", "api_env"), GOLDEN_ROUTES)
def test_saved_route_profile_uses_golden_key_and_ttl_before_and_after_activation(
        tmp_path, monkeypatch, config, model, digest, api_env):
    if api_env:
        monkeypatch.setenv(api_env, "fixture-key")
    golden_key = f"route:{digest}:{model}"
    base = {"provider": "openai-chat", "api_base": "http://localhost:9000/v1", "auth": "none",
            "api_key_env": "OPENAI_API_KEY", "model": "local"}
    session.write_settings({
        **base, "active_connection": "current",
        "connections": {"current": {"name": "Local", "config": dict(base)}},
        "prompt_cache": {"profiles": {golden_key: {"manual_ttl_s": 900}}},
    })
    client = Client(tmp_path / "server")
    try:
        status, made = wb.post(client, "connection", name="Target", config=config)
        assert status == 200, made
        cid = made["id"]

        status, before = client.request("/api/prompt-cache/routes")
        assert status == 200, before
        group = next(group for group in before["connections"] if group["id"] == cid)
        route = next(route for route in group["models"] if route["model"] == model)
        assert route["profile_key"] == golden_key
        assert before["profiles"][golden_key]["manual_ttl_s"] == 900

        status, activated = wb.post(client, "connection", id=cid, operation="activate")
        assert status == 200, activated
        status, after = client.request("/api/prompt-cache/routes")
        assert status == 200, after
        group = next(group for group in after["connections"] if group["id"] == cid)
        route = next(route for route in group["models"] if route["model"] == model)
        assert route["profile_key"] == golden_key
        assert after["profiles"][golden_key]["manual_ttl_s"] == 900
        cfg = session.new_config(client.hub.cwd, interactive=True)
        assert prompt_cache.route_key(cfg) == golden_key
        stored = session.read_settings()["prompt_cache"]
        assert prompt_cache.resolve_profile(stored, cfg)["manual_ttl_s"] == 900
    finally:
        client.close()


def test_browser_continues_legacy_session_by_choosing_connection_and_returns_to_source(
        tmp_path, chrome_page, isolated_home):
    srv = FakeChat([{"content": "Browser reply"}])
    items = [{"role": "user", "content": [{"type": "text", "text": "Old browser question"}]},
             {"role": "assistant", "content": [{"type": "text", "text": "Old browser answer"}]}]
    source, _ = make_legacy(tmp_path, "20260101-000012-666666", "anthropic", items)
    source_snapshot = content_state(source)
    old_config = {"provider": "anthropic", "model": "claude-opus-5-5", "api_base": "https://api.anthropic.com"}
    local_config = {**LOCAL_CONFIG, "api_base": srv.url}
    session.write_settings({
        **old_config, "active_connection": "old",
        "connections": {
            "old": {"name": "Old Claude", "config": old_config},
            "local": {"name": "Local Chat", "config": local_config, "models": ["local"]},
        },
    })
    before_settings = session.settings_path().read_bytes()
    server = Client(tmp_path / "server")
    try:
        chrome_page.navigate(f"http://127.0.0.1:{server.httpd.server_address[1]}/?token={server.hub.token}")
        chrome_page.wait_for("Boolean(view.overview && view.overview.version)")
        chrome_page.eval(f"void openSession({source.name!r})")
        chrome_page.wait_for(f"view.session === {source.name!r} && view.state?.legacy")
        assert chrome_page.eval("$('composer').hidden && !$('legacy-session').hidden")
        assert chrome_page.eval("typeof view.state.legacy === 'string' && view.state.legacy.length > 0")
        assert "Old browser question" in chrome_page.eval("$('log').innerText")
        browser.click(chrome_page, "#continue-session")
        chrome_page.wait_for("Boolean(document.querySelector('#dialog .choices button'))")
        choices = chrome_page.eval("[...document.querySelectorAll('#dialog .choices button')]"
                                    ".map(b => b.textContent)")
        assert any("Local Chat" in choice for choice in choices)
        assert all("Old Claude" not in choice for choice in choices)
        chrome_page.eval("[...document.querySelectorAll('#dialog .choices button')]"
                         ".find(b => b.textContent.includes('Local Chat')).click()")
        chrome_page.wait_for(f"view.session !== {source.name!r} && view.state?.continued_from === "
                             f"{source.name!r} && !view.state.busy")
        assert not chrome_page.eval("$('composer').hidden") and chrome_page.eval("$('legacy-session').hidden")
        chrome_page.wait_for("$('log').innerText.includes('Old browser question')")
        e2e._type(chrome_page, "Browser follow up")
        browser.key(chrome_page, "Enter")
        wait_until(lambda: len(srv.requests) == 1, what="the browser request to the chosen connection")
        chrome_page.wait_for("view.state && !view.state.busy && $('log').innerText.includes('Browser reply')")
        assert "Old browser question" in json.dumps(srv.requests[0])
        assert "Browser follow up" in json.dumps(srv.requests[0])
        chrome_page.eval(f"void openSession({source.name!r})")
        chrome_page.wait_for(f"view.session === {source.name!r} && view.state?.legacy")
        assert chrome_page.eval("$('composer').hidden && !$('legacy-session').hidden")
        assert len(srv.requests) == 1
        assert session.settings_path().read_bytes() == before_settings
        assert content_state(source) == source_snapshot
        assert not chrome_page.exceptions
    finally:
        server.close()
        srv.close()


def test_browser_saves_valid_kimi_profile_and_refuses_wrong_model_id(tmp_path, chrome_page, monkeypatch):
    monkeypatch.delenv("KIMI_CODE_API_KEY", raising=False)
    monkeypatch.delenv("MOONSHOT_API_KEY", raising=False)
    models = FakeModels("local-model", "k3.1-pro")
    route_https_to_loopback(models, monkeypatch, host="api.kimi.ai")
    local_config = {**LOCAL_CONFIG, "api_base": models.url, "model": "local-model"}
    client = Client(tmp_path / "ui-project")
    session.write_settings({
        **local_config, "active_connection": "current",
        "connections": {"current": {"name": "Local", "config": local_config}},
    })
    session.set_trust(client.hub.cwd, True)
    try:
        sid = wb.create(client)
        start(chrome_page, client, sid)
        chrome_page.wait_for("!view.modelsLoading")
        assert models.paths == ["/models"]
        model_settings.open_models(chrome_page)
        model_settings.click(chrome_page, "Add connection")
        chrome_page.wait_for("Boolean(document.querySelector('[aria-label=\"Service preset\"]'))")
        model_settings.choose(chrome_page, "Service preset", "kimi-coding")
        model_settings.wait_editor(chrome_page, "Kimi Coding")
        assert chrome_page.eval("document.querySelector('[aria-label=Endpoint]').value") == (
            "https://api.kimi.ai/coding/v1")
        assert chrome_page.eval("document.querySelector('[aria-label=\"Default model\"]').value") == "k3.1-pro"
        model_settings.edit(chrome_page, "Default model", "kimi-k3.1-pro")
        model_settings.edit(chrome_page, "API key", "sk-kimi-ui-fixture")
        before_refusal = session.settings_path().read_bytes()
        model_settings.click(chrome_page, "Save")
        chrome_page.wait_for("!$('notice').hidden && $('notice').textContent.trim().length > 0")
        assert session.settings_path().read_bytes() == before_refusal
        assert all(p["name"] != "Kimi Coding" for p in session.read_settings().get("connections", {}).values())
        assert "KIMI_CODE_API_KEY" not in auth.Store().api_keys()
        model_settings.edit(chrome_page, "Default model", "k3.1-pro")
        model_settings.click(chrome_page, "Save")
        wait_until(lambda: any(p["name"] == "Kimi Coding"
                               for p in session.read_settings().get("connections", {}).values()),
                   what="the Kimi Coding connection to be saved")
        wait_until(lambda: "/coding/v1/models" in models.paths, what="Kimi model discovery over HTTP")
        settings = session.read_settings()
        kimi = next(profile for profile in settings["connections"].values() if profile["name"] == "Kimi Coding")
        assert kimi["config"]["provider"] == "openai-chat"
        assert kimi["config"]["api_base"] == "https://api.kimi.ai/coding/v1"
        assert kimi["config"]["model"] == "k3.1-pro"
        assert kimi["config"]["api_key_env"] == "KIMI_CODE_API_KEY"
        assert auth.Store().api_keys()["KIMI_CODE_API_KEY"] == "sk-kimi-ui-fixture"
        assert "sk-kimi-ui-fixture" not in json.dumps(settings)
        kimi_request = models.paths.index("/coding/v1/models")
        assert models.headers[kimi_request]["authorization"] == "Bearer sk-kimi-ui-fixture"
        assert "sk-moonshot" not in json.dumps(models.headers)
        row = next(item for item in connections.overview()["items"] if item["name"] == "Kimi Coding")
        assert row["warning"] is None and row["credential"]["ready"] is True
        assert not chrome_page.exceptions
    finally:
        client.close()
        models.close()
