"""R.4 Reborn real-browser contracts: open-chat connection picker, dialect conversion and Settings wizard safety."""
from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import ssl
import threading

from edit_helpers import expected_webp
from fakes import FakeResponses, call, say, send_json, signed_in_store
from freehand import session
from freehand.runtime import auth, providers
import test_reborn_r4_core as r4
import test_web_e2e as e2e
import test_web_model_picker as mp
import test_web_model_settings as ms
import test_web_subagents as ws
import test_workbench as wb
from test_web_workbench import start
from waiting import wait_until

client = wb.client
chrome_page = e2e.chrome_page

PNG_B64 = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwM"
           "CAO+a0u0AAAAASUVORK5CYII=")
CHAT = providers.CHAT
RESPONSES = providers.RESPONSES
OPENAI_BASE = "https://api.openai.com/v1"
OR_BASE = "https://openrouter.ai/api/v1"
KIMI_BASE = "https://api.kimi.ai/coding/v1"


def _wait_idle(client, sid, seen, offset):
    wait_until(lambda: any(e["type"] == "idle" for e in seen[offset:]), what="the session to become idle")


def _route_network(monkeypatch, routes: dict[str, object]):
    """Route named public HTTPS hosts to loopback fixtures; record and refuse every other destination."""
    connect = socket.create_connection
    routed: list[str] = []
    external: list[tuple[object, object]] = []

    def loopback(address, *args, **kwargs):
        host = str(address[0])
        port = address[1] if isinstance(address, tuple) and len(address) > 1 else None
        if host in routes and port == 443:
            routed.append(host)
            server = getattr(routes[host], "httpd", routes[host])
            return connect(tuple(server.server_address), *args, **kwargs)
        if host not in ("127.0.0.1", "localhost"):
            external.append((host, port))
            raise AssertionError(f"unexpected external destination {host}")
        return connect(address, *args, **kwargs)

    def unwrap(_context, sock, *, server_hostname, **_kwargs):
        if server_hostname not in routes:
            external.append((server_hostname, 443))
            raise AssertionError(f"unexpected external TLS host {server_hostname}")
        return sock

    monkeypatch.setattr(socket, "create_connection", loopback)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", unwrap)
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost," + ",".join(routes))
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    return routed, external


def _model_list_server(seen: list[tuple[str, dict[str, str]]]) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            seen.append((self.path, {key.lower(): value for key, value in self.headers.items()}))
            send_json(self, 200, {"data": [{"id": "or-model"}]})

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    return httpd


