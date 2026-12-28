"""The Usage page in Settings: the total first, the days as a chart, each model's share; no model APIs."""
from __future__ import annotations

import re

import test_web_e2e as e2e
import test_workbench as wb
from browser_ui import click, review_screenshots
from test_web_workbench import start

chrome_page = e2e.chrome_page
client = wb.client

# sessions over the last weeks and two on the first of last month, three models, one with no known price
FAKE_USAGE = """(() => {
  const now = Date.now() / 1000, day = 86400, items = [];
  const plan = [[0, 'acme-gpt-6-astra', 60], [1, 'claude-opus-5-5', 12], [3, 'acme-gpt-6-astra', 80],
                [5, 'gpt-6.1-sol', 9], [9, 'claude-opus-5-5', 40], [10, 'local-model', 0], [12, 'gpt-6.1-sol', 3]];
  for (const [ago, model, cost] of plan) items.push({ id: `s${items.length}`, updated: now - ago * day, cost,
    cost_known: cost > 0, model, input: cost * 400000, output: cost * 2500 });
  // the first moment of last month: inside "the same days last month" whatever today is
  const d = new Date(), last = new Date(d.getFullYear(), d.getMonth() - 1, 1) / 1000 + 1;
  items.push({ id: 'old1', updated: last, cost: 50, cost_known: true, model: 'acme-gpt-6-astra',
               input: 1, output: 1 },
             { id: 'old2', updated: last, cost: 30, cost_known: true, model: 'claude-opus-5-5', input: 1, output: 1 });
  const real = window.fetch;
  window.fetch = (path, options) => String(path).startsWith('/api/workbench/usage')
    ? Promise.resolve(new Response(JSON.stringify({ items, note: 'Local session estimates.' })))
    : real(path, options);
})()"""


def test_usage_page_leads_with_the_total_and_shows_each_models_share(client, chrome_page):
    sid = wb.create(client)
    start(chrome_page, client, sid)
    chrome_page.set_viewport(1280, 1150)
    chrome_page.eval(FAKE_USAGE)
    chrome_page.eval("void openSettings('usage')")
    chrome_page.wait_for("Boolean(document.querySelector('dialog.settings .usage-model'))")
    # the last 7 days first, then this month and this year
    assert chrome_page.eval("[...document.querySelectorAll('.usage-head .seg button')].map(b => b.textContent)") \
        == ["7 days", "This month", "This year"]
    assert chrome_page.eval("document.querySelector('.usage-head .seg button.on').textContent") == "7 days"
    assert chrome_page.eval("document.querySelector('.usage-total .change').textContent").endswith("the 7 days before")
    # each model's share is an arc of one ring, and its row in the legend says the same
    rows = chrome_page.eval("[...document.querySelectorAll('.usage-model')].map(r => "
                            "[r.querySelector('.share').textContent, r.querySelector('.amount').textContent])")
    assert rows == [["87%", "$140.00"], ["7%", "$12.00"], ["6%", "$9.00"]]
    ring = "getComputedStyle(document.querySelector('.usage-ring .paint')).backgroundImage"
    assert chrome_page.eval(ring).startswith("conic-gradient(") and "color-mix" not in chrome_page.eval(ring)
    assert chrome_page.eval("document.querySelector('.usage-ring .middle b').textContent") == "$161.00"
    chrome_page.eval("document.querySelectorAll('.usage-model')[1].dispatchEvent(new MouseEvent('mouseenter'))")
    assert chrome_page.eval("document.querySelector('.usage-ring .middle').textContent").startswith("7%")
    assert chrome_page.eval("document.querySelectorAll('.usage-model')[1].classList.contains('on')")
    # this month against the same days of the last one
    click(chrome_page, "dialog.settings .usage-head .seg button:nth-child(2)")
    chrome_page.wait_for("document.querySelector('.usage-total .label').textContent === 'Spent this month'")
    assert chrome_page.eval("document.querySelector('.usage-total .change').textContent").endswith("last month")
    review_screenshots(chrome_page, "usage-month")
    click(chrome_page, "dialog.settings .usage-head .seg button:nth-child(3)")
    chrome_page.wait_for("document.querySelectorAll('.usage-chart .hits > div').length === 12")
    # a bar a month, January to December, as tall as what was spent then, each painted as the README's benchmark
    # bars are; no amount is shown until the pointer asks
    paints = chrome_page.eval("[...document.querySelectorAll('.usage-chart .bar')]"
                              ".map(b => getComputedStyle(b).backgroundImage)")
    assert len(set(paints)) == 1 and paints[0].count("radial-gradient(") == 2
    assert chrome_page.eval("getComputedStyle(document.querySelector('.usage-tip')).opacity") == "0"
    # the pointer on this month reads it: what was spent then, and by then all the year's spending
    x, y = chrome_page.eval("(() => {const r = document.querySelectorAll('.usage-chart .hits > div')"
                            "[new Date().getMonth()].getBoundingClientRect();"
                            " return [r.x + r.width / 2, r.bottom - 4]})()")
    chrome_page.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
    chrome_page.wait_for("document.querySelector('.usage-chart').classList.contains('reading')")
    year = chrome_page.eval("document.querySelector('.usage-total b').textContent")
    assert chrome_page.eval("document.querySelector('.usage-tip').textContent").endswith(f"{year} to date")
    review_screenshots(chrome_page, "usage-year")
    chrome_page.set_viewport(390, 760)
    assert chrome_page.eval("$('dialog').scrollWidth <= $('dialog').clientWidth")
    review_screenshots(chrome_page, "usage-narrow")
    assert not chrome_page.exceptions


