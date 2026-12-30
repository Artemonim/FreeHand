"""Real Chrome workflow for persisted subagent routes and recoverable Settings drafts."""
from __future__ import annotations

import html
import json
import shlex
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from markdown_it import MarkdownIt

from browser_ui import click, key, review_screenshots
from fakes import FakeResponses, call, say
from waiting import wait_until
from freehand import session
from freehand.runtime import filelock
import test_subagent as delegation
import test_web_e2e as e2e
import test_workbench as wb
from test_web_keepalive import SessionEvents
from test_web_workbench import start

client = wb.client
chrome_page = e2e.chrome_page
relay = delegation.relay
relay_gate = delegation.relay_gate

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


def subagent_card(description):
    return ("(() => {const cards = [...document.querySelectorAll('[data-kind=tool][data-description=subagent]')]; "
            f"return cards.find(card => card.querySelector('.cmd')?.textContent === {json.dumps(description)});}})()")


def test_subagent_settings_full_workflow_arguments_recovery_and_reload(client, chrome_page):
    """A settings draft must survive validation and every saved route/default edit must survive a real reload."""
    sid = wb.create(client)
    start(chrome_page, client, sid)
    open_subagents(chrome_page)
    assert chrome_page.eval("document.querySelector('.settings-select').value") == "subagents"
    assert chrome_page.eval("document.querySelector('[aria-label=\"Default route\"]').value") == ""
    chrome_page.eval("document.querySelector('.subagent-settings > details.more-settings').open = true")
    for name, value in (("max_output_chars", "1000000"), ("audit_timeout_s", "30")):
        assert chrome_page.eval("document.querySelector('.subagent-settings > details.more-settings > form')"
                                f".elements.namedItem({json.dumps(name)}).value") == value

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
        "audit_timeout_s": "45",
        "max_output_chars": "7890",
        "max_parallel": "4",
        "audit": "git",
    }
    chrome_page.eval("document.querySelector('.subagent-settings > details.more-settings').open = true")
    for name, value in section_values.items():
        fill_section(chrome_page, name, value)
    chrome_page.eval("document.querySelector('.subagent-settings > details.more-settings > form').requestSubmit()")
    wait_until(lambda: session.read_settings()["subagent"].get("default_timeout_s") == 456,
               what="the section Advanced settings")
    wait_until(lambda: session.read_settings()["subagent"].get("audit_timeout_s") == 45,
               what="the custom audit timeout")
    saved = session.read_settings()["subagent"]
    assert saved["relay_script"] == section_values["relay_script"] and saved["shell"] == section_values["shell"]
    assert saved["max_depth"] == 3 and saved["max_output_chars"] == 7890
    assert saved["audit_timeout_s"] == 45
    assert saved["max_parallel"] == 4 and type(saved["max_parallel"]) is int and saved["audit"] == "git"

    form = "document.querySelector('.subagent-settings > details.more-settings > form')"
    for invalid in ("0", "17"):
        fill_section(chrome_page, "max_parallel", invalid)
        assert chrome_page.eval(f"{form}.checkValidity()") is False
        chrome_page.eval(f"{form}.requestSubmit()")
        assert session.read_settings()["subagent"]["max_parallel"] == 4
    fill_section(chrome_page, "max_parallel", "4")
    chrome_page.eval("document.getElementById('toasts').replaceChildren()")
    chrome_page.eval(f"(() => {{const select = {form}.elements.namedItem('audit'); "
                     "select.add(new Option('Invalid fixture', 'invalid')); select.value = 'invalid';})()")
    chrome_page.eval(f"{form}.requestSubmit()")
    chrome_page.wait_for("Boolean(document.querySelector('#toasts .toast')) && "
                         f"!{form}.closest('.subagent-settings').disabled")
    assert session.read_settings()["subagent"]["audit"] == "git"
    assert chrome_page.eval(f"{form}.elements.namedItem('audit').value") == "invalid"
    fill_section(chrome_page, "audit", "git")

    settings_tab(chrome_page, "skills")
    settings_tab(chrome_page, "subagents")
    assert chrome_page.eval("document.querySelector('[aria-label=\"Default route\"]').value") == "zeta"
    assert chrome_page.eval("document.querySelector('.subagent-settings > details.more-settings > form')"
                            ".elements.namedItem('default_timeout_s').value") == "456"
    for name, value in (("max_output_chars", "7890"), ("audit_timeout_s", "45")):
        assert chrome_page.eval(f"{form}.elements.namedItem({json.dumps(name)}).value") == value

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
    assert chrome_page.eval("document.querySelector('.subagent-settings > details.more-settings > form')"
                            ".elements.namedItem('max_parallel').value") == "4"
    assert chrome_page.eval("document.querySelector('.subagent-settings > details.more-settings > form')"
                            ".elements.namedItem('audit').value") == "git"
    for name, value in (("max_output_chars", "7890"), ("audit_timeout_s", "45")):
        assert chrome_page.eval(f"{form}.elements.namedItem({json.dumps(name)}).value") == value
    saved = session.read_settings()["subagent"]
    assert saved["max_output_chars"] == 7890 and saved["audit_timeout_s"] == 45
    click_route_button(chrome_page, "renamed", "Edit")
    chrome_page.wait_for(f"Boolean({ROUTE_FORM})")
    open_route_advanced(chrome_page)
    for name in ("reasoning", "description", "timeout_s", "read_only"):
        assert chrome_page.eval(f"{ROUTE_FORM}.elements.namedItem({json.dumps(name)}).value") == ""
    assert json.loads(chrome_page.eval(f"{ROUTE_FORM}.elements.namedItem('provider_args').value")) == updated_args
    assert json.loads(chrome_page.eval(f"{ROUTE_FORM}.elements.namedItem('no_tools').value")) == no_tools_args
    # * The same route limit applies across raw and ACP provider changes.
    assert not chrome_page.eval(f"{ROUTE_FORM}.elements.namedItem('idle_timeout_s').disabled")
    chrome_page.eval(f"(() => {{const p = {ROUTE_FORM}.elements.namedItem('provider'); "
                     "p.value = 'Dsh'; p.dispatchEvent(new Event('change'));})()")
    assert not chrome_page.eval(f"{ROUTE_FORM}.elements.namedItem('idle_timeout_s').disabled")
    fill_route(chrome_page, "idle_timeout_s", "300")
    save_route(chrome_page)
    wait_route_editor_closed(chrome_page)
    click_route_button(chrome_page, "renamed", "Edit")
    chrome_page.wait_for(f"Boolean({ROUTE_FORM})")
    assert chrome_page.eval(f"{ROUTE_FORM}.elements.namedItem('idle_timeout_s').value") == "300"
    chrome_page.eval(f"(() => {{const p = {ROUTE_FORM}.elements.namedItem('provider'); "
                     "p.value = 'Pi'; p.dispatchEvent(new Event('change'));})()")
    save_route(chrome_page)
    wait_route_editor_closed(chrome_page)
    assert session.read_settings()["subagent"]["models"]["renamed"]["idle_timeout_s"] == 300
    click_route_button(chrome_page, "renamed", "Edit")
    chrome_page.wait_for(f"Boolean({ROUTE_FORM})")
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


