"""Real Chrome persistence for the shared prompt-cache Settings page and backend job."""
from __future__ import annotations

import json

from freehand import session
from freehand.runtime import prompt_cache, providers
from repl_driver import wait_until
import test_web_e2e as e2e
import test_workbench as wb
from test_cache_probe import CacheTransport, VirtualClock, connection, install_transport, routes
from test_web_workbench import start

client = wb.client
chrome_page = e2e.chrome_page


def open_cache(page):
    page.eval("void openSettings('cache')")
    page.wait_for("Boolean(document.querySelector('.settings-page .pane[data-tab=cache] .prompt-cache'))")
    page.wait_for("!document.querySelector('.cache-options input')?.disabled && "
                  "Boolean(document.querySelector('.cache-route-list input[type=checkbox]'))")


def profile_row(label):
    return ("[...document.querySelectorAll('.cache-profiles tbody tr')]"
            f".find(row => row.querySelector('.cache-model small')?.textContent === {json.dumps(label)})")


def set_option(page, label, value):
    page.eval("(() => {const field = [...document.querySelectorAll('.cache-options label')]"
              f".find(row => row.querySelector('span')?.textContent === {json.dumps(label)})"
              ".querySelector('input,select');"
              f"field.value = {json.dumps(value)}; field.dispatchEvent(new Event('input', {{bubbles:true}}));}})()")


def test_probe_survives_settings_reopen_and_stop_preserves_manual_ttl(client, chrome_page):
    cid = connection(client, "priced", providers.RESPONSES, "https://api.openai.com/v1", "gpt-6.1-sol",
                     api_key_env="OPENAI_API_KEY", default=True)
    route = routes(client, cid)[0]
    clock = VirtualClock(paused=True)
    transport = CacheTransport(clock, {route["id"]: [180, 180]})
    install_transport(client, clock, transport)
    sid = wb.create(client)
    start(chrome_page, client, sid)
    open_cache(chrome_page)

    row = profile_row("priced")
    chrome_page.eval(f"{row}.querySelector('input').value = '900'; {row}.querySelector('form').requestSubmit()")
    wait_until(lambda: session.read_settings().get("prompt_cache", {}).get("profiles", {})
               .get(route["profile_key"], {}).get("manual_ttl_s") == 900,
               what="manual TTL saved from Chrome")
    chrome_page.wait_for(f"{row}.querySelector('input').value === '900'")

    checkbox = ".cache-route-list input[type=checkbox]"
    chrome_page.eval(f"document.querySelector({json.dumps(checkbox)}).click()")
    for label, value in [("Instances per model", "2"), ("Start gap (s)", "60"), ("Precision (s)", "15"),
                         ("Approximate prefix tokens", "1024"), ("Attempts per instance", "40")]:
        set_option(chrome_page, label, value)
    chrome_page.wait_for("Boolean(document.querySelector('.cache-estimate tbody tr')) && "
                         "!document.querySelector('.cache-actions .primary').disabled")
    cells = chrome_page.eval("[...document.querySelector('.cache-estimate tbody tr').cells].map(c => c.textContent)")
    attempts = int(cells[1])
    input_tokens, output_tokens = (int(value) for value in cells[2].split(" / "))
    expected = attempts * (input_tokens * 2.50 + output_tokens * 10.00) / 1_000_000
    money = chrome_page.eval("new Intl.NumberFormat(undefined, "
                             f"{{style:'currency', currency:'USD', maximumFractionDigits:6}}).format({expected})")
    assert money in cells[3]

    chrome_page.eval("document.querySelector('.cache-actions .primary').click()")
    assert clock.waiting.wait(5), "probe did not reach its first virtual wait"
    chrome_page.wait_for("document.querySelectorAll('.cache-instance').length === 2 && "
                         "!document.querySelector('.cache-actions button:nth-child(2)').disabled")
    job = client.request("/api/prompt-cache/status")[1]["job"]
    assert job["status"] == "running" and client.hub.busy()
    instance_ids = chrome_page.eval("[...document.querySelectorAll('.cache-instance')].map(x => x.dataset.instance)")
    attempts = [item["attempts"] for item in job["models"][0]["instances"]]

    chrome_page.eval("document.getElementById('dialog').close()")
    chrome_page.wait_for("!document.getElementById('dialog').open")
    clock.advance(1)
    assert client.request("/api/prompt-cache/status")[1]["job"]["id"] == job["id"]
    assert client.hub.cache_probe.busy()

    open_cache(chrome_page)
    chrome_page.wait_for("document.querySelectorAll('.cache-instance').length === 2 && "
                         "!document.querySelector('.cache-actions button:nth-child(2)').disabled")
    reopened = client.request("/api/prompt-cache/status")[1]["job"]
    assert reopened["id"] == job["id"] and reopened["status"] == "running"
    assert [item["attempts"] for item in reopened["models"][0]["instances"]] == attempts
    reopened_ids = chrome_page.eval("[...document.querySelectorAll('.cache-instance')].map(x => x.dataset.instance)")
    assert reopened_ids == instance_ids

    chrome_page.eval("document.querySelector('.cache-actions button:nth-child(2)').click()")
    wait_until(lambda: client.request("/api/prompt-cache/status")[1]["job"]["status"] == "cancelled",
               what="Chrome Stop to cancel the shared job")
    count = len(transport.records)
    clock.advance(10000)
    assert len(transport.records) == count
    stored = session.read_settings()["prompt_cache"]
    config = session.new_config(client.hub.cwd, interactive=True)
    assert prompt_cache.effective_ttl(prompt_cache.resolve_profile(stored, config)) == 900
    assert not chrome_page.exceptions
    assert not chrome_page.console_errors