FAKE_TEAM_USAGE = """(() => {
  const now = Date.now() / 1000, items = [
    { id: 'team-mixed', updated: now - 60, title: 'Mixed team', cost: 1, cost_known: true,
      model: 'gpt-6.1-sol', input: 1000, output: 100, subagents_count: 2,
      subagents_priced_count: 1, subagents_unpriced_count: 1, subagents_cost_usd: 0.1,
      subagents_cost_known: false, subagents_tokens: 170, subagents_tokens_known: true,
      root_cost_usd: 1, root_cost_known: true, root_cost_text: '$1',
      subagents_cost_text: '$0.1+', team_cost_usd: 1.1, team_cost_known: false,
      team_cost_text: '$1.1+' },
    { id: 'team-unpriced', updated: now - 120, title: 'Unpriced team', cost: 0.05, cost_known: true,
      model: 'local-model', input: 500, output: 50, subagents_count: 1,
      subagents_priced_count: 0, subagents_unpriced_count: 1, subagents_cost_usd: null,
      subagents_cost_known: false, subagents_tokens: 170, subagents_tokens_known: true,
      root_cost_usd: 0.05, root_cost_known: true, root_cost_text: '$0.05',
      subagents_cost_text: '170 tok, cost unknown', team_cost_usd: 0.05,
      team_cost_known: false, team_cost_text: '$0.05+' },
    { id: 'solo', updated: now - 180, title: 'Solo', cost: 2, cost_known: true, model: 'claude-opus-5-5',
      input: 200, output: 20, subagents_count: 0, subagents_priced_count: 0,
      subagents_unpriced_count: 0, root_cost_text: '$2', subagents_cost_text: 'cost unknown',
      team_cost_text: '$2' },
  ];
  const real = window.fetch;
  window.fetch = (path, options) => String(path).startsWith('/api/workbench/usage')
    ? Promise.resolve(new Response(JSON.stringify({ items, note: '' })))
    : real(path, options);
})()"""


