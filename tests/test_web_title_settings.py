"""Real Chromium checks for title settings UI, stale 409 refresh and manual title/flag merging."""
from __future__ import annotations

import json
import threading

from fake_providers import FakeChat
from freehand import session
from freehand.runtime import providers
from repl_driver import wait_until
import test_connections as conn
import test_web_e2e as e2e
import test_workbench as wb
from test_web_workbench import start

client = wb.client
chrome_page = e2e.chrome_page
REAL_AUTO_TITLES = session.auto_titles
TITLE_SWITCH = "document.querySelector('.title-setting [role=\"switch\"]')"
TITLE_SELECTS = "document.querySelectorAll('.title-options select')"
TITLE_INPUT = "document.querySelector('.title-options input[type=\"text\"]')"
TITLE_SUBMIT = "[...document.querySelectorAll('.title-options button')].find(b => b.type === 'submit')"
TITLE_SUBMIT_READY = (f"(() => {{ const b = {TITLE_SUBMIT}; "
                      "return Boolean(b) && !b.disabled && !b.hidden; })()")


def expected_of(view):
    result = {"enabled": view["enabled"], "mode": view["mode"]}
    if view["mode"] == "fixed":
        result.update(connection_id=view["connection_id"], model=view["model"],
                      models_scope=view.get("models_scope"))
    return result


def wait_title_threads():
    wait_until(lambda: not [t for t in threading.enumerate() if t.name == "freehand-title"],
               what="the automatic title threads")


