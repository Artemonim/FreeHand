"""Real Chrome workflow for persisted subagent routes and recoverable Settings drafts."""
from __future__ import annotations

import json

from repl_driver import wait_until
from freehand import session
import test_web_e2e as e2e
import test_workbench as wb
from test_web_workbench import start

client = wb.client
chrome_page = e2e.chrome_page

ROUTE_FORM = "[...document.querySelectorAll('.subagent-settings form')].find(f => f.elements.namedItem('alias'))"


def settings_tab(page, tab):
    page.eval(f"document.querySelector('.settings nav button[data-tab={tab}]').click()")
    page.wait_for(f"Boolean(document.querySelector('.settings-page .pane[data-tab={tab}]'))")


def open_subagents(page):
    if not page.eval("document.getElementById('dialog').open"):
        page.eval("document.getElementById('settings').click()")
    page.wait_for("document.getElementById('dialog').open && "
                  "Boolean(document.querySelector('.settings nav button[data-tab=subagents]'))")
    settings_tab(page, "subagents")
    page.wait_for("Boolean(document.querySelector('.settings-page .pane[data-tab=subagents] .subagent-settings'))")


def click_panel_button(page, label):
    page.eval("[...document.querySelectorAll('.subagent-settings button')]"
              f".find(b => b.textContent === {json.dumps(label)}).click()")


def click_route_button(page, alias, label):
    page.eval("(() => {const rows = [...document.querySelectorAll('.subagent-settings .card')]; "
              f"const row = rows.find(r => r.querySelector('.what b')?.textContent === {json.dumps(alias)}); "
              f"[...row.querySelectorAll('button')].find(b => b.textContent === {json.dumps(label)}).click();}})()")


def fill_route(page, name, value):
    page.eval(f"(() => {{const field = {ROUTE_FORM}.elements.namedItem({json.dumps(name)}); "
              f"field.value = {json.dumps(value)};}})()")


def open_route_advanced(page, opened=True):
    page.eval(f"{ROUTE_FORM}.querySelector('details.more-settings').open = {json.dumps(opened)}")


def save_route(page):
    page.eval(f"[...{ROUTE_FORM}.querySelectorAll('button')].find(b => b.textContent === 'Save route').click()")


def wait_route_editor_closed(page):
    page.wait_for("![...document.querySelectorAll('.subagent-settings form')]"
                  ".some(f => f.elements.namedItem('alias'))")


def fill_section(page, name, value):
    page.eval("document.querySelector('.subagent-settings > details.more-settings > form')"
              f".elements.namedItem({json.dumps(name)}).value = {json.dumps(value)}")


def wait_default_route(page, value):
    page.wait_for("(() => {const select = document.querySelector('[aria-label=\"Default route\"]'); "
                  "const panel = select.closest('.subagent-settings'); "
                  f"return !select.disabled && !panel.disabled && select.value === {json.dumps(value)};}})()")