def test_parallel_cards_out_of_order_reload_and_observed_writer(client, chrome_page, monkeypatch, relay):
    """Real relay completion order and mid-wave reload must preserve each card's identity and working state."""
    from freehand import control
    from test_subagent import _HoldGate, relay_config, traces

    gate = _HoldGate(monkeypatch)
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    srv = FakeResponses([
        [call("subagent", 1, description="Browser one", prompt="browser one", model="route",
              execution="parallel"),
         call("subagent", 2, description="Browser two", prompt="browser two", model="route",
              execution="parallel")],
        [say("parallel finished")],
        [call("subagent", 3, description="Observed writer", prompt="observed writer", model="route",
              mode="read_write")],
        [say("writer finished")],
    ])
    sid = None
    try:
        session.save_setting("model", "fake")
        session.save_setting("auth", "none")
        session.save_setting("api_base", srv.url)
        session.save_setting("subagent", relay_config(relay.script, models))
        project = client.hub.cwd
        first_cwd, second_cwd = project / "first", project / "second"
        first_cwd.mkdir()
        second_cwd.mkdir()
        srv.script[0][0]["arguments"] = json.dumps({"description": "Browser one", "prompt": "browser one",
                                                   "model": "route", "execution": "parallel",
                                                   "cwd": str(first_cwd)})
        srv.script[0][1]["arguments"] = json.dumps({"description": "Browser two", "prompt": "browser two",
                                                   "model": "route", "execution": "parallel",
                                                   "cwd": str(second_cwd)})
        sid = wb.create(client)
        controller = client.hub.controller(sid)
        seen = []
        client.events(sid, seen)
        start(chrome_page, client, sid)
        e2e._type(chrome_page, "run two children")
        e2e._press(chrome_page, "Enter", 13)
        [gate.next(), gate.next()]
        attempts = {trace["pid"]: trace for trace in traces(relay)}
        by_prompt = {trace["prompt"].rsplit("\n", 2)[-2]: pid for pid, trace in attempts.items()}
        assert set(by_prompt) == {"browser one", "browser two"}
        one, two = subagent_card("Browser one"), subagent_card("Browser two")
        selector = "[data-kind=tool][data-description=subagent]"
        chrome_page.wait_for(f"Boolean({one}) && Boolean({two}) && "
                             f"document.querySelectorAll('{selector}.running').length === 2")
        gate.release(by_prompt["browser two"])
        wait_until(lambda: any(event.get("type") == "tool_end" and event.get("call_id") == "call_subagent_2"
                               for event in seen), what="the second browser child to finish first")
        chrome_page.wait_for(f"!{two}.classList.contains('running') && {one}.classList.contains('running')")
        assert chrome_page.eval(f"{two}.querySelector('.tool-output').textContent") == "offline answer"
        assert chrome_page.eval(f"{one}.querySelector('.tool-output').textContent") == ""
        assert controller.doing["kind"] == "tool" and controller.doing["label"] == "Browser one"
        assert chrome_page.eval("document.querySelector('.turn.live > summary .shimmer').textContent") == "Browser one"
        assert not any(event.get("type") == "tool_end" and event.get("call_id") == "call_subagent_1"
                       for event in seen)

        chrome_page.call("Page.reload")
        chrome_page.wait_for(f"document.readyState === 'complete' && view.session === {json.dumps(sid)} "
                             f"&& view.state?.busy && Boolean({one}) && Boolean({two}) && "
                             f"{one}.classList.contains('running') && !{two}.classList.contains('running')",
                             timeout=20)
        assert chrome_page.eval("document.querySelector('.turn.live > summary .shimmer').textContent") == "Browser one"
        history = {entry["call_id"]: entry for entry in control.history(controller.dir) if entry.get("call_id")}
        assert history["call_subagent_1"]["active"] is True
        assert history["call_subagent_2"]["done"] is True
        gate.release(by_prompt["browser one"])
        chrome_page.wait_for("view.state && !view.state.busy && "
                             f"!{one}.classList.contains('running') && !{two}.classList.contains('running')",
                             timeout=20)
        ends = [event["call_id"] for event in seen if event.get("type") == "tool_end"]
        assert ends == ["call_subagent_2", "call_subagent_1"]
        assert gate.max_active == 2

        writable = project / "writable"
        writable.mkdir()
        wb.git(writable, "init", "-q")
        (writable / "tracked.txt").write_text("tracked", encoding="utf-8")
        wb.git(writable, "add", "tracked.txt")
        wb.git(writable, "commit", "-m", "initial")
        srv.script[2][0]["arguments"] = json.dumps({"description": "Observed writer", "prompt": "observed writer",
                                                   "model": "route", "mode": "read_write", "cwd": str(writable)})
        monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "create")
        e2e._type(chrome_page, "run the writer")
        e2e._press(chrome_page, "Enter", 13)
        writer = subagent_card("Observed writer")
        chrome_page.wait_for(f"Boolean({writer}) && !view.state.busy && !{writer}.classList.contains('running')",
                             timeout=20)
        card = next(entry for entry in control.history(controller.dir)
                    if entry.get("args", {}).get("description") == "Observed writer")
        assert card["ok"] is True and card["subagent"]["integrity"]["status"] == "observed"
        assert chrome_page.eval(f"{writer}.classList.contains('failed')") is False
        assert chrome_page.eval(f"{writer}.classList.contains('violation')") is False
        assert "observed" in chrome_page.eval(f"{writer}.querySelector('.subagent-meta').textContent")
        assert not chrome_page.exceptions, chrome_page.exceptions
    finally:
        if sid is not None and client.hub.controller(sid).busy:
            client.hub.controller(sid).agent.cancel()
        gate.close()
        srv.close()


