"""Headless browser coverage for Kimi Coding stale-profile repair and Advanced auth guards."""
from __future__ import annotations

import json
import os

import pytest

from freehand import connections, model_catalog
from freehand.runtime import auth
import test_web_e2e as e2e
import test_workbench as wb
from test_web_workbench import start

client = wb.client
chrome_page = e2e.chrome_page

KIMI_URL = "https://api.kimi.ai/coding/v1"
KIMI_ENV = "KIMI_CODE_API_KEY"
MOONSHOT_ENV = "MOONSHOT_API_KEY"
MOONSHOT_SAVED = "sk-moonshot-saved-sentinel-4f2a"
MOONSHOT_ENV_TOKEN = "sk-moonshot-env-sentinel-9b1c"
EXISTING_KIMI_KEY = "sk-existing-kimi-key-sentinel-7d3e"
NEW_KIMI_KEY = "sk-new-kimi-browser-key-6c8f"
WIZARD_KIMI_KEY = "sk-wizard-kimi-browser-key-2a5d"

LOCAL_CONFIG = {
    "provider": "openai-chat",
    "api_base": "http://127.0.0.1:9/v1",
    "model": "local-fixture-model",
    "auth": "none",
}


@pytest.fixture(autouse=True)
def offline_kimi(monkeypatch):
    monkeypatch.delenv(KIMI_ENV, raising=False)
    monkeypatch.setattr(model_catalog, "_fetch_models", lambda cfg: [])
    monkeypatch.setattr(model_catalog, "list_models", lambda cfg: ["k3.1-pro", "k3.2-flash"])
    monkeypatch.setattr(model_catalog, "models_now", lambda cfg: ["k3.1-pro", "k3.2-flash"])


def kimi_cfg(**overrides) -> dict:
    cfg = {"provider": "openai-chat", "api_base": KIMI_URL, "model": "k3.1-pro",
           "auth": "api_key", "api_key_env": KIMI_ENV}
    cfg.update(overrides)
    return cfg


def local_default() -> dict:
    return {"name": "Local default", "config": dict(LOCAL_CONFIG)}


def seed_config(profiles: dict[str, dict], active: str = "current"):
    path = auth.home_path() / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    doc = {**existing,
           "connections_version": connections.SCHEMA_VERSION,
           "connections": profiles,
           "active_connection": active,
           "session_titles": "off"}
    path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    return path