def test_browser_open_picker_switches_responses_openrouter_kimi_preserving_history(
        client, chrome_page, monkeypatch):
    """The real picker switches dialects while keeping ordered content and dropping reasoning."""
    srv = FakeResponses([
        [{"type": "reasoning", "id": "rs_scripted",
          "summary": [{"type": "summary_text", "text": "checked the note"}],
          "encrypted_content": "enc-scripted"},
         call("write_file", 1, description="write note", path="note.txt", content="tool-data")],
        [say("final answer")],
    ])
    signed_in_store(r4.home())
    auth.Store().set_api_key("OPENROUTER_API_KEY", "fixture-openrouter")
    auth.Store().set_api_key("KIMI_CODE_API_KEY", "fixture-kimi")
    routed, external = _route_network(monkeypatch, {"api.openai.com": srv})
    try:
        profiles = {
            "gpt": {"name": "ChatGPT", "models": ["shared-model"],
                    "config": {"provider": RESPONSES, "api_base": OPENAI_BASE, "model": "shared-model",
                               "auth": "auto"}},
            "or": {"name": "OpenRouter", "models": ["shared-model", "or-extra"],
                   "config": {"provider": CHAT, "api_base": OR_BASE, "model": "shared-model",
                              "auth": "api_key", "api_key_env": "OPENROUTER_API_KEY"}},
            "kimi": {"name": "Kimi Coding", "models": ["k3.1-pro", "k3.1-alt"],
                     "config": {"provider": CHAT, "api_base": KIMI_BASE, "model": "k3.1-pro",
                                "auth": "api_key", "api_key_env": "KIMI_CODE_API_KEY"}},
        }
        path = r4.write_doc(r4.home(), r4.config_doc(profiles, "gpt"))
        session.set_trust(client.hub.cwd, True)
        global_before = path.read_bytes()
        sid = client.request("/api/sessions", {})[1]["id"]
        seen: list[dict] = []
        client.events(sid, seen)
        image = [{"name": "pic.png", "data": PNG_B64}]
        assert client.request(f"/api/sessions/{sid}/message",
                              {"text": "hello with image", "images": image}) == (200, {"result": "started"})
        _wait_idle(client, sid, seen, 0)
        session_dir = session.sessions_dir() / sid
        assert len(srv.requests) == 2
        assert srv.paths == ["/v1/responses", "/v1/responses"]
        assert srv.headers[0]["Authorization"] == "Bearer access-0"

        def transcript_items():
            return json.loads((session_dir / "transcript.json").read_text(encoding="utf-8"))["items"]

        def last_good_items():
            data = json.loads((session_dir / ".state" / "transcript.last_good.json").read_text(encoding="utf-8"))
            return data["items"]

        before = transcript_items()
        reasoning = [item for item in before if item.get("type") == "reasoning"]
        assert any(item.get("id") == "rs_scripted" and item.get("encrypted_content") == "enc-scripted"
                   for item in reasoning)
        assert all(item.get("encrypted_content") for item in reasoning)
        assert last_good_items() == before
        user_parts = next(item for item in before if item.get("role") == "user")["content"]
        user_text = user_parts[0]["text"]
        assert user_text.endswith("hello with image")
        image_url = user_parts[1]["image_url"]
        encoded = base64.b64encode(expected_webp(base64.b64decode(PNG_B64))).decode()
        assert image_url == "data:image/webp;base64," + encoded
        tool_call = next(item for item in before if item.get("type") == "function_call")
        tool_output = next(item for item in before if item.get("type") == "function_call_output")
        final_item = next(item for item in before if item.get("type") == "message"
                          and item.get("role") == "assistant")
        final_text = final_item["content"][0]["text"]
        assert final_text == "final answer" and isinstance(tool_output["output"], str)
        note_texts = ["".join(part.get("text", "") for part in item["content"])
                      for item in before if item.get("role") == "developer"]
        assert len(note_texts) == 2 and all(note_texts)

        start(chrome_page, client, sid)
        chrome_page.wait_for("!view.modelsLoading")
        assert mp.picker(chrome_page) == ["shared-model"]
        chrome_page.wait_for("document.querySelectorAll('.pop.models .model-groups button').length === 4")

        def choose_group(connection: str, model: str) -> None:
            chrome_page.eval(
                f"[...document.querySelectorAll('.model-groups button')]"
                f".find((b) => b.dataset.connection === {json.dumps(connection)}"
                f" && b.title === {json.dumps(model)}).click()")
            chrome_page.wait_for(f"view.state.connection === {json.dumps(connection)}"
                                 f" && view.state.model === {json.dumps(model)}")

        choose_group("or", "shared-model")
        chrome_page.wait_for("document.getElementById('notice') && !document.getElementById('notice').hidden")
        session_cfg = json.loads((session_dir / "config.json").read_text(encoding="utf-8"))
        assert session_cfg["provider"] == CHAT and session_cfg["api_base"] == OR_BASE
        assert session_cfg["connection_id"] == "or" and session_cfg["model"] == "shared-model"
        assert path.read_bytes() == global_before
        assert session.active_profile()["api_base"] == OPENAI_BASE
        expected_chat = [
            {"role": "user", "content": [{"type": "text", "text": user_text},
                                         {"type": "image_url", "image_url": {"url": image_url}}]},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": tool_call["call_id"], "type": "function",
                 "function": {"name": tool_call["name"], "arguments": tool_call["arguments"]}}]},
            {"role": "tool", "tool_call_id": tool_call["call_id"], "content": tool_output["output"]},
            {"role": "user", "content": note_texts[0]},
            {"role": "assistant", "content": final_text},
            {"role": "user", "content": note_texts[1]},
        ]
        chat_items = transcript_items()
        assert chat_items == expected_chat
        assert last_good_items() == expected_chat
        serialized = json.dumps(chat_items)
        assert "encrypted_content" not in serialized and "enc-scripted" not in serialized
        assert [e for e in seen if e.get("type") == "configured" and e.get("converted") is True]
        assert chrome_page.eval("document.getElementById('notice').textContent.trim().length > 0")

        chrome_page.eval("closeMenus(); pickModelAndEffort()")
        chrome_page.wait_for("document.querySelectorAll('.pop.models .model-groups button').length === 3")
        choose_group("kimi", "k3.1-pro")
        session_cfg = json.loads((session_dir / "config.json").read_text(encoding="utf-8"))
        assert session_cfg["provider"] == CHAT and session_cfg["api_base"] == KIMI_BASE
        assert session_cfg["connection_id"] == "kimi" and session_cfg["model"] == "k3.1-pro"
        assert path.read_bytes() == global_before
        assert transcript_items() == expected_chat
        assert last_good_items() == expected_chat

        chrome_page.eval("closeMenus(); pickModelAndEffort()")
        chrome_page.wait_for("document.querySelectorAll('.pop.models .model-groups button').length === 3")
        choose_group("gpt", "shared-model")
        chrome_page.wait_for("document.getElementById('notice') && !document.getElementById('notice').hidden")
        session_cfg = json.loads((session_dir / "config.json").read_text(encoding="utf-8"))
        assert session_cfg["provider"] == RESPONSES and session_cfg["api_base"] == OPENAI_BASE
        assert session_cfg["connection_id"] == "gpt" and session_cfg["model"] == "shared-model"
        assert path.read_bytes() == global_before
        assert session.active_profile()["api_base"] == OPENAI_BASE
        expected_responses = [
            {"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": user_text},
                         {"type": "input_image", "image_url": image_url}]},
            {"type": "function_call", "call_id": tool_call["call_id"], "name": tool_call["name"],
             "arguments": tool_call["arguments"]},
            {"type": "function_call_output", "call_id": tool_call["call_id"], "output": tool_output["output"]},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": note_texts[0]}]},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": final_text}]},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": note_texts[1]}]},
        ]
        final_items = transcript_items()
        assert final_items == expected_responses
        assert last_good_items() == expected_responses
        serialized = json.dumps(final_items)
        assert "encrypted_content" not in serialized and "enc-scripted" not in serialized
        assert len([e for e in seen if e.get("type") == "configured" and e.get("converted") is True]) >= 2
        assert len(srv.requests) == 2
        assert routed == ["api.openai.com", "api.openai.com"]
        assert external == []
        assert not chrome_page.exceptions, chrome_page.exceptions
    finally:
        srv.close()