@pytest.fixture
def delegating_model(relay):
    def configure(script):
        srv = FakeResponses(script)
        servers.append(srv)
        routes = {name: {"provider": "Pi", "model": f"test/{name}"} for name in ("review", "verify")}
        session.write_settings({**session.read_settings(), "api_base": srv.url, "model": "fake", "auth": "none",
                                "subagent": delegation.relay_config(relay.script, routes, audit="off")})
        return srv

    servers = []
    yield configure
    for srv in servers:
        srv.close()


def background_call(number=1, **args):
    return call("subagent", number, **{"description": "Review files", "prompt": "Inspect the workspace",
                                       "background": True, **args})


def read_conversation(client, path):
    status, data = client.request(path)
    assert status == 200, data
    return data


def send_and_finish(client, path, text):
    assert client.request(f"{path}/message", {"text": text}) == (200, {"result": "started"})
    controller = client.hub.controller(path.rsplit("/", 1)[1])
    controller.worker.join(timeout=20)
    assert not controller.worker.is_alive()
    data = read_conversation(client, path)
    assert data["state"]["busy"] is False
    return data


def history_jobs(data):
    return [job for event in data["history"] if event.get("name") == "subagent" for job in event["jobs"]]


def test_background_job_keeps_hub_awake_after_reply_without_a_subscriber(client, delegating_model, relay_gate):
    """A completed parent turn must not make the daemon eligible to quit while its child is running."""
    srv = delegating_model([[background_call(model="review")], [say("Parent reply")]])
    sid = wb.create(client)
    path = f"/api/sessions/{sid}"
    controller = client.hub.controller(sid)
    data = send_and_finish(client, path, "Continue the review in the background")
    child = relay_gate.next()
    job, = data["state"]["background_jobs"]
    assert job["state"] in ("queued", "running")
    assert any(entry.get("text") == "Parent reply" for entry in data["history"])
    assert filelock.session_in_use(controller.dir) and data["state"]["elsewhere"] is False
    assert not controller.listeners
    assert not client.hub.warming() and not client.hub.workbench.terminals_running()
    client.hub.active -= 60
    assert client.hub.busy() and client.hub.idle_for() == 0.0
    status, ping = client.request("/api/ping")
    assert status == 200 and ping["busy"] is True and ping["warming"] is False

    relay_gate.release(child["pid"])
    controller.agent.drain_subagents()
    data = read_conversation(client, path)
    completed, = history_jobs(data)
    assert completed["job_id"] == job["job_id"] and completed["status"] == "ok"
    assert data["state"]["background_jobs"] == []
    assert not filelock.session_in_use(controller.dir)
    assert not controller.listeners and not client.hub.busy()
    client.hub.active -= 60
    assert client.hub.idle_for() >= 60
    assert len(srv.requests) == 2


def test_http_cancel_subagent_scopes_selection_to_the_session(client, delegating_model, relay_gate):
    """The REST cancellation selects one child and leaves the batch sibling alive until a global Stop."""
    srv = delegating_model([[background_call(models=["review", "verify"])], [say("Both jobs started")]])
    path = f"/api/sessions/{wb.create(client)}"
    data = send_and_finish(client, path, "Start two independent jobs")
    relay_gate.next()
    relay_gate.next()
    review, verify = history_jobs(data)
    assert [review["route"], verify["route"]] == ["review", "verify"]
    chosen = {"job_id": review["job_id"]}

    other = f"/api/sessions/{wb.create(client)}"
    assert client.request(f"{other}/cancel-subagent", chosen)[0] == 404
    assert client.request(f"{path}/cancel-subagent", {"job_id": review["batch_id"]})[0] == 400
    active = read_conversation(client, path)["state"]["background_jobs"]
    assert {job["job_id"] for job in active} == {review["job_id"], verify["job_id"]}

    for _ in range(2):
        assert client.request(f"{path}/cancel-subagent", chosen) == (200, {"ok": True, **chosen})
    data = read_conversation(client, path)
    remaining, = data["state"]["background_jobs"]
    assert remaining["job_id"] == verify["job_id"]
    assert {job["job_id"]: job["status"] for job in history_jobs(data)} == {
        review["job_id"]: "cancelled", verify["job_id"]: "running",
    }
    assert client.request(f"{path}/interrupt", {"target": "turn"}) == (200, {"ok": True})
    data = read_conversation(client, path)
    assert data["state"]["background_jobs"] == []
    assert {job["job_id"]: job["status"] for job in history_jobs(data)} == {
        review["job_id"]: "cancelled", verify["job_id"]: "cancelled",
    }
    assert len(srv.requests) == 2