def disk_doc(path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def overview_item(client, cid: str) -> dict:
    status, body = client.request("/api/workbench/connections")
    assert status == 200, body
    matches = [item for item in body["items"] if item["id"] == cid]
    assert len(matches) == 1, (cid, [item["id"] for item in body["items"]])
    return matches[0]


def install_recorder(page) -> None:
    page.eval("""(() => {
      window.__mutatingCalls = [];
      window.__connPostCount = 0;
      window.__originalApi = api;
      api = (path, body) => {
        if (body && (path === '/api/workbench/connection' || path === '/api/workbench/endpoint-key'
            || path === '/api/workbench/advanced')) {
          window.__mutatingCalls.push({path, body});
          if (path === '/api/workbench/connection') window.__connPostCount += 1;
        }
        return window.__originalApi(path, body);
      };
    })()""")


def mutating_calls(page) -> list[dict]:
    return page.eval("window.__mutatingCalls") or []


def connection_posts(page) -> list[dict]:
    return [c["body"] for c in mutating_calls(page) if c["path"] == "/api/workbench/connection"]


def open_simple_models(page, expected_rows: int) -> None:
    # Real Settings button then the Models tab in the dialog's navigation.
    page.eval("document.getElementById('settings').click()")
    page.wait_for("document.querySelector('#dialog')?.open === true && "
                  "Boolean(document.querySelector('#dialog nav button[data-tab=account]'))")
    page.eval("document.querySelector('#dialog nav button[data-tab=account]').click()")
    page.wait_for(
        "document.querySelector('#dialog .tabs > .settings-page > .pane')?.dataset.tab === 'account' && "
        "!document.querySelector('#dialog .tabs > .settings-page > .pane')?.hasAttribute('aria-busy') && "
        f"document.querySelectorAll('.models-simple .model-conn').length === {expected_rows}")


def open_simple_row_details(page, cid: str) -> None:
    card_sel = f'.models-simple .model-conn[data-connection="{cid}"]'
    card_js = f"document.querySelector({json.dumps(card_sel)})"
    page.eval(f"{card_js}?.getAttribute('aria-expanded') !== 'true' && {card_js}?.click()")
    page.wait_for(f"{card_js}?.getAttribute('aria-expanded') === 'true' && "
                  "Boolean(document.querySelector('.models-simple .conn-links'))")


def open_advanced_from_simple(page, cid: str, name: str) -> None:
    open_simple_row_details(page, cid)
    page.eval("document.querySelector('.models-simple .conn-links button:not(.danger)').click()")
    name_sel = '.connection-editor input[aria-label="Connection name"]'
    auth_sel = '.connection-editor select[aria-label="Authentication"]'
    page.wait_for(f"document.querySelector({json.dumps(name_sel)})?.value === {json.dumps(name)} && "
                  f"document.querySelector('.connection-row.selected')?.dataset.connection === {json.dumps(cid)} && "
                  f"Boolean(document.querySelector({json.dumps(auth_sel)}))")


def open_advanced_row(page, cid: str, name: str) -> None:
    row_sel = f'.connection-list .connection-row[data-connection="{cid}"]'
    name_sel = '.connection-editor input[aria-label="Connection name"]'
    auth_sel = '.connection-editor select[aria-label="Authentication"]'
    page.eval(f"window.__prevAdvAuth = document.querySelector({json.dumps(auth_sel)}); "
              f"document.querySelector({json.dumps(row_sel)}).click()")
    page.wait_for(f"document.querySelector({json.dumps(name_sel)})?.value === {json.dumps(name)} && "
                  f"document.querySelector('.connection-row.selected')?.dataset.connection === {json.dumps(cid)} && "
                  f"document.querySelector({json.dumps(auth_sel)}) && "
                  f"document.querySelector({json.dumps(auth_sel)}) !== window.__prevAdvAuth")


def change_select(page, selector: str, value: str) -> None:
    page.eval(f"window.__changeTarget = document.querySelector({json.dumps(selector)})")
    page.eval(f"window.__changeTarget.value = {json.dumps(value)}; "
              "window.__changeTarget.dispatchEvent(new Event('change', {bubbles:true}))")


def notice_empty(page) -> bool:
    return bool(page.eval("document.getElementById('notice').hidden"))


def test_simple_models_stale_kimi_save_key_repairs_profile_and_preserves_moonshot(
        client, chrome_page, monkeypatch):
    monkeypatch.setenv(MOONSHOT_ENV, MOONSHOT_ENV_TOKEN)
    stale = kimi_cfg(model="kimi-k3.1-pro", auth="chatgpt", api_key_env=MOONSHOT_ENV)
    profiles = {"current": local_default(), "stale_kimi": {"name": "Stale Kimi", "config": stale}}
    path = seed_config(profiles)
    auth.Store().set_api_key(MOONSHOT_ENV, MOONSHOT_SAVED)
    start(chrome_page, client, wb.create(client))
    chrome_page.wait_for("!view.modelsLoading")
    open_simple_models(chrome_page, 2)

    cid = "stale_kimi"
    row_sel = f'.models-simple .model-conn[data-connection="{cid}"]'
    state_sel = row_sel + " .state"
    state_js = f"document.querySelector({json.dumps(state_sel)})"
    before_tone = chrome_page.eval(f"[{state_js}.classList.contains('ok'), {state_js}.classList.contains('warn')]")
    assert before_tone == [False, True]
    item_before = overview_item(client, cid)
    assert item_before["credential"]["ready"] is False and item_before["repair"]["message"]

    open_simple_row_details(chrome_page, cid)
    key_input_sel = '.models-simple .key-entry input[type="password"][aria-label="API key"]'
    key_card_js = "document.querySelector('.models-simple .conn-sub')"
    detail_sel = ".models-simple .conn-sub .what span"
    chrome_page.wait_for(f"Boolean(document.querySelector({json.dumps(key_input_sel)}))")
    detail = chrome_page.eval(f"document.querySelector({json.dumps(detail_sel)})?.textContent || ''")
    assert detail.strip() and item_before["repair"]["message"] in detail
    assert KIMI_ENV in detail and "k3.1-pro" in detail
    assert chrome_page.eval(f"{state_js}.classList.contains('warn')")

    install_recorder(chrome_page)
    chrome_page.eval(f"window.__keyBoxBefore = document.querySelector({json.dumps(key_input_sel)})")
    chrome_page.eval(f"window.__keyBoxBefore.value = {json.dumps(NEW_KIMI_KEY)}; "
                     "window.__keyBoxBefore.dispatchEvent(new Event('input', {bubbles:true}))")
    chrome_page.eval(f"{key_card_js}.querySelector('button.ink').click()")
    chrome_page.wait_for(
        "window.__connPostCount === 1 && !window.__keyBoxBefore.isConnected && "
        f"document.querySelector({json.dumps(state_sel)})?.classList.contains('ok')")

    assert notice_empty(chrome_page)
    assert chrome_page.eval(f"!document.querySelector({json.dumps(state_sel)}).classList.contains('warn')")
    assert not chrome_page.eval("Boolean(document.querySelector('.models-simple input[type=password]'))")

    raw = path.read_text(encoding="utf-8")
    saved_cfg = json.loads(raw)["connections"][cid]["config"]
    assert saved_cfg["provider"] == "openai-chat"
    assert saved_cfg["auth"] == "api_key"
    assert saved_cfg["api_key_env"] == KIMI_ENV
    assert saved_cfg["model"] == "k3.1-pro"
    assert saved_cfg["api_base"] == KIMI_URL
    assert NEW_KIMI_KEY not in raw and MOONSHOT_SAVED not in raw and MOONSHOT_ENV_TOKEN not in raw

    keys = auth.Store().api_keys()
    assert keys[KIMI_ENV] == NEW_KIMI_KEY
    assert keys[MOONSHOT_ENV] == MOONSHOT_SAVED
    assert os.environ[MOONSHOT_ENV] == MOONSHOT_ENV_TOKEN

    posts = connection_posts(chrome_page)
    assert len(posts) == 1 and posts[0]["id"] == cid and posts[0]["key"] == NEW_KIMI_KEY
    assert posts[0]["config"]["api_key_env"] == KIMI_ENV and posts[0]["config"]["auth"] == "api_key"

    after_item = overview_item(client, cid)
    assert "repair" not in after_item
    assert after_item["credential"]["ready"] is True and after_item["credential"]["source"] == "saved"
    assert after_item["credential"]["variable"] == KIMI_ENV

    # A freshly reopened Models view also has no repair prompt on the repaired row.
    chrome_page.eval("void openSettings('account')")
    chrome_page.wait_for(f"document.querySelector({json.dumps(state_sel)})?.classList.contains('ok')")
    open_simple_row_details(chrome_page, cid)
    chrome_page.wait_for(f"Boolean(document.querySelector({json.dumps(detail_sel)}))")
    new_detail = chrome_page.eval(f"document.querySelector({json.dumps(detail_sel)}).textContent")
    assert new_detail.strip() and item_before["repair"]["message"] not in new_detail
    assert MOONSHOT_ENV not in new_detail
    assert chrome_page.eval("document.querySelector('.models-simple .key-entry') === null")
    assert notice_empty(chrome_page)
    assert not chrome_page.exceptions


def test_simple_models_user_model_choice_precedence_on_stale_kimi(client, chrome_page, monkeypatch):
    monkeypatch.setenv(MOONSHOT_ENV, MOONSHOT_ENV_TOKEN)
    stale = kimi_cfg(model="kimi-k3.1-pro", auth="chatgpt", api_key_env=MOONSHOT_ENV)
    profiles = {
        "current": local_default(),
        "stale_env_model": {"name": "Kimi old env", "config": stale, "models": ["k3.2-flash", "k3.1-pro"]},
    }
    path = seed_config(profiles)
    auth.Store().set_api_key(MOONSHOT_ENV, MOONSHOT_SAVED)
    start(chrome_page, client, wb.create(client))
    chrome_page.wait_for("!view.modelsLoading")
    open_simple_models(chrome_page, 2)
    open_simple_row_details(chrome_page, "stale_env_model")

    picker_sel = '.models-simple select[aria-label="Model"]'
    chrome_page.wait_for(f"Boolean(document.querySelector({json.dumps(picker_sel)}))")
    options = chrome_page.eval(f"[...document.querySelector({json.dumps(picker_sel)}).options].map(o => o.value)")
    assert "k3.2-flash" in options

    install_recorder(chrome_page)
    chrome_page.eval(f"window.__pickerBefore = document.querySelector({json.dumps(picker_sel)})")
    chrome_page.eval("window.__pickerBefore.value = 'k3.2-flash'; "
                     "window.__pickerBefore.dispatchEvent(new Event('change', {bubbles:true}))")
    chrome_page.wait_for(
        f"document.querySelector({json.dumps(picker_sel)}) && "
        f"document.querySelector({json.dumps(picker_sel)}) !== window.__pickerBefore && "
        f"document.querySelector({json.dumps(picker_sel)}).value === 'k3.2-flash' && "
        "window.__connPostCount === 1")

    assert notice_empty(chrome_page)
    raw = path.read_text(encoding="utf-8")
    saved_profile = json.loads(raw)["connections"]["stale_env_model"]
    saved_cfg = saved_profile["config"]
    assert saved_cfg["model"] == "k3.2-flash"
    assert saved_cfg["api_key_env"] == KIMI_ENV
    assert saved_cfg["auth"] == "api_key"
    assert saved_cfg["provider"] == "openai-chat"
    assert saved_profile["models"] == ["k3.2-flash", "k3.1-pro"]
    assert MOONSHOT_SAVED not in raw and MOONSHOT_ENV_TOKEN not in raw

    keys = auth.Store().api_keys()
    assert keys.get(MOONSHOT_ENV) == MOONSHOT_SAVED and KIMI_ENV not in keys
    assert os.environ[MOONSHOT_ENV] == MOONSHOT_ENV_TOKEN

    after_item = overview_item(client, "stale_env_model")
    assert "repair" not in after_item and after_item["config"]["model"] == "k3.2-flash"
    # The route is repaired, but with no Kimi key stored yet the card must still not claim readiness.
    assert after_item["credential"]["ready"] is False
    state_sel = '.models-simple .model-conn[data-connection="stale_env_model"] .state'
    assert chrome_page.eval(f"document.querySelector({json.dumps(state_sel)})"
                            ".classList.contains('warn')")

    posts = connection_posts(chrome_page)
    assert len(posts) == 1 and posts[0]["id"] == "stale_env_model" and posts[0]["key"] is None
    assert posts[0]["config"]["model"] == "k3.2-flash" and posts[0]["config"]["api_key_env"] == KIMI_ENV
    assert not chrome_page.exceptions


def test_simple_models_add_kimi_wizard_does_not_overwrite_repair_profile(client, chrome_page, monkeypatch):
    monkeypatch.setenv(MOONSHOT_ENV, MOONSHOT_ENV_TOKEN)
    stale = kimi_cfg(model="kimi-k3.1-pro", auth="chatgpt", api_key_env=MOONSHOT_ENV)
    stale_profile = {"name": "Stale Kimi", "config": stale}
    profiles = {"current": local_default(), "stale_kimi": stale_profile}
    path = seed_config(profiles)
    auth.Store().set_api_key(MOONSHOT_ENV, MOONSHOT_SAVED)
    start(chrome_page, client, wb.create(client))
    chrome_page.wait_for("!view.modelsLoading")
    open_simple_models(chrome_page, 2)

    install_recorder(chrome_page)
    chrome_page.eval("document.querySelector('.models-simple .section-head .section-tools button').click()")
    tile_sel = '.models-simple .service-tile[data-service="kimi-coding"]'
    chrome_page.wait_for(f"Boolean(document.querySelector({json.dumps(tile_sel)}))")
    chrome_page.eval(f"document.querySelector({json.dumps(tile_sel)}).click()")

    wizard_key_sel = '.models-simple input[type="password"][aria-label="API key"]'
    submit_sel = '.models-simple .settings-actions button.ink'
    chrome_page.wait_for(f"Boolean(document.querySelector({json.dumps(wizard_key_sel)})) && "
                         f"Boolean(document.querySelector({json.dumps(submit_sel)}))")
    chrome_page.eval(f"window.__wizardKeyBefore = document.querySelector({json.dumps(wizard_key_sel)})")
    chrome_page.eval(f"window.__wizardKeyBefore.value = {json.dumps(WIZARD_KIMI_KEY)}; "
                     "window.__wizardKeyBefore.dispatchEvent(new Event('input', {bubbles:true}))")
    chrome_page.eval(f"document.querySelector({json.dumps(submit_sel)}).click()")
    chrome_page.wait_for("!window.__wizardKeyBefore.isConnected && "
                         "document.querySelectorAll('.models-simple .model-conn').length === 3 && "
                         "Boolean(document.querySelector('.models-simple .model-conn.open'))")

    new_cid = chrome_page.eval("document.querySelector('.models-simple .model-conn.open').dataset.connection")
    assert new_cid and new_cid != "stale_kimi"
    raw = path.read_text(encoding="utf-8")
    doc = json.loads(raw)
    assert len(doc["connections"]) == 3
    assert doc["connections"]["stale_kimi"] == stale_profile
    new_cfg = doc["connections"][new_cid]["config"]
    assert new_cfg["provider"] == "openai-chat"
    assert new_cfg["auth"] == "api_key"
    assert new_cfg["api_key_env"] == KIMI_ENV
    assert new_cfg["model"] == "k3.1-pro"
    assert WIZARD_KIMI_KEY not in raw and MOONSHOT_SAVED not in raw and MOONSHOT_ENV_TOKEN not in raw

    keys = auth.Store().api_keys()
    assert keys[KIMI_ENV] == WIZARD_KIMI_KEY and keys[MOONSHOT_ENV] == MOONSHOT_SAVED
    assert os.environ[MOONSHOT_ENV] == MOONSHOT_ENV_TOKEN

    stale_item = overview_item(client, "stale_kimi")
    assert stale_item["config"] == stale and "repair" in stale_item
    new_item = overview_item(client, new_cid)
    assert "repair" not in new_item and new_item["credential"]["ready"] is True

    posts = connection_posts(chrome_page)
    assert len(posts) == 1 and "id" not in posts[0] and posts[0]["key"] == WIZARD_KIMI_KEY
    assert notice_empty(chrome_page)
    assert not chrome_page.exceptions


def test_advanced_invalid_kimi_auth_blocked_and_whitespace_key_ignored(client, chrome_page, monkeypatch):
    bad_cases = [
        ("bad_none", "none", "Kimi auth none", "api_key"),
        ("bad_chatgpt", "chatgpt", "Kimi auth chatgpt", "auto"),
        ("bad_false", False, "Kimi auth false", "api_key"),
    ]
    profiles = {"current": local_default()}
    for cid, bad_auth, name, _ in bad_cases:
        profiles[cid] = {"name": name, "config": kimi_cfg(auth=bad_auth)}
    profiles["valid_kimi"] = {"name": "Kimi valid", "config": kimi_cfg()}
    path = seed_config(profiles)
    auth.Store().set_api_key(KIMI_ENV, EXISTING_KIMI_KEY)
    start(chrome_page, client, wb.create(client))
    chrome_page.wait_for("!view.modelsLoading")
    open_simple_models(chrome_page, len(profiles))
    install_recorder(chrome_page)

    auth_sel = '.connection-editor select[aria-label="Authentication"]'
    save_sel = '.connection-editor .settings-actions button.ink'
    first = True
    for cid, _bad_auth, name, chosen_mode in bad_cases:
        if first:
            open_advanced_from_simple(chrome_page, cid, name)
            first = False
        else:
            open_advanced_row(chrome_page, cid, name)
        chrome_page.eval(f"document.querySelector({json.dumps(auth_sel)}).closest('details').open = true")
        sel_js = f"document.querySelector({json.dumps(auth_sel)})"
        value, options = chrome_page.eval(f"[{sel_js}.value, [...{sel_js}.options].map(o => o.value)]")
        assert value == ""
        assert options[0] == "" and set(options) == {"", "auto", "api_key"}

        bytes_before = path.read_bytes()
        keys_before = dict(auth.Store().api_keys())
        calls_before = len(mutating_calls(chrome_page))
        posts_before = len(connection_posts(chrome_page))
        chrome_page.eval(f"window.__advSaveBtn = document.querySelector({json.dumps(save_sel)}); "
                         "window.__advSaveBtn.click()")
        chrome_page.wait_for("window.__advSaveBtn && !window.__advSaveBtn.disabled && "
                             "!document.getElementById('notice').hidden && "
                             "document.getElementById('notice').textContent.trim().length > 0")

        assert len(connection_posts(chrome_page)) == posts_before
        assert len(mutating_calls(chrome_page)) == calls_before
        assert path.read_bytes() == bytes_before
        assert auth.Store().api_keys() == keys_before
        blocked = chrome_page.eval(f"[{sel_js}.value, {sel_js}.disabled]")
        assert blocked == ["", False]
        assert EXISTING_KIMI_KEY not in chrome_page.eval("document.getElementById('notice').textContent")

        chrome_page.eval("document.querySelector('#notice button.close')?.click()")
        assert notice_empty(chrome_page)
        change_select(chrome_page, auth_sel, chosen_mode)
        chrome_page.eval(f"window.__prevAdvAuth = document.querySelector({json.dumps(auth_sel)})")
        chrome_page.eval(f"document.querySelector({json.dumps(save_sel)}).click()")
        chrome_page.wait_for(
            f"window.__connPostCount >= {posts_before + 1} && "
            f"document.querySelector({json.dumps(auth_sel)}) && "
            f"document.querySelector({json.dumps(auth_sel)}) !== window.__prevAdvAuth && "
            f"document.querySelector({json.dumps(auth_sel)}).value === {json.dumps(chosen_mode)} && "
            f"!document.querySelector({json.dumps(auth_sel)}).disabled")

        saved_cfg = disk_doc(path)["connections"][cid]["config"]
        assert saved_cfg["auth"] == chosen_mode
        assert saved_cfg["provider"] == "openai-chat"
        assert saved_cfg["api_key_env"] == KIMI_ENV
        assert saved_cfg["model"] == "k3.1-pro"
        item = overview_item(client, cid)
        assert "repair" not in item and item["credential"]["ready"] is True
        assert auth.Store().api_keys()[KIMI_ENV] == EXISTING_KIMI_KEY
        cid_posts = [b for b in connection_posts(chrome_page) if b.get("id") == cid]
        assert cid_posts and cid_posts[-1]["key"] is None
        assert notice_empty(chrome_page)

    open_advanced_row(chrome_page, "valid_kimi", "Kimi valid")
    key_sel = '.connection-editor input[aria-label="API key"]'
    chrome_page.wait_for(f"document.querySelector({json.dumps(auth_sel)})?.value === 'api_key' && "
                         f"Boolean(document.querySelector({json.dumps(key_sel)}))")
    before_ws_posts = len(connection_posts(chrome_page))
    chrome_page.eval(f"window.__wsKeyInput = document.querySelector({json.dumps(key_sel)})")
    chrome_page.eval("window.__wsKeyInput.value = '   '; "
                     "window.__wsKeyInput.dispatchEvent(new Event('input', {bubbles:true}))")
    chrome_page.eval(f"document.querySelector({json.dumps(save_sel)}).click()")
    chrome_page.wait_for(
        f"window.__connPostCount >= {before_ws_posts + 1} && "
        f"document.querySelector({json.dumps(key_sel)}) && "
        f"document.querySelector({json.dumps(key_sel)}) !== window.__wsKeyInput && "
        f"document.querySelector({json.dumps(key_sel)}).value === '' && "
        f"document.querySelector({json.dumps(auth_sel)})?.value === 'api_key'")

    assert auth.Store().api_keys()[KIMI_ENV] == EXISTING_KIMI_KEY
    valid_cfg = disk_doc(path)["connections"]["valid_kimi"]["config"]
    assert valid_cfg["api_key_env"] == KIMI_ENV and valid_cfg["model"] == "k3.1-pro"
    assert valid_cfg["auth"] == "api_key"
    assert EXISTING_KIMI_KEY not in path.read_text(encoding="utf-8")
    non_connection = [c for c in mutating_calls(chrome_page) if c["path"] != "/api/workbench/connection"]
    assert non_connection == []
    ws_posts = [b for b in connection_posts(chrome_page) if b.get("id") == "valid_kimi"]
    assert len(ws_posts) == 1 and ws_posts[0]["key"] is None and ws_posts[0]["remove_key"] is False
    assert notice_empty(chrome_page)
    assert not chrome_page.exceptions