def test_usage_page_lists_team_costs_by_conversation_without_double_counting(client, chrome_page):
    sid = wb.create(client)
    start(chrome_page, client, sid)
    chrome_page.set_viewport(1280, 1150)
    chrome_page.eval(FAKE_TEAM_USAGE)
    chrome_page.eval("void openSettings('usage')")
    chrome_page.wait_for("Boolean(document.querySelector('dialog.settings .usage-teams .card'))")
    assert chrome_page.eval("document.querySelector('.usage-total b').textContent") == "$3.05"
    label = chrome_page.eval("document.querySelector('.usage-total .label').textContent")
    # * The headline total names the root share and never folds the delegated team total into the money.
    assert label.startswith("Root cost · ")
    assert not any(marker in label for marker in ("$", "Team total"))
    cards = chrome_page.eval("[...document.querySelectorAll('.usage-teams .card')].map((card) => ({"
                             "title: card.querySelector('.what b').textContent,"
                             "detail: card.querySelector('.what span').textContent,"
                             "value: card.querySelector('.value').textContent }))")
    assert [card["title"] for card in cards] == ["Mixed team", "Unpriced team"]

    def amounts(text):
        return re.findall(r"\$[\d.]+[+]?", text)

    def counts(text):
        match = re.search(r"\((\d+) priced, (\d+) unpriced\)", text)
        return tuple(int(value) for value in match.groups()) if match else None

    mixed, unpriced = cards
    # * Root, delegated and team values remain separate amounts, with partial markers and job counts.
    assert amounts(mixed["detail"]) == ["$1", "$0.1+"]
    assert amounts(mixed["value"]) == ["$1.1+"]
    assert counts(mixed["detail"]) == (1, 1)
    assert "170 tok" in unpriced["detail"] and "cost unknown" in unpriced["detail"]
    assert amounts(unpriced["detail"]) == ["$0.05"]
    assert amounts(unpriced["value"]) == ["$0.05+"]
    assert counts(unpriced["detail"]) == (0, 1)
    assert not chrome_page.exceptions


def test_usage_page_opens_on_the_service_in_use_and_keeps_a_plan_apart_from_money_spent(client, chrome_page):
    sid = wb.create(client)
    start(chrome_page, client, sid)
    mine = chrome_page.eval("view.state.service")
    assert mine
    chrome_page.eval("""(() => {
      const now = Date.now() / 1000, row = (id, service, plan, cost) => ({ id, updated: now - 60, cost, plan, service,
        cost_known: true, model: 'gpt-6.1-sol', input: 1000, output: 10 });
      const items = [row('a', %r, false, 5), row('b', 'ChatGPT plan', true, 2),
                     row('c', 'gateway.example', false, 40)];
      const limits = [{ id: 'chatgpt', name: 'ChatGPT', service: 'ChatGPT plan', state: 'ok', plan: 'plus',
        source: 'Codex CLI', windows: [
          { id: 'primary', minutes: 300, used_percent: 4, resets_at: now + 9000 },
          { id: 'secondary', minutes: 10080, used_percent: 41, resets_at: now + 500000 }] }];
      const real = window.fetch, answer = (data) => Promise.resolve(new Response(JSON.stringify(data)));
      window.fetch = (path, options) => String(path).startsWith('/api/workbench/usage') ? answer({ items, note: '' })
        : String(path).startsWith('/api/workbench/limits') ? answer({ items: limits }) : real(path, options);
    })()""" % mine)
    chrome_page.eval("void openSettings('usage')")
    chrome_page.wait_for("Boolean(document.querySelector('dialog.settings .usage-filter select'))")
    picked = "document.querySelector('dialog.settings .usage-filter select')"
    assert chrome_page.eval(f"[{picked}.value, [...{picked}.options].map(o => o.textContent)]") \
        == [mine, ["All services", mine, "ChatGPT plan", "gateway.example"]]
    total = "document.querySelector('.usage-total b').textContent"
    assert chrome_page.eval(total) == "$5.00"
    assert not chrome_page.eval("Boolean(document.querySelector('.usage-limits'))")     # not this service's limits
    choose = picked + ".value = %r; " + picked + ".dispatchEvent(new Event('change'))"
    chrome_page.eval(choose % "ChatGPT plan")
    chrome_page.wait_for(f"{total} === '$2.00'")
    assert chrome_page.eval("document.querySelector('.usage-total .label').textContent") \
        == "Covered by your plan in the last 7 days, at API prices"
    assert chrome_page.eval("[...document.querySelectorAll('.usage-limit')].map(r => "
                            "[r.querySelector('.what b').textContent, r.querySelector('.left').textContent, "
                            "r.querySelector('.ring').style.getPropertyValue('--left')])") \
        == [["5h limit", "96% left", "96"], ["Weekly limit", "59% left", "59"]]
    chrome_page.eval(choose % "")
    chrome_page.wait_for(f"{total} === '$47.00'")
    assert chrome_page.eval("document.querySelector('.usage-total .label').textContent") == "Spent in the last 7 days"


def _local_ts(year, month, day, hour=12, minute=0, tz=None):
    from datetime import datetime
    return datetime(year, month, day, hour, minute, tzinfo=tz).timestamp()