@pytest.mark.parametrize("shell_stop", [{}, {"target": "shell"}], ids=["legacy", "shell"])
def test_http_interrupt_keeps_shell_and_turn_cancellation_separate(
        client, delegating_model, relay_gate, shell_stop):
    """Stopping a user command leaves the model wait and its child intact, and stopping the turn leaves the shell."""
    srv = delegating_model([[
        background_call(model="review"),
        call("subagent_jobs", 2, action="wait"),
    ]])
    sid = wb.create(client)
    path = f"/api/sessions/{sid}"
    controller = client.hub.controller(sid)
    events = SessionEvents(controller)
    assert client.request(f"{path}/message", {"text": "Wait for my background review"})[0] == 200
    child = relay_gate.next()
    events.wait("tool_start", predicate=lambda event: event["name"] == "subagent_jobs")
    port = relay_gate.listener.getsockname()[1]
    script = ("import json, os, socket\n"
              f"with socket.create_connection(('127.0.0.1', {port}), timeout=20) as ready:\n"
              "    ready.sendall((json.dumps({'pid': os.getpid()}) + '\\n').encode())\n"
              "    if ready.recv(16):\n"
              "        print('command completed', end='')\n")
    command = f"{shlex.quote(Path(sys.executable).as_posix())} -c {shlex.quote(script)}"

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(client.request, f"{path}/shell", {"command": command, "share": False})
        relay_gate.next()
        assert client.request(f"{path}/interrupt", shell_stop) == (200, {"ok": True})
        status, stopped = first.result(timeout=20)
        assert status == 200 and stopped["rc"] != 0 and "command completed" not in stopped["output"]
        assert client.request(f"{path}/interrupt", {"target": "shell"}) == (200, {"ok": True})
        assert client.request(f"{path}/interrupt", {"target": "all"})[0] == 400
        state = read_conversation(client, path)["state"]
        job, = state["background_jobs"]
        assert state["busy"] and job["state"] == "running"

        second = pool.submit(client.request, f"{path}/shell", {"command": command, "share": False})
        shell = relay_gate.next()
        assert shell["pid"] != child["pid"]
        assert client.request(f"{path}/interrupt", {"target": "turn"}) == (200, {"ok": True})
        events.wait("turn_end", predicate=lambda event: event["status"] == "interrupted")
        relay_gate.release(shell["pid"])
        status, finished = second.result(timeout=20)
        assert status == 200 and finished["rc"] == 0 and finished["output"] == "command completed"

    data = read_conversation(client, path)
    assert data["state"]["busy"] is False and data["state"]["background_jobs"] == []
    cancelled, = history_jobs(data)
    assert cancelled["job_id"] == job["job_id"] and cancelled["status"] == "cancelled"
    assert len(srv.requests) == 1


def test_web_branch_and_rewind_keep_background_delivery_with_the_launching_turn(
        client, delegating_model, relay_gate):
    """A branch cannot claim the source's live jobs, and rewinding forgets only jobs from removed turns."""
    first, second = "Keep this turn", "Remove this turn"
    srv = delegating_model([
        [background_call(model="review")], [say("First reply")],
        [background_call(2, model="verify")], [say("Second reply")],
        [say("Branch follow-up")], [say("Source follow-up")],
    ])
    sid = wb.create(client)
    path = f"/api/sessions/{sid}"
    send_and_finish(client, path, first)
    first_child = relay_gate.next()
    data = send_and_finish(client, path, second)
    second_child = relay_gate.next()
    kept, dropped = history_jobs(data)
    assert {job["job_id"] for job in data["state"]["background_jobs"]} == {kept["job_id"], dropped["job_id"]}
    rewind = {"n": 1, "what": "conversation"}
    assert client.request(f"{path}/rewind", rewind)[0] == 409

    status, branch = client.request(f"{path}/branch", {"n": 1})
    assert status == 200, branch
    fork_path = f"/api/sessions/{branch['id']}"
    fork = read_conversation(client, fork_path)
    assert fork["state"]["background_jobs"] == []
    assert [(job["job_id"], job["status"]) for job in history_jobs(fork)] == [
        (kept["job_id"], "detached"), (dropped["job_id"], "detached"),
    ]
    assert client.request(f"{fork_path}/cancel-subagent", {"job_id": kept["job_id"]})[0] == 404

    relay_gate.release(second_child["pid"])
    relay_gate.release(first_child["pid"])
    client.hub.controller(sid).agent.drain_subagents()
    assert len(srv.requests) == 4
    assert all(job["status"] == "ok" for job in history_jobs(read_conversation(client, path)))
    assert all(job["status"] == "detached" for job in history_jobs(read_conversation(client, fork_path)))
    status, rewound = client.request(f"{path}/rewind", rewind)
    assert status == 200 and rewound["text"] == second and rewound["conversation"] is True
    assert [job["job_id"] for job in history_jobs(rewound)] == [kept["job_id"]]

    send_and_finish(client, fork_path, "Continue the branch")
    assert delegation.job_notices(srv.requests[4]) == []
    send_and_finish(client, path, "Collect the retained result")
    notice, = delegation.job_notices(srv.requests[5])
    assert notice["job_id"] == kept["job_id"] and notice["status"] == "ok"


def open_job_events(client, path, after):
    req = urllib.request.Request(f"{client.base}{path}/events?jobs_after={after}",
                                 headers={"Authorization": f"Bearer {client.hub.token}"})
    return urllib.request.urlopen(req, timeout=5)


def sse_data(stream):
    return (json.loads(line[6:]) for line in stream if line.startswith(b"data: "))


