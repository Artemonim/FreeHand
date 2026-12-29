"""Integration coverage for keepalive cost projection into meta, harness.log, stats, HTML export and Trash."""
from __future__ import annotations

import builtins
import html
import json
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import test_workbench as wb
from fake_providers import FakeChat
from fakes import TEST_PRICING, meta
from test_cache_probe import VirtualClock
from test_keepalive import CHAT_USAGE, ENV, KeepAliveEvents, cache_block

from freehand import export, session, stats, workbench
from freehand.runtime import keepalive, providers
from freehand.runtime.agent import Agent

client = wb.client


def _base_cfg(srv, model: str = "gpt-6") -> tuple[dict, dict]:
    block, _ = cache_block(providers.CHAT, model=model)
    cfg = {
        "provider": providers.CHAT,
        "auth": "api_key",
        "api_key_env": ENV,
        "api_base": srv.url,
        "model": model,
        "stream": True,
        "pricing_per_token": TEST_PRICING,
        "prompt_cache": block,
    }
    return cfg, block


def _session_with_root(tmp_path: Path, monkeypatch, srv, *, model: str = "gpt-6",
                       clock: VirtualClock | None = None, extra_cfg: dict | None = None) -> tuple[Path, Agent]:
    monkeypatch.setenv(ENV, "fixture-keepalive-accounting-key")
    overrides, _ = _base_cfg(srv, model)
    if extra_cfg:
        overrides.update(extra_cfg)
    work = tmp_path / ("work-" + os.urandom(4).hex())
    work.mkdir(parents=True)
    h = session.create(work, interactive=True, project=False, overrides=overrides)
    agent = Agent(h, keepalive_clock=clock or VirtualClock(paused=True))
    agent.log_to_stderr = False
    agent.start()
    agent.keepalive_idle = True
    assert agent.submit("root conversation turn")[0] == "replied"
    saved = meta(h)
    assert saved["cost_known"] is True and saved["cost_usd"] > 0
    return h, agent


def _ping_row(run_id: str, ping: int, cost: float | None, *, api_prices: bool = False,
              cached: int = 900) -> dict:
    """Producer-shaped keepalive journal fields as written by Manager._ping."""
    return {
        "turn": 1,
        "completed_turn": "1",
        "run_id": run_id,
        "ping": ping,
        "mode": "idle",
        "model": "k3.2-flash" if api_prices else "gpt-6",
        "dispatched": True,
        "reason": None,
        "http_status": 200,
        "input_tokens": 1000,
        "cached_tokens": cached,
        "cache_write_tokens": 0,
        "output_tokens": 1,
        "reasoning_tokens": 0,
        "cost_usd": cost,
        "cost_source": "estimated" if cost is not None else "unknown",
        "cost_at_api_prices": api_prices,
        "cache_discount_usd": 0.009 if cached else None,
        "latency_s": 0.01,
    }


def _stat_cards(page: str) -> list[tuple[str, str]]:
    pairs = re.findall(r'<div class="stat"><b>(.*?)</b>(.*?)</div>', page, flags=re.DOTALL)
    return [(html.unescape(label), html.unescape(value)) for value, label in pairs]


def _keepalive_cards(page: str) -> list[tuple[str, str]]:
    return [(label, value) for label, value in _stat_cards(page)
            if "keepalive" in label.lower() and "cost" in label.lower()]


def _assert_keepalive_card(page: str, *, pings: int, value: str, api_prices: bool = False) -> None:
    """Exactly one keepalive card exposes count and amount via stable markers, not label prose equality."""
    cards = _keepalive_cards(page)
    assert len(cards) == 1, cards
    label, shown = cards[0]
    base, sep, count_part = label.partition("·")
    assert sep == "·", label
    assert "keepalive" in base.lower() and "cost" in base.lower(), base
    assert ("at API prices" in base) is api_prices, base
    count_fields = count_part.strip().split()
    assert count_fields and count_fields[0] == str(pings), count_part
    assert shown == value, shown
    if api_prices:
        assert "≈" in shown and "at API prices" in label