def test_settings_auth_matrix_reflects_signin_and_key_services(client, tmp_path, monkeypatch):
    """Settings shows auto as the signed plan; omitted-auth key services and unsigned auto never become sign-in."""
    routed, external = _route_network(monkeypatch, {})
    signed_in_store(r4.home())
    r4.write_doc(r4.home(), r4.config_doc({"c": {"name": "C", "config": {"provider": RESPONSES,
                                                                           "auth": "auto"}}}, "c"))
    status, data = client.request("/api/settings")
    assert status == 200 and data["current"] == "chatgpt"
    assert data["connection_credential"]["source"] == "sign-in"
    assert data["connection_credential"]["ready"] is True

    auth.Store().set_api_key("OPENROUTER_API_KEY", "fixture-openrouter-key")
    r4.write_doc(r4.home(), r4.config_doc({"openrouter": {
        "name": "OpenRouter", "config": {"provider": CHAT, "api_base": OR_BASE,
                                         "api_key_env": "OPENROUTER_API_KEY"}}}, "openrouter"))
    status, data = client.request("/api/settings")
    assert status == 200 and data["current"] == "openrouter"
    assert data["connection_credential"]["source"] == "saved"
    assert data["connection_credential"]["ready"] is True

    auth.Store().set_api_key("KIMI_CODE_API_KEY", "fixture-kimi-key")
    r4.write_doc(r4.home(), r4.config_doc({"kimi": {
        "name": "Kimi Coding", "config": {"provider": CHAT, "api_base": KIMI_BASE, "model": "k3.1-pro",
                                          "api_key_env": "KIMI_CODE_API_KEY"}}}, "kimi"))
    status, data = client.request("/api/settings")
    assert status == 200 and data["current"] == "kimi-coding"
    assert data["connection_credential"]["source"] == "saved"
    assert data["connection_credential"]["ready"] is True

    (r4.home() / "auth.json").unlink()
    auth.Store().set_api_key("OPENAI_API_KEY", "fixture-openai-key")
    r4.write_doc(r4.home(), r4.config_doc({"c": {"name": "C", "config": {"provider": RESPONSES,
                                                                           "auth": "auto"}}}, "c"))
    other = wb.Client(tmp_path / "other-client")
    try:
        status, data = other.request("/api/settings")
        assert status == 200 and data["current"] == "openai"
        assert data["connection_credential"]["source"] == "saved"
        assert data["connection_credential"]["ready"] is True
    finally:
        other.close()
    assert routed == [] and external == []