def test_background_fanout_pairs_live_and_late_results_in_history_and_exports(
        client, delegating_model, relay_gate, monkeypatch):
    """A fresh history/SSE connection must preserve both children and exports must escape their late results."""
    tag = '<em data-status="fixture">Child result</em>'
    fence = "````"
    monkeypatch.setenv("FREEHAND_TEST_STUB_ANSWER", f"\x1b[31m{tag}\n{fence}\n\x1b[0m")

    def inspect_jobs(request):
        ids = [result["job_id"] for result in delegation.job_notices(request)]
        return [call("subagent_jobs", 2, action="status", job_ids=ids)]

    delegating_model([[background_call(models=["review", "review"])], [say("Both jobs started")],
                      inspect_jobs, [say("Reviewed both results")]])
    sid = wb.create(client)
    path = f"/api/sessions/{sid}"
    controller = client.hub.controller(sid)
    before_launch = read_conversation(client, path)["job_seq"]
    send_and_finish(client, path, "Review twice with the same route")
    first, second = relay_gate.next(), relay_gate.next()
    current = read_conversation(client, path)
    parent, = [entry for entry in current["history"] if entry.get("name") == "subagent"]
    jobs = parent["jobs"]
    ids = {job["job_id"] for job in jobs}
    assert len(ids) == 2 and [job["route"] for job in jobs] == ["review", "review"]
    assert all(job["parent_call_id"] == parent["call_id"] and job["state"] == "running" for job in jobs)

    with open_job_events(client, path, before_launch) as stream:
        hello = next(sse_data(stream))
        assert hello["type"] == "hello" and hello["jobs_resync"] is True

    with open_job_events(client, path, current["job_seq"]) as stream:
        events = sse_data(stream)
        assert next(events)["type"] == "hello"
        relay_gate.release(first["pid"])
        done = next(event for event in events if event["type"] == "subagent_job" and event["state"] == "terminal")
        assert done["job_id"] in ids and done["status"] == "ok"

    mid = read_conversation(client, path)
    mid_jobs = {job["job_id"]: job for job in history_jobs(mid)}
    assert mid_jobs.pop(done["job_id"])["state"] == "terminal"
    running, = mid_jobs.values()
    assert running["state"] == "running"
    relay_gate.release(second["pid"])
    controller.agent.drain_subagents()

    with open_job_events(client, path, mid["job_seq"]) as stream:
        hello = next(sse_data(stream))
        assert hello["type"] == "hello" and hello["jobs_resync"] is False
        late, = hello["jobs"]
        assert (late["job_id"], late["state"], late["status"]) == (running["job_id"], "terminal", "ok")
        assert late["revision"] > running["revision"] and late["parent_turn"] == parent["parent_turn"]

    saved = send_and_finish(client, path, "Inspect the two outcomes")
    assert [(job["job_id"], job["status"]) for job in history_jobs(saved)] == [
        (job["job_id"], "ok") for job in jobs
    ]
    receipt, = [entry for entry in saved["history"] if entry.get("name") == "subagent_jobs"]
    assert receipt["action"] == "status" and receipt["status"] == "ok"
    assert all(job_id in receipt["output"] for job_id in ids)

    headers, raw = client.raw(f"{path}/export")
    exported = raw.decode("utf-8")
    assert headers["Content-Security-Policy"] == "sandbox"
    assert tag not in exported and exported.count(html.escape(tag)) == 2 and "\x1b" not in exported
    _, raw = client.raw(f"{path}/export?format=md")
    blocks = [token.content for token in MarkdownIt().parse(raw.decode("utf-8")) if token.type == "fence"]
    child_blocks = [block for block in blocks if tag in block]
    assert len(child_blocks) == 2 and all(fence in block and "\x1b" not in block for block in child_blocks)
    assert all(any(job_id in block for block in child_blocks) for job_id in ids)


def test_chrome_background_fanout_restores_and_stops_one_of_two_identical_routes(
        client, chrome_page, delegating_model, relay, relay_gate, monkeypatch):
    """Repeated routes must retain independent cards and controls across a reply and page reload."""
    child_result = '<em data-relay-fixture>Workspace reviewed</em>'
    monkeypatch.setenv("FREEHAND_TEST_STUB_ANSWER", child_result)
    prompt = "Check the files for gaps"
    parent_reply = "The reviews are running in the background."
    next_reply = "The remaining review is still running."
    routes = ["review", "review", "verify"]
    srv = delegating_model([
        [background_call(models=routes, prompt=prompt, timeout_s=120)], [say(parent_reply)],
        [call("subagent_jobs", 2, action="status")], [say(next_reply)],
    ])
    sid = wb.create(client)
    page = chrome_page
    cards = ".step.subagent[data-job-id]"
    chip = "document.querySelector('#background-jobs')"
    log = "document.querySelector('#log').innerText"

    def card_selector(job_id):
        return f"{cards}[data-job-id={json.dumps(job_id)}]"

    def state(job_id):
        return f"document.querySelector({json.dumps(card_selector(job_id))})?.dataset.state"

    start(page, client, sid)
    e2e._type(page, "Run a review twice and a verification once")
    key(page, "Enter")
    ready = {relay_gate.next()["pid"] for _ in routes}
    processes = {Path(attempt["prompt_file"]).parent.name: attempt["pid"] for attempt in delegation.traces(relay)}
    assert set(processes.values()) == ready
    page.wait_for(f"document.querySelectorAll('{cards}[data-state=running]').length === 3 && !view.state.busy && "
                  f"{log}.includes({json.dumps(parent_reply)})")
    jobs = page.eval(f"[...document.querySelectorAll('{cards}')].map(card => "
                     "[card.dataset.jobId, card.querySelector('.badge.model').textContent, "
                     "Boolean(card.querySelector('.badge.background'))])")
    assert [route for _, route, _ in jobs] == routes
    assert all(background for _, _, background in jobs)
    stopped, retained, completed = [job_id for job_id, _, _ in jobs]
    assert {stopped, retained, completed} == set(processes) and len(processes) == 3
    assert page.eval(f"{chip}?.checkVisibility() && Number({chip}.lastChild.textContent)") == 3
    assert page.eval(f"[...document.querySelectorAll('{cards} .prompt pre')].map(node => node.textContent)") == [prompt]

    relay_gate.release(processes[completed])
    mid_batch = f"{state(completed)} === 'ok' && {state(stopped)} === 'running' && {state(retained)} === 'running'"
    page.wait_for(f"{mid_batch} && Number({chip}?.lastChild.textContent) === 2")
    output = json.dumps(f"{card_selector(completed)} .tool-output")
    assert page.eval(f"document.querySelector({output}).textContent") == child_result
    assert not page.eval(f"Boolean(document.querySelector('{cards} [data-relay-fixture]'))")
    assert len(srv.requests) == 2

    before_reload = page.eval("performance.timeOrigin")
    page.call("Page.reload")
    page.wait_for(f"performance.timeOrigin !== {before_reload} && {mid_batch} && !view.state.busy && "
                  f"Number({chip}?.lastChild.textContent) === 2")
    assert page.eval(f"document.querySelectorAll('{cards}').length") == 3
    assert page.eval(f"document.querySelector({output}).textContent") == child_result

    click(page, "#background-jobs")
    items = ".job-menu [role=menuitem]"
    labels = page.eval(f"[...document.querySelectorAll('{items}')].map(item => item.textContent)")
    assert len(labels) == 2 and all(completed[-8:] not in label for label in labels)
    row = next(i for i, label in enumerate(labels, 1) if stopped[-8:] in label)
    assert any(retained[-8:] in label for label in labels)
    click(page, f"{items}:nth-child({row})")
    target = f"{card_selector(stopped)} .cancel-job"
    page.wait_for(f"document.querySelector({json.dumps(target)})?.checkVisibility()")
    review_screenshots(page, "subagent-fanout")
    stopped_pids = [processes[stopped]]
    with delegation.process_handles(stopped_pids) as handles:
        click(page, target)
        page.wait_for(f"{state(stopped)} === 'cancelled' && {state(retained)} === 'running' && "
                      f"{state(completed)} === 'ok' && Number({chip}?.lastChild.textContent) === 1")
        delegation.assert_processes_stopped(stopped_pids, handles)

    click(page, "#new")
    page.wait_for(f"!view.session && !{chip} && !document.querySelector('{cards}')")
    click(page, f"#sessions .row[data-session={json.dumps(sid)}]")
    page.wait_for(f"{state(stopped)} === 'cancelled' && {state(retained)} === 'running' && {state(completed)} === 'ok'")
    assert len(srv.requests) == 2
    e2e._type(page, "Check the remaining review")
    key(page, "Enter")
    receipt = "document.querySelector('.step.subagent-jobs .tool-output')"
    page.wait_for(f"{receipt}?.textContent.includes({json.dumps(retained)}) && !view.state.busy && "
                  f"{log}.includes({json.dumps(next_reply)})")
    assert page.eval(state(retained)) == "running"
    relay_gate.release(processes[retained])
    page.wait_for(f"{state(retained)} === 'ok' && !{chip}")
    assert page.eval(f"document.querySelectorAll('{cards}').length") == 3
    assert not page.exceptions and not page.console_errors