def _history_call(ts, cost, inp, out, model, auth_kind="api_key", **extra):
    return {
        "kind": "model_call", "model": model, "request_model": model, "auth_kind": auth_kind,
        "input_tokens": inp, "output_tokens": out, "cost_usd": cost, **({"ts": ts} if ts is not None else {}),
        **extra,
    }


def _write_history_meta(sid, *, cost, calls, inp, out, cost_known=True, mtime=None, auth=None):
    import json
    import os

    from freehand import session
    meta_path = session.sessions_dir() / sid / ".state" / "meta.json"
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "turn": max(1, calls), "cost_usd": cost, "cost_known": cost_known, "model_calls": calls,
        "input_tokens": inp, "output_tokens": out, **({"auth": auth} if auth else {}),
    }
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    if mtime is not None:
        os.utime(meta_path, (mtime, mtime))


def _seed_history(sid, events, *, cost, calls, inp, out, cost_known=True, mtime=None, auth=None, api_base=None):
    import json

    from freehand import session
    directory = session.sessions_dir() / sid
    log = directory / "log" / "journal.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    _write_history_meta(sid, cost=cost, calls=calls, inp=inp, out=out, cost_known=cost_known, mtime=mtime, auth=auth)
    if api_base is not None:
        config_path = directory / "config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["api_base"] = api_base
        config_path.write_text(json.dumps(config), encoding="utf-8")


def _freeze_clock(page, year, month, day, hour=15):
    page.eval("""(() => {
      const RealDate = window.Date;
      const fixed = new RealDate(__Y__, __M__, __D__, __H__, 0, 0, 0).getTime();
      class FrozenDate extends RealDate {
        constructor(...args) { super(...(args.length ? args : [fixed])); }
        static now() { return fixed; }
      }
      window.Date = FrozenDate;
    })()""".replace("__Y__", str(year)).replace("__M__", str(month - 1))
              .replace("__D__", str(day)).replace("__H__", str(hour)))


def _open_real_usage(page):
    # * Keep plan-limit requests offline without touching the real usage response from the server.
    page.eval("""(() => {
      if (!window.__usageOfflineLimits) {
        window.__usageOfflineLimits = true;
        const real = window.fetch.bind(window);
        window.fetch = (path, options) => String(path).startsWith('/api/workbench/limits')
          ? Promise.resolve(new Response(JSON.stringify({ items: [] }), { status: 200 }))
          : real(path, options);
      }
    })()""")
    page.eval("void openSettings('usage')")
    page.wait_for("Boolean(document.querySelector('dialog.settings .usage-total b'))")


def _pick_usage(page, *, service="", period=0):
    import json
    page.eval("""(() => {
      const select = document.querySelector('dialog.settings .usage-filter select');
      select.value = __SERVICE__;
      select.dispatchEvent(new Event('change'));
      [...document.querySelectorAll('dialog.settings .usage-head .seg button')][__PERIOD__].click();
    })()""".replace("__SERVICE__", json.dumps(service)).replace("__PERIOD__", str(period)))


def _cents(text):
    match = re.search(r"\$([\d,]+(?:\.\d+)?)", text or "")
    return round(float(match.group(1).replace(",", "")) * 100) if match else None


def _usage_bars(page):
    raw = page.eval("""(() => {
      const slots = [...document.querySelectorAll('dialog.settings .usage-chart .hits > div')];
      return slots.map((slot) => {
        slot.dispatchEvent(new MouseEvent('mouseenter'));
        const tip = document.querySelector('dialog.settings .usage-tip');
        return [tip.firstElementChild.textContent, tip.querySelector('b').textContent,
          tip.lastElementChild.textContent];
      });
    })()""")
    return [(label, _cents(bar), _cents(to_date)) for label, bar, to_date in raw]


def _usage_overview(page):
    return page.eval("""(() => ({
      total: document.querySelector('dialog.settings .usage-total b').textContent,
      stats: [...document.querySelectorAll('dialog.settings .usage-stat b')].map((b) => b.textContent),
      incomplete: Boolean(document.querySelector('dialog.settings .usage-incomplete')),
      unpriced: Boolean(document.querySelector('dialog.settings .usage-unpriced')),
      undated: [...document.querySelectorAll('dialog.settings .usage-undated')].map((n) => n.textContent),
      models: [...document.querySelectorAll('dialog.settings .usage-model')].map((r) => ({
        model: r.title, detail: r.querySelector('.what span').textContent,
        amount: r.querySelector('.amount').textContent })),
    }))()""")