def test_browser_wizard_adds_preset_instead_of_overwriting_a_custom_endpoint_profile(
        client, chrome_page, monkeypatch):
    """An unfinished custom profile on the same address but with its own key variable is never reused by a preset."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    checked: list[tuple[str, dict[str, str]]] = []
    httpd = _model_list_server(checked)
    routed, external = _route_network(monkeypatch, {"openrouter.ai": httpd})
    try:
        custom = {"provider": CHAT, "api_base": OR_BASE, "auth": "api_key",
                  "api_key_env": "MY_CUSTOM_KEY", "model": "custom-model"}
        profiles = {"custom-id": {"name": "Gateway", "models": ["custom-model"], "config": custom}}
        r4.write_doc(r4.home(), r4.config_doc(profiles, "custom-id"))
        session.set_trust(client.hub.cwd, True)
        sid = wb.create(client)
        start(chrome_page, client, sid)
        chrome_page.wait_for("!view.modelsLoading")
        ms.open_models(chrome_page)
        ms.click(chrome_page, "Add connection")
        chrome_page.wait_for("Boolean(document.querySelector('[aria-label=\"Service preset\"]'))")
        ms.choose(chrome_page, "Service preset", "openrouter")
        ms.wait_editor(chrome_page, "OpenRouter")
        ms.edit(chrome_page, "Connection name", "Work OpenRouter")
        ms.edit(chrome_page, "Default model", "or-model")
        ms.edit(chrome_page, "API key", "fixture-or-key")
        ms.click(chrome_page, "Save")
        wait_until(lambda: len(session.read_settings()["connections"]) == 2,
                   what="the new connection to be saved")
        wait_until(lambda: len(checked) == 1, what="the connection model check")
        settings = session.read_settings()
        assert "custom-id" in settings["connections"]
        assert settings["connections"]["custom-id"]["name"] == "Gateway"
        assert settings["connections"]["custom-id"]["config"] == custom
        added = [(cid, profile) for cid, profile in settings["connections"].items() if cid != "custom-id"]
        assert len(added) == 1
        cid, profile = added[0]
        assert cid != "custom-id" and profile["name"] == "Work OpenRouter"
        assert profile["config"]["api_base"] == OR_BASE and profile["config"]["model"] == "or-model"
        assert profile["config"]["api_key_env"] == "OPENROUTER_API_KEY"
        assert settings.get("active_connection") != cid
        assert checked[0][0] == "/api/v1/models"
        assert checked[0][1]["authorization"] == "Bearer fixture-or-key"
        assert routed == ["openrouter.ai"] and external == []
        assert not chrome_page.exceptions, chrome_page.exceptions
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_browser_subagent_route_editor_saves_a_freehand_connection(client, chrome_page, monkeypatch):
    """The route card editor writes the connection field for a Freehand child and keeps it after reload."""
    routed, external = _route_network(monkeypatch, {})
    r4.write_doc(r4.home(), r4.config_doc({
        "r": {"name": "R", "models": ["fake"],
              "config": {"provider": RESPONSES, "api_base": "http://127.0.0.1:9/v1",
                         "model": "fake", "auth": "none"}},
        "profile-a": {"name": "Bound profile", "models": ["or-model"],
                      "config": {"provider": CHAT, "api_base": OR_BASE, "model": "or-model", "auth": "none"}},
    }, "r"))
    session.set_trust(client.hub.cwd, True)
    sid = wb.create(client)
    start(chrome_page, client, sid)
    ws.open_subagents(chrome_page)
    chrome_page.eval("document.querySelector('.subagent-settings [role=switch]').click()")
    wait_until(lambda: session.read_settings().get("subagent", {}).get("enabled") is True, what="subagent on")
    chrome_page.wait_for("document.querySelector('.subagent-settings [role=switch]').getAttribute('aria-checked') "
                         "=== 'true' && !document.querySelector('.subagent-settings').disabled")
    ws.click_panel_button(chrome_page, "Add route")
    chrome_page.wait_for(f"Boolean({ws.ROUTE_FORM})")
    ws.fill_route(chrome_page, "alias", "bound")
    ws.fill_route(chrome_page, "model", "fh/model")
    chrome_page.eval(f"{ws.ROUTE_FORM}.elements.namedItem('provider').value = 'Freehand'")
    ws.fill_route(chrome_page, "connection", "profile-a")
    ws.save_route(chrome_page)
    ws.wait_route_editor_closed(chrome_page)
    wait_until(lambda: "bound" in session.read_settings().get("subagent", {}).get("models", {}),
               what="the saved route")
    saved = session.read_settings()["subagent"]["models"]["bound"]
    assert saved["provider"] == "Freehand" and saved["connection"] == "profile-a"
    chrome_page.call("Page.reload")
    chrome_page.wait_for(f"typeof view !== 'undefined' && view.session === {json.dumps(sid)} && Boolean(view.state)")
    ws.open_subagents(chrome_page)
    chrome_page.wait_for("[...document.querySelectorAll('.subagent-settings .card .what')]"
                         ".some((node) => node.textContent.includes('profile-a'))")
    assert routed == [] and external == []
    assert not chrome_page.exceptions, chrome_page.exceptions