def test_chrome_foreground_models_displays_each_route_of_one_tool_call(
        client, chrome_page, delegating_model, relay, relay_gate):
    """A blocking models call must render the faster child while it still waits for another."""
    routes = ["review", "verify"]
    prompt = "Inspect the same input using both routes"
    reply = "Both routes completed the review."
    delegating_model([
        [call("subagent", 1, description="Compare the routes", prompt=prompt, models=routes, timeout_s=120)],
        [say(reply)],
    ])
    sid = wb.create(client)
    page = chrome_page
    cards = ".step.subagent[data-job-id]"
    log = "document.querySelector('#log').innerText"
    start(page, client, sid)
    e2e._type(page, "Compare two routes before replying")
    key(page, "Enter")
    ready = {relay_gate.next()["pid"] for _ in routes}
    processes = {attempt["model"]: attempt["pid"] for attempt in delegation.traces(relay)}
    assert set(processes.values()) == ready
    page.wait_for(f"document.querySelectorAll('{cards}[data-state=running]').length === 2")
    summaries = (f"[...document.querySelectorAll('{cards}')].map(card => "
                 "[card.querySelector('.badge.model').textContent, card.dataset.state])")
    assert page.eval(summaries) == [[route, "running"] for route in routes]
    relay_gate.release(processes["test/verify"])
    page.wait_for(f"document.querySelectorAll('{cards}[data-state=ok]').length === 1 && view.state.busy")
    assert page.eval(summaries) == [["review", "running"], ["verify", "ok"]]
    assert reply not in page.eval(log)
    assert not page.eval(f"Boolean(document.querySelector('#background-jobs, {cards} .badge.background'))")
    assert page.eval(f"[...document.querySelectorAll('{cards} .prompt pre')].map(node => node.textContent)") == [prompt]
    relay_gate.release(processes["test/review"])
    page.wait_for(f"document.querySelectorAll('{cards}[data-state=ok]').length === 2 && !view.state.busy && "
                  f"{log}.includes({json.dumps(reply)})")
    assert not page.exceptions and not page.console_errors


def test_subagent_role_fields_api_round_trip_partial_edit_clear_and_validation(client):
    """API storage must keep role fields across partial edits, clear them and reject invalid Unicode."""
    endpoint = "/api/settings/subagent"
    route = {
        "provider": "Pi",
        "model": "pi/model",
        "description": "Role route",
        "prompt_file": "skills/lead/SKILL.md",
        "prompt_files": ["skills/checks.md", "~/team.md"],
        "system_prompt": "First line\nSecond line",
        "allow_delegation": True,
    }
    status, response = client.request(endpoint, {"action": "add", "alias": "role", "route": route})
    assert status == 200, response
    saved = session.read_settings()["subagent"]["models"]["role"]
    for field in ("prompt_file", "prompt_files", "system_prompt", "allow_delegation"):
        assert saved[field] == route[field] and response["subagent"]["models"]["role"][field] == route[field]
    status, response = client.request(endpoint, {
        "action": "edit", "alias": "role", "previous_alias": "role",
        "route": {"description": "Changed description"},
    })
    assert status == 200, response
    saved = session.read_settings()["subagent"]["models"]["role"]
    assert saved["description"] == "Changed description"
    for field in ("prompt_file", "prompt_files", "system_prompt", "allow_delegation"):
        assert saved[field] == route[field] and response["subagent"]["models"]["role"][field] == route[field]
    cleared = {"prompt_file": None, "prompt_files": None, "system_prompt": None, "allow_delegation": False}
    status, response = client.request(endpoint, {
        "action": "edit", "alias": "role", "previous_alias": "role", "route": cleared,
    })
    assert status == 200, response
    saved = session.read_settings()["subagent"]["models"]["role"]
    for field, value in cleared.items():
        assert saved[field] == value and response["subagent"]["models"]["role"][field] == value
    invalid = [
        {"prompt_file": 42}, {"prompt_file": " "}, {"prompt_file": "x" * 1025},
        {"prompt_file": "bad\x00path"}, {"prompt_file": "\ud800"},
        {"prompt_files": "one.md"}, {"prompt_files": ["ok.md", 1]}, {"prompt_files": ["ok.md", " "]},
        {"prompt_files": ["ok.md", "x" * 1025]}, {"prompt_files": ["ok.md", "\ud800"]},
        {"system_prompt": 3}, {"system_prompt": "   "}, {"system_prompt": "bad\x00text"},
        {"system_prompt": "\ud800"},
        {"allow_delegation": "true"}, {"allow_delegation": 1}, {"allow_delegation": None},
    ]
    path = session.settings_path()
    before = path.read_bytes()
    for fields in invalid:
        status, response = client.request(endpoint, {
            "action": "edit", "alias": "role", "previous_alias": "role", "route": fields,
        })
        assert status == 400 and response.get("error"), (fields, response)
        assert path.read_bytes() == before
        if "ud800" in json.dumps(fields):
            assert "ud800" not in response["error"].casefold()