def _root_cost_card(page: str) -> tuple[str, str]:
    cards = [(label, value) for label, value in _stat_cards(page)
             if label in ("Cost", "Cost at API prices", "Root cost", "Root cost at API prices")]
    assert len(cards) == 1, cards
    return cards[0]


def _close_agents(*agents: Agent) -> None:
    for agent in agents:
        # * Wake a VirtualClock-sleeping ping loop before taking Manager.close()'s lock so it never waits 5 s.
        clock = agent.keepalive.clock
        if hasattr(clock, "advance"):
            clock.advance(1000)
        agent.keepalive.close()
        agent.cancel()


@pytest.mark.parametrize("mode, rows, expected_meta, expected_value, expected_stats_fragment", [
    ("priced", [
        _ping_row("run-p", 1, 0.01),
        _ping_row("run-p", 2, 0.03),
    ], (0.04, True, False, 0), "$0.04", "$0.04"),
    ("unpriced", [
        _ping_row("run-u", 1, None),
        _ping_row("run-u", 2, None),
    ], (None, False, False, 2), "unknown", "unknown"),
    ("mixed-lower-bound", [
        _ping_row("run-m", 1, 0.012345),
        _ping_row("run-m", 2, None),
    ], (0.012345, False, True, 1), "$0.012345+", "0.012345 + unpriced"),
    ("kimi-api-prices", [
        _ping_row("run-k", 1, 0.0042, api_prices=True),
    ], (0.0042, True, False, 0), "≈$0.0042", "≈$0.0042"),
], ids=["priced-only", "unpriced-only-not-zero", "mixed-lower-bound", "kimi-subscription-estimate"])
def test_keepalive_projection_meta_harness_stats_and_html(
        tmp_path, monkeypatch, mode, rows, expected_meta, expected_value, expected_stats_fragment):
    """One Ledger projection keeps keepalive costs separate from root costs across all surfaces."""
    srv = FakeChat([{"content": "root ok"}], usage=CHAT_USAGE)
    h = None
    agent = None
    try:
        h, agent = _session_with_root(tmp_path / mode, monkeypatch, srv)
        root_before = meta(h)
        for row in rows:
            agent.journal("keepalive", **row)
        agent.save_meta()
        saved = meta(h)
        amount, known, lower, unknown_pings = expected_meta
        assert saved["keepalive_pings"] == len(rows)
        if amount is None:
            assert saved["keepalive_cost_usd"] is None
        else:
            assert saved["keepalive_cost_usd"] == pytest.approx(amount)
        assert saved["keepalive_cost_known"] is known
        assert saved["keepalive_cost_lower_bound"] is lower
        assert saved["keepalive_unknown_pings"] == unknown_pings
        assert saved["keepalive_cost_at_api_prices"] is any(r["cost_at_api_prices"] for r in rows)
        # * Root cost and token accounting are untouched by keepalive charges.
        assert saved["cost_usd"] == root_before["cost_usd"] and saved["cost_known"] is True
        assert saved["input_tokens"] == root_before["input_tokens"]
        assert saved["model_calls"] == root_before["model_calls"]

        harness = (agent.log_dir / "harness.log").read_text(encoding="utf-8").splitlines()
        summary_lines = [line for line in harness if "keepalive_pings=" in line]
        assert len(summary_lines) == 1
        assert f"keepalive_cost_usd={json.dumps(amount)}" in summary_lines[0]

        # * Re-save and append an exact duplicate journal record: replay stays idempotent.
        agent.save_meta()
        with (agent.log_dir / "journal.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"kind": "keepalive", "ts": 5.0, **rows[-1]}) + "\n")
        reopened = Agent(h, keepalive_clock=VirtualClock(paused=True))
        reopened.log_to_stderr = False
        assert reopened.start() is True
        try:
            reopened.save_meta()
            again = meta(h)
            assert again["keepalive_pings"] == len(rows)
            assert again["keepalive_cost_usd"] == saved["keepalive_cost_usd"]
            assert again["cost_usd"] == root_before["cost_usd"]
        finally:
            _close_agents(reopened)

        page = export.export_html(h)
        _assert_keepalive_card(page, pings=len(rows), value=expected_value, api_prices=(mode == "kimi-api-prices"))
        assert _root_cost_card(page)[1].startswith("$") and "≈" not in _root_cost_card(page)[1]

        by: dict = {}
        stats.freehand(0, by)
        group = by[f"{stats.KEEPALIVE}|"]
        assert group.sessions == {h.name} and group.calls == len(rows)
        lines = [line for line in stats.report(by, False) if line.startswith(stats.KEEPALIVE)]
        assert len(lines) == 1 and expected_stats_fragment in lines[0], lines

        # * Public stats collector (used by the CLI handler) renders the same separate keepalive row.
        collected = stats.collect(7)
        collected_lines = [line for line in stats.report(collected, False) if line.startswith(stats.KEEPALIVE)]
        assert len(collected_lines) == 1 and expected_stats_fragment in collected_lines[0], collected_lines
    finally:
        if agent is not None:
            _close_agents(agent)
        srv.close()


def test_zero_keepalive_pings_adds_no_html_or_stats_row(tmp_path, monkeypatch):
    srv = FakeChat([{"content": "root ok"}], usage=CHAT_USAGE)
    try:
        h, agent = _session_with_root(tmp_path, monkeypatch, srv)
        try:
            assert _keepalive_cards(export.export_html(h)) == []
            by: dict = {}
            stats.freehand(0, by)
            assert f"{stats.KEEPALIVE}|" not in by
            assert agent.keepalive.snapshot(None)["keepalive_cost_usd"] is None
        finally:
            _close_agents(agent)
    finally:
        srv.close()


@pytest.mark.parametrize("case", ["journal-newer-than-meta", "meta-without-journal"])
def test_stats_and_html_reconcile_journal_gap_and_meta_only(tmp_path, monkeypatch, case):
    """Reports agree on the confirmed lifetime charge whether journal leads meta or journal is missing."""
    srv = FakeChat([{"content": "root ok"}], usage=CHAT_USAGE)
    try:
        h, agent = _session_with_root(tmp_path / case, monkeypatch, srv)
        try:
            root_value_before = _root_cost_card(export.export_html(h))[1]
            rows = [_ping_row("run-r", 1, 0.02), _ping_row("run-r", 2, 0.03)]
            agent.journal("keepalive", **rows[0])
            agent.save_meta()
            if case == "journal-newer-than-meta":
                # * Second ping reached the journal before the process could project it into meta.json.
                agent.journal("keepalive", **rows[1])
            else:
                agent.journal("keepalive", **rows[1])
                agent.save_meta()
                (h / "log" / "journal.jsonl").unlink()

            expected_pings = 2
            expected_cost = 0.05
            page = export.export_html(h)
            _assert_keepalive_card(page, pings=expected_pings, value="$0.05")
            assert _root_cost_card(page)[1] == root_value_before
            by: dict = {}
            stats.freehand(0, by)
            group = by[f"{stats.KEEPALIVE}|"]
            assert group.calls == expected_pings and group.cost == pytest.approx(expected_cost)
            assert group.sessions == {h.name}
        finally:
            _close_agents(agent)
    finally:
        srv.close()


def test_branch_with_meta_and_journal_but_no_harness_logs_once_on_load(tmp_path, monkeypatch):
    """K2-02: real session.fork inherits keepalive meta+journal without harness and writes one summary."""
    srv = FakeChat([{"content": "root ok"}], usage=CHAT_USAGE)
    try:
        h, agent = _session_with_root(tmp_path, monkeypatch, srv)
        try:
            agent.journal("keepalive", **_ping_row("run-b", 1, 0.02))
            agent.save_meta()
            root_cost = meta(h)["cost_usd"]
        finally:
            _close_agents(agent)

        fork_h = session.fork(h)
        assert fork_h != h and (fork_h / "log" / "journal.jsonl").is_file()
        assert meta(fork_h)["keepalive_pings"] == 1

        def fork_summary_count() -> int:
            path = fork_h / "log" / "harness.log"
            text = path.read_text(encoding="utf-8") if path.exists() else ""
            return sum("keepalive_pings=" in line for line in text.splitlines())

        assert fork_summary_count() == 1
        branch_agent = Agent(fork_h, keepalive_clock=VirtualClock(paused=True))
        branch_agent.log_to_stderr = False
        try:
            branch_agent.start()
            branch_agent.save_meta()
            branch_agent.save_meta()
            assert fork_summary_count() == 1
            assert meta(fork_h)["keepalive_pings"] == 1
            assert meta(fork_h)["keepalive_cost_usd"] == pytest.approx(0.02)
            assert meta(fork_h)["cost_usd"] == root_cost
        finally:
            _close_agents(branch_agent)

        reopened = Agent(fork_h, keepalive_clock=VirtualClock(paused=True))
        reopened.log_to_stderr = False
        try:
            reopened.start()
            reopened.save_meta()
            assert fork_summary_count() == 1
        finally:
            _close_agents(reopened)
    finally:
        srv.close()


def test_branches_dedup_keepalive_across_stats_orders_and_html_keeps_own_history(tmp_path, monkeypatch):
    """K3: shared (run_id, ping) charges count once in stats regardless of session order; HTML is per session."""
    srv = FakeChat([{"content": "root ok"}], usage=CHAT_USAGE)
    try:
        a_h, agent_a = _session_with_root(tmp_path / "a", monkeypatch, srv)
        root_value_before = _root_cost_card(export.export_html(a_h))[1]
        try:
            p1, p2 = _ping_row("shared-run", 1, 0.01), _ping_row("shared-run", 2, 0.02)
            agent_a.journal("keepalive", **p1)
            agent_a.journal("keepalive", **p2)
            agent_a.save_meta()
        finally:
            _close_agents(agent_a)

        b_h = session.fork(a_h)

        # * A gains an extra charge after fork; B gains a different charge, sharing the prefix history.
        extra_a = _ping_row("only-a", 1, 0.04)
        extra_b = _ping_row("only-b", 1, 0.05)
        writer_a = Agent(a_h, keepalive_clock=VirtualClock(paused=True))
        writer_b = Agent(b_h, keepalive_clock=VirtualClock(paused=True))
        writer_a.log_to_stderr = writer_b.log_to_stderr = False
        try:
            writer_a.start()
            writer_a.journal("keepalive", **extra_a)
            writer_a.save_meta()
            writer_b.start()
            writer_b.journal("keepalive", **extra_b)
            writer_b.save_meta()
        finally:
            _close_agents(writer_a, writer_b)

        # * Shared (run_id, ping) dedup with one seen set gives 4 distinct charges (0.12) in either order.
        for order in ((a_h, b_h), (b_h, a_h)):
            for directory in order:
                assert stats.keepalive_usage(directory, meta(directory))["pings"] == 3
            seen: set[tuple[str, int]] = set()
            usages = [stats.keepalive_usage(directory, meta(directory), seen=seen) for directory in order]
            assert sum(u["pings"] for u in usages) == 4
            assert sum(u["cost_usd"] for u in usages) == pytest.approx(0.12)

        def aggregate_freehand() -> tuple:
            by: dict = {}
            stats.freehand(0, by)
            group = by[f"{stats.KEEPALIVE}|"]
            return group.calls, round(group.cost, 9), group.cost_known, set(group.sessions), len(group.sessions)

        # * Order sessions by controlling messages.json 'time' (what all_sessions sorts on) without mocks.
        for order_index in (0, 1):
            for rank, directory in enumerate(((a_h, b_h), (b_h, a_h))[order_index]):
                (directory / "messages.json").write_text(json.dumps([{"time": 1000.0 + rank, "text": "m"}]),
                                                          encoding="utf-8")
            ordered = [s["id"] for s in session.all_sessions() if s["id"] in (a_h.name, b_h.name)]
            assert ordered == ([b_h.name, a_h.name] if order_index == 0 else [a_h.name, b_h.name])
            assert aggregate_freehand() == (4, 0.12, True, {a_h.name, b_h.name}, 2)

        page_a, page_b = export.export_html(a_h), export.export_html(b_h)
        _assert_keepalive_card(page_a, pings=3, value="$0.07")
        _assert_keepalive_card(page_b, pings=3, value="$0.08")
        assert _root_cost_card(page_a)[1] == root_value_before
        assert _root_cost_card(page_b)[1] == root_value_before
    finally:
        srv.close()


def test_k2_01_journal_unavailable_keeps_price_and_recovers_without_duplicate(tmp_path, monkeypatch):
    """A ping priced while journal append fails is projected once and survives restore plus restart."""
    # * Use explicit rounded arithmetic for two identical 1000-token pings with 900 cached and 1 output.
    expected_ping = round(100 * 1e-5 + 900 * 1e-6 + 1 * 5e-5, 9)
    srv = FakeChat([
        {"content": "root ok"},
        {"content": "ping while journal is a directory"},
        {"content": "ping after journal restored"},
    ], usage=CHAT_USAGE)
    clock = VirtualClock(paused=True)
    h = None
    agent = None
    agent2 = None
    try:
        h, agent = _session_with_root(tmp_path, monkeypatch, srv, clock=clock)
        root_cost = meta(h)["cost_usd"]
        journal_path = h / "log" / "journal.jsonl"
        saved_journal = h / "log" / "journal.jsonl.saved"
        journal_path.rename(saved_journal)
        journal_path.mkdir()
        try:
            events = KeepAliveEvents(agent)
            agent.keepalive.complete("k2-tok")
            assert agent.keepalive.state()["eligible"] is True
            agent.keepalive.idle("k2-tok")
            next_in = agent.keepalive.state()["next_in_s"]
            clock.advance((next_in if next_in is not None else 60) + 1.0)
            events.wait(pings=1, in_flight=False)

            unavailable_meta = meta(h)
            assert unavailable_meta["keepalive_pings"] == 1
            assert unavailable_meta["keepalive_cost_usd"] == pytest.approx(expected_ping, abs=1e-9)
            assert unavailable_meta["keepalive_cost_known"] is True
            assert unavailable_meta["cost_usd"] == pytest.approx(root_cost, abs=1e-9)
        finally:
            journal_path.rmdir()
            saved_journal.rename(journal_path)

        # * A fresh ping after journal restoration uses a new run and appends cleanly.
        events2 = KeepAliveEvents(agent)
        agent.keepalive.complete("k2-tok")  # * refresh completed turn on the retained prefix
        assert agent.keepalive.state()["eligible"] is True, agent.keepalive.state()
        agent.keepalive.idle("k2-tok")
        next_in = agent.keepalive.state()["next_in_s"]
        clock.advance((next_in if next_in is not None else 60) + 1.0)
        events2.wait(pings=2, in_flight=False)

        recovered = meta(h)
        assert recovered["keepalive_pings"] == 2
        assert recovered["keepalive_cost_usd"] == pytest.approx(round(2 * expected_ping, 9), abs=1e-9)
        journal_pings = [json.loads(line) for line in journal_path.read_text(encoding="utf-8").splitlines()
                         if json.loads(line).get("kind") == "keepalive"]
        assert len(journal_pings) == 1  # * only the post-restore ping is in the physical journal

        _close_agents(agent)
        agent2 = Agent(h, keepalive_clock=VirtualClock(paused=True))
        agent2.log_to_stderr = False
        assert agent2.start() is True
        agent2.save_meta()
        agent2.save_meta()
        replayed = meta(h)
        assert replayed["keepalive_pings"] == 2
        assert replayed["keepalive_cost_usd"] == pytest.approx(round(2 * expected_ping, 9), abs=1e-9)
        assert replayed["cost_usd"] == pytest.approx(root_cost, abs=1e-9)
    finally:
        if agent is not None:
            _close_agents(agent)
        if agent2 is not None:
            _close_agents(agent2)
        srv.close()


class _CloseFaultStream:
    """File context proxy raising OSError from close after the real stream already closed cleanly."""

    def __init__(self, stream, on_closed):
        self._stream = stream
        self._on_closed = on_closed

    def __enter__(self):
        return self._stream.__enter__()

    def __exit__(self, exc_type, exc, tb):
        self._stream.__exit__(exc_type, exc, tb)
        if exc_type is None:
            self._on_closed()


def test_k2_01_close_error_after_full_journal_write_is_not_counted_twice(tmp_path, monkeypatch):
    """Real ping whose journal close raises after a full write bills once without unjournaled fallback."""
    # * Independent TEST_PRICING charge: 100 fresh at 1e-5, 900 cached at 1e-6, 1 output at 5e-5.
    expected_ping = round(100 * 1e-5 + 900 * 1e-6 + 1 * 5e-5, 9)
    srv = FakeChat([{"content": "root ok"}, {"content": "ping close fault"}], usage=CHAT_USAGE)
    clock = VirtualClock(paused=True)
    agent = None
    agent2 = None
    try:
        h, agent = _session_with_root(tmp_path, monkeypatch, srv, clock=clock)
        root_cost = meta(h)["cost_usd"]
        journal_path = h / "log" / "journal.jsonl"
        boundary = journal_path.stat().st_size

        real_open = builtins.open
        fault = {"armed": False, "raised": 0}

        def open_with_close_fault(file, mode="r", *args, **kwargs):
            stream = real_open(file, mode, *args, **kwargs)
            if (fault["armed"] and isinstance(file, (str, os.PathLike))
                    and Path(file) == journal_path and "a" in mode):
                fault["armed"] = False

                def on_closed():
                    fault["raised"] += 1
                    raise OSError("injected close failure after full keepalive row")

                return _CloseFaultStream(stream, on_closed)
            return stream

        monkeypatch.setattr(builtins, "open", open_with_close_fault)
        events = KeepAliveEvents(agent)
        try:
            agent.keepalive.complete("close-fault-tok")
            assert agent.keepalive.state()["eligible"] is True
            agent.keepalive.idle("close-fault-tok")
            next_in = agent.keepalive.state()["next_in_s"]
            fault["armed"] = True
            clock.advance((next_in if next_in is not None else 60) + 1.0)
            events.wait(pings=1, in_flight=False)
        finally:
            fault["armed"] = False

        # * Fault really fired and the complete newline-terminated row reached disk before OSError.
        assert fault["raised"] == 1
        raw_tail = journal_path.read_bytes()[boundary:]
        assert raw_tail.endswith(b"\n")
        journal_pings = [json.loads(line) for line in raw_tail.decode("utf-8").splitlines()
                         if json.loads(line).get("kind") == "keepalive"]
        assert len(journal_pings) == 1
        assert journal_pings[0]["cost_usd"] == pytest.approx(expected_ping, abs=1e-9)

        snapshot = agent.keepalive.snapshot(None)
        assert "keepalive_unjournaled" not in snapshot
        assert snapshot["keepalive_pings"] == 1
        assert snapshot["keepalive_cost_usd"] == pytest.approx(expected_ping, abs=1e-9)
        assert snapshot["keepalive_cost_known"] is True and snapshot["keepalive_cost_lower_bound"] is False
        # * Replaying the same row into sync_ledger is a no-op (already consumed by journal offset).
        assert agent.keepalive.sync_ledger([journal_pings[0]]) is False
        agent.save_meta()
        saved = meta(h)
        assert "keepalive_unjournaled" not in saved
        assert saved["keepalive_pings"] == 1
        assert saved["keepalive_cost_usd"] == pytest.approx(expected_ping, abs=1e-9)
        assert saved["cost_usd"] == pytest.approx(root_cost, abs=1e-9)

        _close_agents(agent)
        agent = None
        agent2 = Agent(h, keepalive_clock=VirtualClock(paused=True))
        agent2.log_to_stderr = False
        assert agent2.start() is True
        agent2.save_meta()
        agent2.save_meta()
        replayed = meta(h)
        assert "keepalive_unjournaled" not in replayed
        assert replayed["keepalive_pings"] == 1
        assert replayed["keepalive_cost_usd"] == pytest.approx(expected_ping, abs=1e-9)
        assert replayed["cost_usd"] == pytest.approx(root_cost, abs=1e-9)

        projected = keepalive.report_snapshot(journal_path, {}, keepalive.Ledger())
        assert "keepalive_unjournaled" not in projected
        assert projected["keepalive_pings"] == 1
        assert projected["keepalive_cost_usd"] == pytest.approx(expected_ping, abs=1e-9)
    finally:
        if agent is not None:
            _close_agents(agent)
        if agent2 is not None:
            _close_agents(agent2)
        srv.close()


def test_t5_real_keepalive_completes_after_trash_without_phantom_and_restore_succeeds(
        client, monkeypatch):
    """A billed ping settling after Trash never recreates sessions/<id>; real Trash Restore succeeds."""
    release_ping = threading.Event()
    ping_arrived = threading.Event()

    def late_ping(_body):
        ping_arrived.set()
        release_ping.wait(timeout=15)
        return {"content": "late keepalive reply"}

    srv = FakeChat([
        {"content": "root before trash"},
        late_ping,
    ], usage=CHAT_USAGE)
    monkeypatch.setenv(ENV, "fixture-trash-keepalive-key")
    prompt_cfg, _ = _base_cfg(srv)
    h = session.create(Path(client.hub.cwd), interactive=True, project=False, overrides=prompt_cfg)
    sid = h.name
    agent = Agent(h, keepalive_clock=VirtualClock(paused=True))
    agent.log_to_stderr = False
    agent.keepalive_idle = True
    agent.start()
    clock = agent.keepalive.clock
    pool = ThreadPoolExecutor(max_workers=1)
    running_turn = None
    try:
        running_turn = pool.submit(agent.submit, "root turn before trash")
        assert running_turn.result(timeout=15) == ("replied", "root before trash")
        root_meta = meta(h)
        root_cost = root_meta["cost_usd"]
        token = "trash-warm-token"
        agent.keepalive.complete(token)
        agent.keepalive.idle(token)
        next_in = agent.keepalive.state()["next_in_s"]
        clock.advance((next_in if next_in is not None else 60) + 1.0)
        assert ping_arrived.wait(timeout=10), "keepalive HTTP ping did not reach the fake server"

        trashed = session.trash(h)
        assert trashed.is_dir() and not h.exists()
        events = KeepAliveEvents(agent)
        release_ping.set()
        events.wait(pings=1, in_flight=False)

        # * Late projection may neither recreate the old session folder nor list a phantom in active sessions.
        assert not h.exists()
        assert all(s["id"] != sid for s in session.all_sessions())
        trash_records = [r for r in workbench.all_records(True) if r["id"] == sid]
        assert len(trash_records) == 1

        status, data = wb.post(client, "restore", id=sid)
        assert status == 200 and data["id"] == sid, (status, data)
        assert h.is_dir() and not trashed.exists()
        restored_meta = meta(h)
        assert restored_meta["cost_usd"] == pytest.approx(root_cost)
        assert restored_meta["session_id"] == root_meta["session_id"]
        assert any(s["id"] == sid for s in session.all_sessions())
    finally:
        release_ping.set()
        _close_agents(agent)
        pool.shutdown(wait=True)
        srv.close()


def test_live_posix_state_without_precreated_session_lock_still_projects_keepalive(tmp_path, monkeypatch):
    """Existing .state without session.lock lets a live ping create only the lock file and project its cost."""
    srv = FakeChat([{"content": "root ok"}, {"content": "live ping ok"}], usage=CHAT_USAGE)
    clock = VirtualClock(paused=True)
    try:
        h, agent = _session_with_root(tmp_path, monkeypatch, srv, clock=clock)
        try:
            lock_path = h / ".state" / "session.lock"
            lock_path.unlink(missing_ok=True)
            assert (h / ".state").is_dir() and not lock_path.exists()
            before_pings = meta(h).get("keepalive_pings", 0)
            token = "live-lock-tok"
            events = KeepAliveEvents(agent)
            agent.keepalive.complete(token)
            agent.keepalive.idle(token)
            next_in = agent.keepalive.state()["next_in_s"]
            clock.advance((next_in if next_in is not None else 60) + 1.0)
            events.wait(pings=1, in_flight=False)

            saved = meta(h)
            assert saved["keepalive_pings"] == before_pings + 1
            assert saved["keepalive_cost_usd"] is not None
            harness = (h / "log" / "harness.log").read_text(encoding="utf-8")
            assert "keepalive_pings=1" in harness
            if os.name != "nt":
                assert lock_path.is_file()  # * lock file itself is allowed inside existing .state
        finally:
            _close_agents(agent)
    finally:
        srv.close()