def test_subagent_settings_full_workflow_arguments_recovery_and_reload(client, chrome_page):
    """A settings draft must survive validation and every saved route/default edit must survive a real reload."""
    sid = wb.create(client)
    start(chrome_page, client, sid)
    open_subagents(chrome_page)
    assert chrome_page.eval("document.querySelector('.settings-select').value") == "subagents"
    assert chrome_page.eval("document.querySelector('[aria-label=\"Default route\"]').value") == ""

    chrome_page.eval("document.querySelector('.subagent-settings [role=switch]').click()")
    wait_until(lambda: session.read_settings().get("subagent", {}).get("enabled") is True,
               what="subagent enablement")
    chrome_page.wait_for("document.querySelector('.subagent-settings [role=switch]').getAttribute('aria-checked') "
                         "=== 'true' && !document.querySelector('.subagent-settings').disabled")

    click_panel_button(chrome_page, "Add route")
    chrome_page.wait_for(f"Boolean({ROUTE_FORM})")
    for name, value in [("alias", "zeta"), ("model", "old/model"), ("reasoning", "high"),
                        ("description", "Initial route"), ("timeout_s", "120")]:
        fill_route(chrome_page, name, value)
    chrome_page.eval(f"{ROUTE_FORM}.elements.namedItem('provider').value = 'Pi'")
    provider_args = ["--flag", "", "two words", "  spaced  "]
    read_only_args = ["--tools", "read,grep", ""]
    no_tools_args = ["--mode", "no tools"]
    open_route_advanced(chrome_page)
    fill_route(chrome_page, "provider_args", json.dumps(provider_args))
    fill_route(chrome_page, "read_only", json.dumps(read_only_args))
    fill_route(chrome_page, "no_tools", json.dumps(no_tools_args))
    save_route(chrome_page)
    wait_route_editor_closed(chrome_page)
    wait_until(lambda: "zeta" in session.read_settings()["subagent"]["models"], what="the added route")
    route = session.read_settings()["subagent"]["models"]["zeta"]
    assert route["provider_args"] == provider_args
    assert route["mode_args"] == {"read_only": read_only_args, "no_tools": no_tools_args}
    assert route["timeout_s"] == 120 and route["description"] == "Initial route"

    chrome_page.eval("(() => {const select = document.querySelector('[aria-label=\"Default route\"]'); "
                     "select.value = 'zeta'; select.dispatchEvent(new Event('change', {bubbles:true}));})()")
    wait_until(lambda: session.read_settings()["subagent"].get("default_model") == "zeta", what="the default route")
    wait_default_route(chrome_page, "zeta")
    chrome_page.eval("(() => {const select = document.querySelector('[aria-label=\"Default route\"]'); "
                     "select.value = ''; select.dispatchEvent(new Event('change', {bubbles:true}));})()")
    wait_until(lambda: session.read_settings()["subagent"].get("default_model") is None,
               what="the explicit-model setting")
    wait_default_route(chrome_page, "")
    chrome_page.eval("(() => {const select = document.querySelector('[aria-label=\"Default route\"]'); "
                     "select.value = 'zeta'; select.dispatchEvent(new Event('change', {bubbles:true}));})()")
    wait_until(lambda: session.read_settings()["subagent"].get("default_model") == "zeta",
               what="the restored default route")
    wait_default_route(chrome_page, "zeta")

    section_values = {
        "relay_script": r"C:\relay tools\Invoke-Agent.ps1",
        "shell": r"C:\Program Files\PowerShell\7\pwsh.exe",
        "max_depth": "3",
        "default_timeout_s": "456",
        "max_output_chars": "7890",
    }
    chrome_page.eval("document.querySelector('.subagent-settings > details.more-settings').open = true")
    for name, value in section_values.items():
        fill_section(chrome_page, name, value)
    chrome_page.eval("document.querySelector('.subagent-settings > details.more-settings > form').requestSubmit()")
    wait_until(lambda: session.read_settings()["subagent"].get("default_timeout_s") == 456,
               what="the section Advanced settings")
    saved = session.read_settings()["subagent"]
    assert saved["relay_script"] == section_values["relay_script"] and saved["shell"] == section_values["shell"]
    assert saved["max_depth"] == 3 and saved["max_output_chars"] == 7890

    settings_tab(chrome_page, "mcp")
    settings_tab(chrome_page, "subagents")
    assert chrome_page.eval("document.querySelector('[aria-label=\"Default route\"]').value") == "zeta"
    assert chrome_page.eval("document.querySelector('.subagent-settings > details.more-settings > form')"
                            ".elements.namedItem('default_timeout_s').value") == "456"

    click_route_button(chrome_page, "zeta", "Edit")
    chrome_page.wait_for(f"Boolean({ROUTE_FORM})")
    open_route_advanced(chrome_page)
    assert json.loads(chrome_page.eval(f"{ROUTE_FORM}.elements.namedItem('provider_args').value")) == provider_args
    for name, value in [("alias", "renamed"), ("model", "new/model"), ("reasoning", ""),
                        ("description", ""), ("timeout_s", "")]:
        fill_route(chrome_page, name, value)
    updated_args = ["--new", "two words", ""]
    fill_route(chrome_page, "provider_args", json.dumps(updated_args))
    fill_route(chrome_page, "read_only", '["--tools", 1]')
    open_route_advanced(chrome_page, False)
    save_route(chrome_page)
    chrome_page.wait_for(f"(() => {{const form = {ROUTE_FORM}; return form.querySelector('details').open "
                         "&& document.activeElement === form.elements.namedItem('read_only');})()")
    assert chrome_page.eval(f"{ROUTE_FORM}.elements.namedItem('alias').value") == "renamed"
    assert "renamed" not in session.read_settings()["subagent"]["models"]
    assert session.read_settings()["subagent"]["default_model"] == "zeta"

    fill_route(chrome_page, "read_only", "")
    save_route(chrome_page)
    wait_route_editor_closed(chrome_page)
    wait_until(lambda: "renamed" in session.read_settings()["subagent"]["models"], what="the renamed route")
    saved = session.read_settings()["subagent"]
    assert "zeta" not in saved["models"] and saved["default_model"] == "renamed"
    route = saved["models"]["renamed"]
    assert route["model"] == "new/model" and route["description"] is None
    assert route["reasoning"] is None and route["timeout_s"] is None
    assert route["provider_args"] == updated_args and route["mode_args"] == {"no_tools": no_tools_args}

    chrome_page.call("Page.reload")
    chrome_page.wait_for(f"document.readyState === 'complete' && view.session === {json.dumps(sid)} "
                         "&& Boolean(view.state) && Boolean(window.freehandWorkbench)")
    open_subagents(chrome_page)
    assert chrome_page.eval("document.querySelector('[aria-label=\"Default route\"]').value") == "renamed"
    assert chrome_page.eval("document.querySelector('.subagent-settings > details.more-settings > form')"
                            ".elements.namedItem('max_depth').value") == "3"
    click_route_button(chrome_page, "renamed", "Edit")
    chrome_page.wait_for(f"Boolean({ROUTE_FORM})")
    open_route_advanced(chrome_page)
    for name in ("reasoning", "description", "timeout_s", "read_only"):
        assert chrome_page.eval(f"{ROUTE_FORM}.elements.namedItem({json.dumps(name)}).value") == ""
    assert json.loads(chrome_page.eval(f"{ROUTE_FORM}.elements.namedItem('provider_args').value")) == updated_args
    assert json.loads(chrome_page.eval(f"{ROUTE_FORM}.elements.namedItem('no_tools').value")) == no_tools_args
    chrome_page.eval(f"[...{ROUTE_FORM}.querySelectorAll('button')].find(b => b.textContent === 'Cancel').click()")
    wait_route_editor_closed(chrome_page)

    click_route_button(chrome_page, "renamed", "Delete")
    click_route_button(chrome_page, "renamed", "Delete")
    wait_until(lambda: session.read_settings()["subagent"]["models"] == {}, what="route deletion")
    saved = session.read_settings()["subagent"]
    assert saved["default_model"] is None and saved["enabled"] is True
    wait_default_route(chrome_page, "")
    assert client.hub.controller(sid).agent.meta["model_calls"] == 0
    assert not chrome_page.exceptions