def test_subagent_settings_round_trip_policy_fields(tmp_path):
    """Backend settings preserve explicit null, [], non-empty lists and omit fields on legacy routes."""
    session.write_settings({"subagent": {"enabled": True}})
    route = {"provider": "Pi", "model": "pi/model", "allowed_models": None,
             "deny_providers": [], "allowed_tools": ["read_file", "shell"]}
    saved = session.save_subagent_settings({"action": "add", "alias": "role", "route": route})
    view = saved["models"]["role"]
    assert view["allowed_models"] is None
    assert view["deny_providers"] == []
    assert view["allowed_tools"] == ["read_file", "shell"]
    edited = session.save_subagent_settings({
        "action": "edit", "alias": "role", "previous_alias": "role",
        "route": {"description": "Changed"},
    })
    assert edited["models"]["role"]["allowed_models"] is None
    assert edited["models"]["role"]["deny_providers"] == []
    assert edited["models"]["role"]["allowed_tools"] == ["read_file", "shell"]
    cleared = session.save_subagent_settings({
        "action": "edit", "alias": "role", "previous_alias": "role",
        "route": {"allowed_models": None, "deny_providers": None, "allowed_tools": None},
    })
    for field in ("allowed_models", "deny_providers", "allowed_tools"):
        assert field in cleared["models"]["role"] and cleared["models"]["role"][field] is None
    session.save_subagent_settings({"action": "add", "alias": "legacy",
                                    "route": {"provider": "Pi", "model": "pi/old"}})
    legacy = session.subagent_settings(session.read_settings()["subagent"])["models"]["legacy"]
    assert not {"allowed_models", "deny_providers", "allowed_tools"} & set(legacy)
    path = session.settings_path()
    before = path.read_bytes()
    with pytest.raises(ValueError) as caught:
        session.save_subagent_settings({
            "action": "edit", "alias": "role", "previous_alias": "role",
            "route": {"allowed_tools": [" "]},
        })
    assert "subagent.models.role.allowed_tools" in str(caught.value)
    assert path.read_bytes() == before


def test_subagent_settings_api_policy_round_trip_and_invalid_400(client):
    """The Web Settings API round-trips policy fields and rejects invalid values without touching config bytes."""
    endpoint = "/api/settings/subagent"
    route = {"provider": "Pi", "model": "pi/model", "allowed_models": ["a", "b"],
             "deny_providers": ["openai"], "allowed_tools": []}
    status, response = client.request(endpoint, {"action": "add", "alias": "role", "route": route})
    assert status == 200, response
    stored = session.read_settings()["subagent"]["models"]["role"]
    assert stored["allowed_models"] == ["a", "b"] and stored["deny_providers"] == ["openai"]
    assert stored["allowed_tools"] == []
    status, response = client.request(endpoint, {"action": "edit", "alias": "role",
                                                 "previous_alias": "role",
                                                 "route": {"allowed_models": None}})
    assert status == 200, response
    stored = session.read_settings()["subagent"]["models"]["role"]
    assert stored["allowed_models"] is None and stored["deny_providers"] == ["openai"]
    assert stored["allowed_tools"] == []
    path = session.settings_path()
    before = path.read_bytes()
    for bad in ({"allowed_models": "x"}, {"deny_providers": [1]}, {"allowed_tools": [""]},
                {"allowed_tools": ["a\nb"]}):
        status, response = client.request(endpoint, {"action": "edit", "alias": "role",
                                                     "previous_alias": "role", "route": bad})
        assert status == 400 and response.get("error"), (bad, response)
        assert path.read_bytes() == before