def test_general_title_settings_show_data_policy_and_refresh_after_stale_409(client, chrome_page):
    srv_a, srv_b = FakeChat([]), FakeChat([])
    try:
        a = conn.add(client, "Alpha", {"provider": "openai-chat", "api_base": f"{srv_a.url}/v1",
                                       "auth": "none", "model": "model-a"}, default=True)
        b = conn.add(client, "Beta", {"provider": "openai-chat", "api_base": f"{srv_b.url}/v1",
                                      "auth": "none", "model": "model-b"})
        for cid, names in ((a, ["model-a", "model-a2"]), (b, ["model-b", "model-b2"])):
            status, data = wb.post(client, "connection", operation="models", id=cid, models=names)
            assert status == 200, data
        sid = wb.create(client)
        start(chrome_page, client, sid)
        chrome_page.eval("void openSettings('defaults')")
        chrome_page.wait_for(f"Boolean({TITLE_SWITCH}) && Boolean(document.querySelector('.title-route'))")

        english = chrome_page.eval("document.querySelector('.title-setting').textContent")
        assert "1,000" in english
        assert all(term in english.lower() for term in ("embedded", "path", "image"))
        chrome_page.eval("freehandLanguage('zh')")
        chrome_page.wait_for("document.documentElement.lang === 'zh-CN' && "
                             "document.querySelector('.title-setting').textContent.includes('1,000')")
        chinese = chrome_page.eval("document.querySelector('.title-setting').textContent")
        assert chinese != english and "1,000" in chinese
        assert all(term in chinese for term in ("嵌入", "路径", "图片"))
        chrome_page.eval("freehandLanguage('en')")
        chrome_page.wait_for("document.documentElement.lang === 'en' && "
                             "document.querySelector('.title-setting').textContent"
                             ".toLowerCase().includes('image')")

        chrome_page.wait_for(f"{TITLE_SWITCH}?.getAttribute('aria-checked') === 'true' && "
                             f"!{TITLE_SWITCH}.disabled")
        chrome_page.eval(f"{TITLE_SWITCH}.click()")
        wait_until(lambda: session.read_settings().get("session_titles") == "off", what="titles off")
        chrome_page.wait_for(f"{TITLE_SWITCH}?.getAttribute('aria-checked') === 'false'")
        chrome_page.eval(f"{TITLE_SWITCH}.click()")
        wait_until(lambda: session.read_settings().get("session_titles") == "auto", what="titles on")
        chrome_page.wait_for(f"{TITLE_SWITCH}?.getAttribute('aria-checked') === 'true'")

        chrome_page.eval("""(() => {
          const [mode, connection] = document.querySelectorAll('.title-options select');
          mode.value = 'fixed'; mode.dispatchEvent(new Event('change', {bubbles: true}));
          connection.value = %s; connection.dispatchEvent(new Event('change', {bubbles: true}));
        })()""" % json.dumps(a))
        chrome_page.wait_for(f"Array.from({TITLE_SELECTS}[2]?.options || [])"
                             ".some(o => o.value === 'model-a2')")
        chrome_page.eval(f"""(() => {{
          const models = {TITLE_SELECTS}[2];
          models.value = 'model-a2'; models.dispatchEvent(new Event('change', {{bubbles: true}}));
        }})()""")
        chrome_page.wait_for(TITLE_SUBMIT_READY)
        chrome_page.eval(f"(() => {{ {TITLE_SUBMIT}.click(); }})()")
        wait_until(lambda: session.read_settings().get("title_model") ==
                   {"connection_id": a, "model": "model-a2"}, what="the saved listed title model")
        chrome_page.wait_for(f"{TITLE_SELECTS}[0]?.value === 'fixed' && "
                             f"{TITLE_SELECTS}[2]?.value === 'model-a2'")
        chrome_page.wait_for("document.querySelector('.title-route')?.textContent.includes('model-a2')")

        chrome_page.eval(f"""(() => {{
          const models = {TITLE_SELECTS}[2];
          models.value = '\\u0000other'; models.dispatchEvent(new Event('change', {{bubbles: true}}));
          const input = {TITLE_INPUT};
          input.value = 'CUSTOM-MODEL'; input.dispatchEvent(new Event('input', {{bubbles: true}}));
        }})()""")
        chrome_page.wait_for(TITLE_SUBMIT_READY)
        chrome_page.eval(f"(() => {{ {TITLE_SUBMIT}.click(); }})()")
        wait_until(lambda: session.read_settings().get("title_model") ==
                   {"connection_id": a, "model": "CUSTOM-MODEL"}, what="the saved manual title model")
        chrome_page.wait_for(f"{TITLE_SELECTS}[0]?.value === 'fixed'")

        chrome_page.wait_for(f"{TITLE_SWITCH}?.getAttribute('aria-checked') === 'true' && "
                             f"!{TITLE_SWITCH}.disabled")
        chrome_page.eval(f"{TITLE_SWITCH}.click()")
        wait_until(lambda: session.read_settings().get("session_titles") == "off", what="titles off again")
        chrome_page.wait_for(f"{TITLE_SWITCH}?.getAttribute('aria-checked') === 'false'")
        view = client.request("/api/settings")[1]["title_model"]
        expected = expected_of(view)
        assert expected["enabled"] is False and expected["mode"] == "fixed"
        status, saved = client.request("/api/settings", {
            "key": "session_titles", "value": "auto", "expected": expected})
        assert status == 200, saved
        chrome_page.eval("""(() => {
          window.__settingsPosts = [];
          const real = window.fetch;
          window.fetch = async (input, init) => {
            const url = typeof input === 'string' ? input : input.url;
            const path = new URL(url, location.href).pathname;
            const method = (init && init.method) || (input && input.method) || 'GET';
            if (method === 'POST' && (path === '/api/settings' || path.startsWith('/api/settings/'))) {
              const entry = {path, body: init && init.body ? JSON.parse(init.body) : null};
              window.__settingsPosts.push(entry);
              const response = await real(input, init);
              entry.status = response.status;
              return response;
            }
            return real(input, init);
          };
        })()""")
        chrome_page.eval(f"{TITLE_SWITCH}.click()")
        chrome_page.wait_for("window.__settingsPosts.length >= 1 && "
                             "window.__settingsPosts[0].status === 409")
        chrome_page.wait_for(f"{TITLE_SWITCH}?.getAttribute('aria-checked') === 'true' && "
                             f"!{TITLE_SWITCH}.disabled")
        assert session.read_settings()["session_titles"] == "auto"
        assert chrome_page.eval("window.__settingsPosts.length") == 1
        assert chrome_page.eval("window.__settingsPosts[0].path") == "/api/settings"
        assert chrome_page.eval("window.__settingsPosts[0].body.value") == "auto"
        assert chrome_page.eval("window.__settingsPosts[0].body.expected.enabled") is False

        view = client.request("/api/settings")[1]["title_model"]
        routes = {profile["id"]: profile for profile in view["connections"]}
        status, saved = client.request("/api/settings/title_model", {
            "mode": "fixed", "connection_id": b, "model": "BETA-MODEL",
            "models_scope": routes[b]["models_scope"], "expected": expected_of(view)})
        assert status == 200, saved
        chrome_page.eval("window.__settingsPosts = []")
        chrome_page.eval(f"""(() => {{
          const connection = {TITLE_SELECTS}[1];
          connection.value = {json.dumps(b)};
          connection.dispatchEvent(new Event('change', {{bubbles: true}}));
        }})()""")
        chrome_page.wait_for(f"Array.from({TITLE_SELECTS}[2]?.options || [])"
                             ".some(o => o.value === 'model-b2')")
        chrome_page.eval(f"""(() => {{
          const models = {TITLE_SELECTS}[2];
          models.value = '\\u0000other'; models.dispatchEvent(new Event('change', {{bubbles: true}}));
          const input = {TITLE_INPUT};
          input.value = 'STALE-EDIT'; input.dispatchEvent(new Event('input', {{bubbles: true}}));
        }})()""")
        chrome_page.wait_for(f"{TITLE_INPUT}?.value === 'STALE-EDIT'")
        chrome_page.wait_for(TITLE_SUBMIT_READY)
        chrome_page.eval(f"(() => {{ {TITLE_SUBMIT}.click(); }})()")
        chrome_page.wait_for("window.__settingsPosts.length >= 1 && "
                             "window.__settingsPosts[0].status === 409")
        chrome_page.wait_for(f"{TITLE_SELECTS}[1]?.value === {json.dumps(b)} && "
                             f"{TITLE_SELECTS}[2]?.value === 'BETA-MODEL'")
        assert chrome_page.eval("window.__settingsPosts.length") == 1
        assert chrome_page.eval("window.__settingsPosts[0].path") == "/api/settings/title_model"
        assert chrome_page.eval("window.__settingsPosts[0].body.model") == "STALE-EDIT"
        assert session.read_settings()["title_model"] == {"connection_id": b, "model": "BETA-MODEL"}
    finally:
        srv_a.close()
        srv_b.close()