def test_usage_page_continuation_keeps_old_day_bar_and_to_date(client, chrome_page):
    sid = wb.create(client)
    t20 = _local_ts(2026, 12, 20, 12)
    t23a = _local_ts(2026, 12, 23, 10)
    t23b = _local_ts(2026, 12, 23, 14)
    t28 = _local_ts(2026, 12, 28, 12)
    mtime23 = _local_ts(2026, 12, 23, 15)
    mtime28 = _local_ts(2026, 12, 28, 14)
    events = [
        _history_call(t20, 266.79, 30, 3, "alpha-model"),
        _history_call(t23a, 40.00, 20, 2, "alpha-model"),
        _history_call(t23b, 25.61, 10, 1, "beta-model"),
    ]
    _seed_history(sid, events, cost=332.40, calls=3, inp=60, out=6, mtime=mtime23)

    start(chrome_page, client, sid)
    _freeze_clock(chrome_page, 2026, 12, 28)
    _open_real_usage(chrome_page)
    _pick_usage(chrome_page, service="", period=1)

    before_updated = wb.get(client, "usage")[1]
    before_updated = next(r["updated"] for r in before_updated["items"] if r["id"] == sid)
    bars = _usage_bars(chrome_page)
    assert len(bars) == 28
    assert bars[19][1:] == (26679, 26679)
    assert bars[22][1:] == (6561, 33240)
    expected_label = chrome_page.eval(
        "new Date(2026, 11, 23).toLocaleDateString(undefined, { month: 'short', day: 'numeric' })")
    assert bars[22][0] == expected_label
    overview = _usage_overview(chrome_page)
    assert overview["total"] == "$332.40"
    assert overview["stats"][0] == "1" and overview["stats"][2] == "60" and overview["stats"][3] == "6"

    # * Continue the very same chat on Dec 28: append to journal and change meta counters and mtime.
    import json

    from freehand import session
    extra = _history_call(t28, 25.32, 50, 5, "gamma-model")
    with (session.sessions_dir() / sid / "log" / "journal.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(extra) + "\n")
    _write_history_meta(sid, cost=357.72, calls=4, inp=110, out=11, mtime=mtime28)
    rows = wb.get(client, "usage")[1]["items"]
    row = next(r for r in rows if r["id"] == sid)
    assert row["updated"] > before_updated and len(row["history"]["calls"]) == 4

    _open_real_usage(chrome_page)
    _pick_usage(chrome_page, service="", period=1)
    bars_after = _usage_bars(chrome_page)
    assert bars_after[22][1:] == (6561, 33240)
    assert bars_after[19][1:] == (26679, 26679)
    assert bars_after[27][1:] == (2532, 35772)
    overview = _usage_overview(chrome_page)
    assert overview["total"] == "$357.72"
    assert overview["stats"][0] == "1" and overview["stats"][2] == "110" and overview["stats"][3] == "11"
    models = {m["model"]: m for m in overview["models"]}
    assert set(models) == {"alpha-model", "beta-model", "gamma-model"}
    assert _cents(models["alpha-model"]["amount"]) == 30679
    assert _cents(models["beta-model"]["amount"]) == 2561
    assert _cents(models["gamma-model"]["amount"]) == 2532
    for item in models.values():
        assert int(re.search(r"\d+", item["detail"]).group(0)) == 1
    assert chrome_page.eval("document.querySelector('dialog.settings .usage-ring .middle b').textContent") == "$357.72"

    _pick_usage(chrome_page, service="", period=0)
    week = _usage_bars(chrome_page)
    assert len(week) == 7
    assert week[1][1:] == (6561, 6561)
    assert week[6][1:] == (2532, 9093)
    assert not chrome_page.exceptions


def test_usage_page_local_week_boundaries_and_previous_week_amounts(client, chrome_page):
    s1, s2, s_old = wb.create(client), wb.create(client), wb.create(client)
    start(chrome_page, client, s1)
    chrome_page.call("Emulation.setTimezoneOverride", {"timezoneId": "America/New_York"})
    _freeze_clock(chrome_page, 2026, 11, 9)
    # * Compute local wall-clock instants in Chrome's IANA zone so Python needs no tzdata on Windows.
    at = chrome_page.eval("""(() => ({
      cur0: new Date(2026, 10, 3, 0, 5).getTime() / 1000,
      cur1: new Date(2026, 10, 8, 12, 0).getTime() / 1000,
      cur2: new Date(2026, 10, 9, 9, 0).getTime() / 1000,
      prev0: new Date(2026, 9, 27, 0, 1).getTime() / 1000,
      prev7: new Date(2026, 10, 2, 23, 59).getTime() / 1000,
      prev14: new Date(2026, 9, 26, 23, 59).getTime() / 1000,
    }))()""")
    # * Current local week for Nov 9 15:00 is Nov 3..Nov 9; previous week Oct 27..Nov 2, day-14 = Oct 26.
    _seed_history(s1, [
        _history_call(at["cur0"], 3.0, 30, 3, "alpha-model"),
        _history_call(at["cur2"], 7.0, 70, 7, "alpha-model"),
    ], cost=10.0, calls=2, inp=100, out=10)
    _seed_history(s2, [_history_call(at["cur1"], 2.0, 20, 2, "beta-model")], cost=2.0, calls=1, inp=20, out=2)
    _seed_history(s_old, [
        _history_call(at["prev0"], 10.0, 100, 10, "old-model"),
        _history_call(at["prev7"], 30.0, 300, 30, "old-model"),
        _history_call(at["prev14"], 99.0, 990, 99, "old-model"),
    ], cost=139.0, calls=3, inp=1390, out=139)
    _open_real_usage(chrome_page)
    _pick_usage(chrome_page, service="", period=0)

    bars = _usage_bars(chrome_page)
    assert len(bars) == 7
    first_label, last_label = chrome_page.eval(
        "[new Date(2026, 10, 3).toLocaleDateString(undefined, { month: 'short', day: 'numeric' }),"
        " new Date(2026, 10, 9).toLocaleDateString(undefined, { month: 'short', day: 'numeric' })]")
    assert bars[0][0] == first_label and bars[6][0] == last_label
    assert bars[0][1:] == (300, 300)
    assert bars[1][1:] == (0, 300)
    assert bars[4][1:] == (0, 300)
    assert bars[5][1:] == (200, 500)
    assert bars[6][1:] == (700, 1200)

    overview = _usage_overview(chrome_page)
    assert overview["total"] == "$12.00"
    assert overview["stats"][0] == "2" and overview["stats"][2] == "120" and overview["stats"][3] == "12"
    assert overview["incomplete"] is False
    # * Earlier window is exactly Oct 27..Nov 2 ($10 + $30 = $40; Oct 26 $99 excluded): 12/40 - 1 = -70%.
    change = chrome_page.eval("document.querySelector('dialog.settings .usage-total .change').textContent")
    assert re.search(r"\d+%", change).group(0) == "70%"
    assert not chrome_page.exceptions


def test_usage_page_unpriced_call_is_not_zero_cost_and_counts_tokens(client, chrome_page):
    from datetime import datetime
    now = datetime.now()
    sid = wb.create(client)
    ts = _local_ts(now.year, now.month, now.day, 12)
    _seed_history(sid, [_history_call(ts, None, 140, 25, "local-model-x")],
                  cost=0.0, calls=1, inp=140, out=25, cost_known=False)
    history = next(r for r in wb.get(client, "usage")[1]["items"] if r["id"] == sid)["history"]
    assert history["calls"][0]["cost_micros"] is None
    assert history["incomplete"] is False and history["undated"] is None

    start(chrome_page, client, sid)
    _freeze_clock(chrome_page, now.year, now.month, now.day)
    _open_real_usage(chrome_page)
    _pick_usage(chrome_page, service="", period=0)

    overview = _usage_overview(chrome_page)
    assert overview["total"] == "—"
    assert overview["unpriced"] is True and overview["incomplete"] is False
    assert overview["stats"][0] == "1" and overview["stats"][2] == "140" and overview["stats"][3] == "25"
    assert len(overview["models"]) == 1 and overview["models"][0]["model"] == "local-model-x"
    assert "$" not in overview["models"][0]["amount"]
    assert not chrome_page.exceptions


def test_usage_page_undated_amounts_and_service_filter_exclusion(client, chrome_page):
    from datetime import datetime
    now = datetime.now()
    ts_dated = _local_ts(now.year, now.month, now.day, 12)
    sid_a, sid_b = wb.create(client), wb.create(client)
    undated = _history_call(None, 30.0, 300, 30, "model-a-x")
    _seed_history(sid_a, [_history_call(ts_dated, 4.0, 40, 4, "model-a-x"), undated],
                  cost=34.0, calls=2, inp=340, out=34, auth="api_key", api_base="https://gateway-a.example/v1")
    _seed_history(sid_b, [_history_call(ts_dated + 60, 2.0, 20, 2, "model-b-x", auth_kind="chatgpt")],
                  cost=2.0, calls=1, inp=20, out=2, auth="chatgpt")

    rows = {r["id"]: r for r in wb.get(client, "usage")[1]["items"]}
    service_a = rows[sid_a]["service"]
    assert service_a and service_a != "ChatGPT plan"
    assert rows[sid_b]["service"] == "ChatGPT plan" and rows[sid_b]["plan"] is True

    start(chrome_page, client, sid_a)
    _freeze_clock(chrome_page, now.year, now.month, now.day)
    _open_real_usage(chrome_page)
    options = chrome_page.eval(
        "[...document.querySelector('dialog.settings .usage-filter select').options].map((o) => o.value)")
    assert "" in options and service_a in options and "ChatGPT plan" in options

    _pick_usage(chrome_page, service="", period=0)
    bars = _usage_bars(chrome_page)
    overview = _usage_overview(chrome_page)
    assert len(bars) == 7 and overview["total"] == "$6.00"
    assert sum(bar or 0 for _, bar, _ in bars) == 600 and bars[6][1:] == (600, 600)
    assert overview["stats"][0] == "2" and overview["stats"][2] == "60" and overview["stats"][3] == "6"
    assert overview["incomplete"] is True
    assert any("$30.00" in text and re.search(r"\b300\b", text) for text in overview["undated"])

    # * Under a service filter undated money stays out of the selected service's totals and shows the hint.
    _pick_usage(chrome_page, service=service_a, period=0)
    bars_a = _usage_bars(chrome_page)
    overview_a = _usage_overview(chrome_page)
    assert overview_a["total"] == "$4.00" and bars_a[6][1:] == (400, 400)
    assert overview_a["stats"][0] == "1" and overview_a["stats"][2] == "40" and overview_a["stats"][3] == "4"
    assert overview_a["incomplete"] is True and any(text.strip() for text in overview_a["undated"])
    assert "$30.00" not in overview_a["total"]
    assert all("$" not in text and not re.search(r"\d", text) for text in overview_a["undated"])

    _pick_usage(chrome_page, service="ChatGPT plan", period=0)
    overview_plan = _usage_overview(chrome_page)
    assert overview_plan["total"] == "$2.00"
    assert overview_plan["stats"][0] == "1" and overview_plan["stats"][2] == "20" and overview_plan["stats"][3] == "2"
    assert overview_plan["incomplete"] is True and any(text.strip() for text in overview_plan["undated"])
    assert all("$" not in text and not re.search(r"\d", text) for text in overview_plan["undated"])
    assert not chrome_page.exceptions


def test_usage_page_empty_history_calls_do_not_date_lifetime_cost_by_updated(client, chrome_page):
    from datetime import datetime

    import pytest
    now = datetime.now()
    ts_now = _local_ts(now.year, now.month, now.day, 12)
    sid = wb.create(client)
    _seed_history(sid, [{"ts": ts_now, "turn": 1, "kind": "turn_end"}],
                  cost=12.50, calls=4, inp=999, out=99, mtime=ts_now)
    row = next(r for r in wb.get(client, "usage")[1]["items"] if r["id"] == sid)
    assert row["updated"] == pytest.approx(ts_now)
    assert row["history"]["calls"] == [] and row["history"]["incomplete"] is True

    start(chrome_page, client, sid)
    _freeze_clock(chrome_page, now.year, now.month, now.day)
    _open_real_usage(chrome_page)
    _pick_usage(chrome_page, service="", period=0)

    overview = _usage_overview(chrome_page)
    assert overview["total"] == "—"
    assert overview["stats"][0] == "—" and overview["stats"][2] == "—"
    assert overview["incomplete"] is True
    assert any("$12.50" in text and "999" in text for text in overview["undated"])
    assert not chrome_page.exceptions