def test_chrome_role_route_editor_saves_reloads_partial_edits_clears_and_validates(client, chrome_page):
    """The Advanced editor must round-trip role fields, preserve them on other edits, clear and validate them."""
    sid = wb.create(client)
    start(chrome_page, client, sid)
    open_subagents(chrome_page)
    chrome_page.eval("document.querySelector('.subagent-settings [role=switch]').click()")
    wait_until(lambda: session.read_settings().get("subagent", {}).get("enabled") is True,
               what="subagent enablement")
    chrome_page.wait_for("document.querySelector('.subagent-settings [role=switch]').getAttribute('aria-checked') "
                         "=== 'true'")
    click_panel_button(chrome_page, "Add route")
    chrome_page.wait_for(f"Boolean({ROUTE_FORM})")
    for name, value in [("alias", "role"), ("model", "role/model")]:
        fill_route(chrome_page, name, value)
    chrome_page.eval(f"{ROUTE_FORM}.elements.namedItem('provider').value = 'Pi'")
    open_route_advanced(chrome_page)
    prompt_file = "skills/review/SKILL.md"
    prompt_files = ["skills/checks.md", "~/team.md"]
    encoded_files = json.dumps(prompt_files, separators=(",", ":"))
    system_prompt = "First line\nSecond line"
    fill_route(chrome_page, "prompt_file", prompt_file)
    fill_route(chrome_page, "prompt_files", encoded_files)
    fill_route(chrome_page, "system_prompt", system_prompt)
    chrome_page.eval(f"{ROUTE_FORM}.elements.namedItem('allow_delegation').click()")
    assert chrome_page.eval(
        f"{ROUTE_FORM}.elements.namedItem('allow_delegation').getAttribute('aria-checked')") == "true"
    save_route(chrome_page)
    wait_route_editor_closed(chrome_page)
    wait_until(lambda: "role" in session.read_settings()["subagent"]["models"], what="the role route")
    saved = session.read_settings()["subagent"]["models"]["role"]
    assert saved["prompt_file"] == prompt_file and saved["prompt_files"] == prompt_files
    assert saved["system_prompt"] == system_prompt and saved["allow_delegation"] is True

    chrome_page.call("Page.reload")
    chrome_page.wait_for(f"document.readyState === 'complete' && view.session === {json.dumps(sid)} "
                         "&& Boolean(view.state) && Boolean(window.freehandWorkbench)")
    open_subagents(chrome_page)
    click_route_button(chrome_page, "role", "Edit")
    chrome_page.wait_for(f"Boolean({ROUTE_FORM})")
    open_route_advanced(chrome_page)
    assert chrome_page.eval(f"{ROUTE_FORM}.elements.namedItem('prompt_file').value") == prompt_file
    assert json.loads(chrome_page.eval(f"{ROUTE_FORM}.elements.namedItem('prompt_files').value")) == prompt_files
    assert chrome_page.eval(f"{ROUTE_FORM}.elements.namedItem('system_prompt').value") == system_prompt
    assert chrome_page.eval(
        f"{ROUTE_FORM}.elements.namedItem('allow_delegation').getAttribute('aria-checked')") == "true"

    fill_route(chrome_page, "description", "Updated description")
    save_route(chrome_page)
    wait_route_editor_closed(chrome_page)
    wait_until(lambda: session.read_settings()["subagent"]["models"]["role"].get("description")
               == "Updated description", what="the partial route edit")
    saved = session.read_settings()["subagent"]["models"]["role"]
    assert saved["prompt_file"] == prompt_file and saved["prompt_files"] == prompt_files
    assert saved["system_prompt"] == system_prompt and saved["allow_delegation"] is True

    click_route_button(chrome_page, "role", "Edit")
    chrome_page.wait_for(f"Boolean({ROUTE_FORM})")
    open_route_advanced(chrome_page)
    before = session.read_settings()["subagent"]["models"]["role"]
    for name, bad, restore in [
        ("prompt_files", "not-json", encoded_files),
        ("prompt_files", '["ok.md", " "]', encoded_files),
        ("prompt_file", " ", prompt_file),
        ("system_prompt", " ", system_prompt),
    ]:
        chrome_page.eval("document.getElementById('toasts').replaceChildren()")
        fill_route(chrome_page, name, bad)
        save_route(chrome_page)
        chrome_page.wait_for("Boolean(document.querySelector('#toasts .toast')?.textContent.trim())")
        assert chrome_page.eval(f"Boolean({ROUTE_FORM})")
        assert session.read_settings()["subagent"]["models"]["role"] == before
        fill_route(chrome_page, name, restore)

    fill_route(chrome_page, "prompt_file", "")
    fill_route(chrome_page, "prompt_files", "")
    fill_route(chrome_page, "system_prompt", "")
    chrome_page.eval(f"{ROUTE_FORM}.elements.namedItem('allow_delegation').click()")
    assert chrome_page.eval(
        f"{ROUTE_FORM}.elements.namedItem('allow_delegation').getAttribute('aria-checked')") == "false"
    save_route(chrome_page)
    wait_route_editor_closed(chrome_page)
    wait_until(lambda: session.read_settings()["subagent"]["models"]["role"].get("allow_delegation") is False
               and session.read_settings()["subagent"]["models"]["role"].get("prompt_file") is None,
               what="the cleared role fields")
    saved = session.read_settings()["subagent"]["models"]["role"]
    assert saved["prompt_file"] is None and saved["prompt_files"] is None and saved["system_prompt"] is None
    assert saved["allow_delegation"] is False

    chrome_page.call("Page.reload")
    chrome_page.wait_for(f"document.readyState === 'complete' && view.session === {json.dumps(sid)} "
                         "&& Boolean(view.state) && Boolean(window.freehandWorkbench)")
    open_subagents(chrome_page)
    click_route_button(chrome_page, "role", "Edit")
    chrome_page.wait_for(f"Boolean({ROUTE_FORM})")
    open_route_advanced(chrome_page)
    for name in ("prompt_file", "prompt_files", "system_prompt"):
        assert chrome_page.eval(f"{ROUTE_FORM}.elements.namedItem({json.dumps(name)}).value") == ""
    assert chrome_page.eval(
        f"{ROUTE_FORM}.elements.namedItem('allow_delegation').getAttribute('aria-checked')") == "false"
    assert not chrome_page.exceptions


def test_auto_background_setting_roundtrip_and_route_idle_all_providers(client, chrome_page):
    """The UI toggle saves and survives reload, and every provider exposes the route idle timeout field."""
    sid = wb.create(client)
    start(chrome_page, client, sid)
    open_subagents(chrome_page)
    auto = "document.querySelector('.subagent-settings [name=auto_background]')"
    assert chrome_page.eval(f"{auto}.getAttribute('aria-checked')") == "true"
    chrome_page.eval(f"{auto}.click()")
    wait_until(lambda: session.read_settings().get("subagent", {}).get("auto_background") is False,
               what="the auto background switch")
    chrome_page.wait_for(f"{auto}.getAttribute('aria-checked') === 'false' && "
                         "!document.querySelector('.subagent-settings').disabled")
    chrome_page.call("Page.reload")
    chrome_page.wait_for(f"document.readyState === 'complete' && view.session === {json.dumps(sid)} "
                         "&& Boolean(view.state) && Boolean(window.freehandWorkbench)")
    open_subagents(chrome_page)
    assert chrome_page.eval(f"{auto}.getAttribute('aria-checked')") == "false"

    click_panel_button(chrome_page, "Add route")
    chrome_page.wait_for(f"Boolean({ROUTE_FORM})")
    fill_route(chrome_page, "alias", "idle-route")
    fill_route(chrome_page, "model", "test/model")
    providers = ["Freehand", "Cursor", "Dsh", "Codex", "Claude", "Kimi", "Pi"]
    for provider in providers:
        chrome_page.eval(f"(() => {{const p = {ROUTE_FORM}.elements.namedItem('provider'); "
                         f"p.value = {json.dumps(provider)}; p.dispatchEvent(new Event('change'));}})()")
        assert not chrome_page.eval(f"{ROUTE_FORM}.elements.namedItem('idle_timeout_s').disabled"), provider
    fill_route(chrome_page, "idle_timeout_s", "300")
    save_route(chrome_page)
    wait_route_editor_closed(chrome_page)
    wait_until(lambda: "idle-route" in session.read_settings().get("subagent", {}).get("models", {}),
               what="the route with an idle limit")
    route = session.read_settings()["subagent"]["models"]["idle-route"]
    assert route["provider"] == "Pi" and route["idle_timeout_s"] == 300
    assert not chrome_page.exceptions