def test_manual_title_and_flags_survive_auto_title_and_sse(client, chrome_page, monkeypatch):
    monkeypatch.setattr(session, "auto_titles", REAL_AUTO_TITLES)
    title_started, release_title = threading.Event(), threading.Event()

    def gated_title(_body):
        title_started.set()
        assert release_title.wait(20)
        return {"content": "AUTO TITLE"}

    srv = FakeChat([{"content": "The answer."}, gated_title])
    try:
        session.save_setting("provider", providers.CHAT)
        session.save_setting("model", "fixture-model")
        session.save_setting("api_base", srv.url)
        session.save_setting("auth", "none")
        session.save_setting("api_key_env", None)
        sid = wb.create(client)
        start(chrome_page, client, sid)
        chrome_page.wait_for("Boolean(view.stream) && view.stream.readyState === EventSource.OPEN")
        seen: list[dict] = []
        client.events(sid, seen)
        e2e._type(chrome_page, "first question")
        e2e._press(chrome_page, "Enter", 13)
        assert title_started.wait(20)
        status, body = client.request(f"/api/sessions/{sid}/title", {"title": "MANUAL NAME"})
        assert status == 200, body
        release_title.set()
        wait_title_threads()
        chrome_page.wait_for("view.state?.title === 'MANUAL NAME'")
        assert session.info(session.sessions_dir() / sid)["title"] == "MANUAL NAME"
        assert not any(event.get("type") == "title" and event.get("title") == "AUTO TITLE"
                       for event in seen)

        status, body = client.request(f"/api/sessions/{sid}/flag", {"name": "pinned", "on": True})
        assert status == 200, body
        chrome_page.wait_for("view.state?.pinned === true")
        assert chrome_page.eval("document.getElementById('title').textContent") == "MANUAL NAME"

        chrome_page.eval("document.getElementById('title').click()")
        chrome_page.wait_for("document.getElementById('title').isContentEditable")
        chrome_page.eval("document.getElementById('title').textContent = 'Pinned Draft'")
        e2e._press(chrome_page, "Enter", 13)
        chrome_page.wait_for("view.state?.title === 'Pinned Draft' && "
                             "!document.getElementById('title').isContentEditable")
        info = json.loads((session.sessions_dir() / sid / "session.json").read_text(encoding="utf-8"))
        assert info["title"] == "Pinned Draft" and info.get("pinned") is True
        assert chrome_page.eval("view.state?.pinned === true")

        chrome_page.eval("document.getElementById('title').click()")
        chrome_page.wait_for("document.getElementById('title').isContentEditable")
        chrome_page.eval("document.getElementById('title').textContent = 'Archived Draft'")
        status, body = client.request(f"/api/sessions/{sid}/flag", {"name": "archived", "on": True})
        assert status == 200, body
        chrome_page.wait_for("view.state?.archived === true")
        assert chrome_page.eval("document.getElementById('title').textContent") == "Archived Draft"
        e2e._press(chrome_page, "Enter", 13)
        chrome_page.wait_for("view.state?.title === 'Archived Draft' && "
                             "!document.getElementById('title').isContentEditable")
        info = json.loads((session.sessions_dir() / sid / "session.json").read_text(encoding="utf-8"))
        assert info["title"] == "Archived Draft" and info.get("archived") is True
        assert chrome_page.eval("view.state?.archived === true")
    finally:
        release_title.set()
        srv.close()
