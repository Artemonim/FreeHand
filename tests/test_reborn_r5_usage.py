"""R.5 recursive usage keeps unknown descendant intervals out of new totals."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from freehand.runtime import subagent_usage
import test_subagent as fixtures

relay = fixtures.relay


def _write_json(path: Path, value: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def _direct(input_tokens: int, output_tokens: int, cost: float) -> dict:
    return {"input_tokens": input_tokens, "cached_tokens": 0, "cache_write_tokens": 0,
            "output_tokens": output_tokens, "reasoning_tokens": 0,
            "cost_usd": cost, "cost_known": True}


def _read(tmp_path: Path, meta: dict, direct: dict | None = None) -> dict:
    direct = direct or _direct(15, 5, 0.01)
    stream = tmp_path / "freehand.jsonl"
    stream.write_text(json.dumps({"type": "result", "usage": direct}) + "\n", encoding="utf-8")
    child = _write_json(tmp_path / "child" / ".state" / "meta.json", meta)
    return subagent_usage.read("Freehand", stream, "child-session", child)


def _assert_unknown(nested: dict) -> None:
    """An unverified descendant interval has no numeric amount that can be billed as new."""
    for key in ("count", "priced_count", "unpriced_count", "input_tokens", "output_tokens",
                "tokens", "cost_usd"):
        assert nested[key] is None, key
    assert nested["cost_known"] is False
    assert nested["tokens_known"] is False


@pytest.mark.parametrize("meta", [
    {"subagents_count": 0},
    {"subagents_count": 0, "subagents_cost_known": None, "subagents_tokens_known": None},
    {"subagents_count": 0, "subagents_cost_known": False},
    {"subagents_count": 0, "subagents_tokens_known": False},
], ids=["missing-flags", "null-flags", "unknown-cost", "unknown-tokens"])
def test_freehand_read_does_not_invent_empty_descendants(tmp_path, meta):
    """Incomplete zero counts stay unknown while the direct JSONL counters remain available."""
    usage = _read(tmp_path, meta)
    assert usage["input_tokens"] == 15 and usage["output_tokens"] == 5
    assert usage["cost_usd"] == 0.01 and usage["cost_known"] is True
    _assert_unknown(usage["subagents"])


def test_freehand_read_accepts_fully_corroborated_empty_descendants(tmp_path):
    """A completely corroborated zero is distinct from missing or explicitly unknown knownness."""
    usage = _read(tmp_path, {
        "subagents_count": 0, "subagents_priced_count": 0, "subagents_unpriced_count": 0,
        "subagents_input_tokens": 0, "subagents_output_tokens": 0, "subagents_tokens": 0,
        "subagents_cost_usd": 0, "subagents_cost_known": True, "subagents_tokens_known": True,
    })
    nested = usage["subagents"]
    assert nested["count"] == 0 and nested["priced_count"] == 0 and nested["unpriced_count"] == 0
    assert nested["cost_known"] is True and nested["tokens_known"] is True
    delta, _baseline = subagent_usage.advance(usage, None)
    assert "subagents" not in delta


def _nested(count: int, priced: int, unpriced: int, input_tokens: int, output_tokens: int,
            cost: float, cost_known: bool, duration: float) -> dict:
    return {"count": count, "priced_count": priced, "unpriced_count": unpriced,
            "input_tokens": input_tokens, "output_tokens": output_tokens,
            "tokens": input_tokens + output_tokens, "tokens_known": True,
            "cost_usd": cost, "cost_known": cost_known, "duration_s": duration}


def test_advance_regression_recovers_through_one_unknown_delta():
    """A regressed cumulative snapshot retains its high-water mark and never replays old usage."""
    direct = _direct(100, 20, 0.10)
    previous_nested = _nested(2, 1, 1, 40, 20, 0.04, False, 1.0)
    previous = {**direct, "usage_known": True, "subagents": previous_nested}
    regressed = {**direct, "usage_known": True,
                 "subagents": _nested(1, 1, 0, 20, 10, 0.02, True, 0.5)}

    delta, retained = subagent_usage.advance(regressed, previous)
    _assert_unknown(delta["subagents"])
    recovery, anchored = subagent_usage.advance(previous, retained)
    _assert_unknown(recovery["subagents"])
    repeated, _repeated_baseline = subagent_usage.advance(previous, anchored)
    assert "subagents" not in repeated


def test_incomplete_zero_baseline_does_not_release_historical_usage(tmp_path):
    """Recovery from an unverified saved zero emits one unknown interval, not the whole history."""
    incomplete = _read(tmp_path, {"subagents_count": 0})
    _first_delta, saved = subagent_usage.advance(incomplete, None)
    recovered = {**_direct(15, 5, 0.01), "usage_known": True,
                 "subagents": _nested(2, 1, 1, 40, 20, 0.04, False, 1.0)}
    recovery, anchored = subagent_usage.advance(recovered, saved)
    _assert_unknown(recovery["subagents"])
    repeated, _baseline = subagent_usage.advance(recovered, anchored)
    assert "subagents" not in repeated


def _invoke(agent, call_id: str, resume_id: str | None = None) -> dict:
    args = {"description": "Nested usage", "prompt": "measure nested work", "model": "route",
            "mode": "read_only"}
    if resume_id is not None:
        args["resume_id"] = resume_id
    return fixtures.invoke(agent, args, call_id)


def _parent(agent) -> dict:
    return json.loads((agent.state_dir / "meta.json").read_text(encoding="utf-8"))


def _usage(result: dict) -> dict:
    metadata = json.loads(Path(result["metadata"]).read_text(encoding="utf-8"))
    return metadata["usage"]


def test_freehand_resume_recovers_nested_usage_without_replaying_history(
        tmp_path, relay, monkeypatch):
    """The real relay path quarantines incomplete zero metadata across repeated saved resumes."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_RUN_DIR", "1")
    first_meta = {**_direct(100, 20, 0.10), "subagents_count": 0}
    second_meta = {
        **_direct(150, 30, 0.16), "subagents_count": 2, "subagents_priced_count": 1,
        "subagents_unpriced_count": 1, "subagents_input_tokens": 40, "subagents_output_tokens": 20,
        "subagents_tokens": 60, "subagents_tokens_known": True, "subagents_cost_usd": 0.04,
        "subagents_cost_known": False, "subagents_duration_s": 1.0,
    }
    third_meta = {
        **_direct(180, 35, 0.18), "subagents_count": 3, "subagents_priced_count": 2,
        "subagents_unpriced_count": 1, "subagents_input_tokens": 60, "subagents_output_tokens": 30,
        "subagents_tokens": 90, "subagents_tokens_known": True, "subagents_cost_usd": 0.07,
        "subagents_cost_known": False, "subagents_duration_s": 1.5,
    }
    route = {"route": {"provider": "Freehand", "model": "fh/model", "allow_delegation": True}}
    agent = fixtures.make_agent(tmp_path, fixtures.relay_config(relay.script, route, max_depth=2))
    try:
        monkeypatch.setenv("FREEHAND_TEST_STUB_FREEHAND_META",
                           json.dumps({"new": first_meta, "resume": second_meta}))
        first = _invoke(agent, "first")
        assert first["status"] == "ok" and first["resume_id"]
        first_usage = _usage(first)
        assert first_usage["input_tokens"] == 100 and first_usage["output_tokens"] == 20
        _assert_unknown(first_usage["subagents"])
        parent = _parent(agent)
        assert parent["subagents_tokens"] == 120 and parent["subagents_tokens_known"] is False
        assert parent["subagents_cost_usd"] == 0.10 and parent["subagents_cost_known"] is False
        assert parent["subagents_priced_count"] is None and parent["subagents_unpriced_count"] is None

        second = _invoke(agent, "second", first["resume_id"])
        assert second["status"] == "ok"
        second_usage = _usage(second)
        assert second_usage["input_tokens"] == 50 and second_usage["output_tokens"] == 10
        assert second_usage["cost_usd"] == 0.06 and second_usage["cost_known"] is True
        _assert_unknown(second_usage["subagents"])
        parent = _parent(agent)
        assert parent["subagents_tokens"] == 180 and parent["subagents_tokens_known"] is False
        assert parent["subagents_priced_count"] is None and parent["subagents_unpriced_count"] is None

        monkeypatch.setenv("FREEHAND_TEST_STUB_FREEHAND_META",
                           json.dumps({"new": first_meta, "resume": third_meta}))
        third = _invoke(agent, "third", first["resume_id"])
        assert third["status"] == "ok"
        third_usage = _usage(third)
        assert third_usage["input_tokens"] == 30 and third_usage["output_tokens"] == 5
        nested = third_usage["subagents"]
        assert nested["count"] == 1 and nested["priced_count"] == 1 and nested["unpriced_count"] == 0
        assert nested["input_tokens"] == 20 and nested["output_tokens"] == 10
        assert nested["tokens"] == 30 and nested["tokens_known"] is True
        assert nested["cost_usd"] == 0.03 and nested["cost_known"] is True
        parent = _parent(agent)
        assert parent["subagents_input_tokens"] == 200 and parent["subagents_output_tokens"] == 45
        assert parent["subagents_tokens"] == 245 and parent["subagents_tokens_known"] is False
        assert parent["subagents_cost_usd"] == 0.21 and parent["subagents_cost_known"] is False
        assert parent["subagents_priced_count"] is None and parent["subagents_unpriced_count"] is None
    finally:
        agent.cancel()


def test_freehand_missing_child_meta_preserves_jsonl_and_unknown_descendants(
        tmp_path, relay, monkeypatch):
    """A delegating child without metadata keeps direct capture but cannot claim zero descendants."""
    direct = _direct(30, 10, 0.04)
    stream = tmp_path / "freehand.jsonl"
    stream.write_text(json.dumps({"type": "result", "usage": direct}) + "\n", encoding="utf-8")
    monkeypatch.setenv("FREEHAND_TEST_STUB_RUN_DIR", "1")
    monkeypatch.setenv("FREEHAND_TEST_STUB_PROVIDER_STDOUT", str(stream))
    route = {"route": {"provider": "Freehand", "model": "fh/model", "allow_delegation": True}}
    agent = fixtures.make_agent(tmp_path, fixtures.relay_config(relay.script, route, max_depth=2))
    try:
        result = _invoke(agent, "missing-meta")
        assert result["status"] == "ok"
        usage = _usage(result)
        assert usage["input_tokens"] == 30 and usage["output_tokens"] == 10
        assert usage["cost_usd"] == 0.04 and usage["cost_known"] is True
        _assert_unknown(usage["subagents"])
        parent = _parent(agent)
        assert parent["subagents_tokens"] == 40 and parent["subagents_tokens_known"] is False
        assert parent["subagents_cost_usd"] == 0.04 and parent["subagents_cost_known"] is False
    finally:
        agent.cancel()


def _terminal(job_id: str, usage: dict, duration: float) -> dict:
    return {"ts": 1, "kind": "subagent_job", "state": "terminal", "job_id": job_id,
            "duration_s": duration, "usage": usage}


def test_nested_ledger_parallel_replay_and_restart_are_counted_once(tmp_path):
    """Independent snapshots cover depth two, mixed prices, duplicate ids, completion order and replay."""
    direct_a = _direct(100, 20, 0.10)
    direct_b = _direct(50, 10, 0.0)
    direct_b["cost_known"] = False
    usage_a = {**direct_a, "subagents": _nested(2, 1, 1, 40, 20, 0.04, False, 1.5)}
    usage_b = {**direct_b, "subagents": _nested(1, 1, 0, 20, 10, 0.02, True, 0.5)}
    rows = [_terminal("job-a", usage_a, 2.0), _terminal("job-b", usage_b, 1.0),
            _terminal("job-a", {**usage_a, "input_tokens": 999}, 99.0),
            {**_terminal("job-running", usage_a, 50.0), "state": "running"}]
    expected = {"subagents_count": 5, "subagents_priced_count": 3, "subagents_unpriced_count": 2,
                "subagents_cost_usd": 0.16, "subagents_cost_known": False,
                "subagents_input_tokens": 210, "subagents_output_tokens": 60,
                "subagents_tokens": 270, "subagents_tokens_known": True, "subagents_duration_s": 5.0}

    snapshots = []
    for name, ordered in (("forward", rows), ("parallel", [rows[1], rows[0], *rows[2:]])):
        journal = tmp_path / f"{name}.jsonl"
        journal.write_text("".join(json.dumps(row) + "\n" for row in ordered), encoding="utf-8")
        ledger = subagent_usage.Ledger(journal)
        snapshot = ledger.snapshot()
        assert snapshot == subagent_usage.Ledger(journal).snapshot()
        for key, value in expected.items():
            assert snapshot[key] == value, key
        snapshots.append(snapshot)
    assert snapshots[0] == snapshots[1]

    journal = tmp_path / "forward.jsonl"
    ledger = subagent_usage.Ledger(journal)
    ledger.snapshot()
    with journal.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(_terminal("job-c", _direct(5, 5, 0.01), 0.25)) + "\n")
    restarted = subagent_usage.Ledger(journal).snapshot()
    assert ledger.snapshot() == restarted
    assert restarted["subagents_count"] == 6
    assert restarted["subagents_priced_count"] == 4 and restarted["subagents_unpriced_count"] == 2
    assert restarted["subagents_cost_usd"] == 0.17 and restarted["subagents_cost_known"] is False
    assert restarted["subagents_input_tokens"] == 215 and restarted["subagents_output_tokens"] == 65
    assert restarted["subagents_tokens"] == 280 and restarted["subagents_tokens_known"] is True
    assert restarted["subagents_duration_s"] == 5.25


def _fa1_producer(tmp_path: Path, name: str, rate: float, *, mixed: bool = False) -> Path:
    """Produce child metadata through Agent.account rather than hand-shaped usage fields."""
    agent = fixtures.Agent(tmp_path / "producers" / name)
    agent.cfg.update(model="fa1-priced", pricing_per_token={"input": rate, "output": 0})
    agent.account({"usage": {
        "input_tokens": 400 if mixed else 500,
        "output_tokens": 100 if mixed else 150,
        "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
        "output_tokens_details": {"reasoning_tokens": 0},
    }})
    if mixed:
        agent.cfg.update(model="fa1-unpriced", pricing_per_token=None)
        agent.account({"usage": {
            "input_tokens": 100,
            "output_tokens": 50,
            "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
        }})
    agent.save_meta()
    return agent.state_dir / "meta.json"


def _fa1_read(path: Path) -> dict:
    meta = json.loads(path.read_text(encoding="utf-8"))
    return subagent_usage.read("Freehand", None, meta["session_id"], path)


def _fa1_cost(usage: dict, *, parent: bool = False) -> tuple:
    prefix = "subagents_" if parent else ""
    return usage[prefix + "cost_usd"], usage[prefix + "cost_known"]


def test_fa1_mixed_account_lower_bound_survives_read_ledger_and_restart(tmp_path):
    """A real mixed-price child keeps its priced lower bound without claiming a complete total."""
    child = _fa1_producer(tmp_path, "mixed", 0.00125, mixed=True)
    producer = json.loads(child.read_text(encoding="utf-8"))
    assert producer["cost_usd"] == 0.5 and producer["cost_known"] is False

    usage = _fa1_read(child)
    journal = tmp_path / "parent.jsonl"
    row = _terminal("fa1-mixed", usage, 1.0)
    journal.write_text(json.dumps(row) + "\n", encoding="utf-8")
    ledger = subagent_usage.Ledger(journal)
    initial = ledger.snapshot()
    with journal.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row) + "\n")
    replay = ledger.snapshot()
    restarted = subagent_usage.Ledger(journal).snapshot()

    observed = {
        "read": _fa1_cost(usage),
        "initial": _fa1_cost(initial, parent=True),
        "replay": _fa1_cost(replay, parent=True),
        "restart": _fa1_cost(restarted, parent=True),
    }
    assert observed == {
        "read": (0.5, False),
        "initial": (0.5, False),
        "replay": (0.5, False),
        "restart": (0.5, False),
    }


def test_fa1_mixed_account_resume_catalog_preserves_lower_bound(tmp_path, relay, monkeypatch):
    """Saved resume baselines quarantine regressions and re-anchor without replaying the lower bound."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_RUN_DIR", "1")
    mixed = json.loads(_fa1_producer(tmp_path, "resume-mixed", 0.00125, mixed=True).read_text(encoding="utf-8"))
    trusted = {
        name: json.loads(_fa1_producer(tmp_path, "resume-" + name, cost / 500).read_text(encoding="utf-8"))
        for name, cost in (("04", 0.4), ("06", 0.6), ("07", 0.7))
    }
    route = {"route": {"provider": "Freehand", "model": "fh/model", "allow_delegation": True}}
    agent = fixtures.make_agent(tmp_path / "relay-parent", fixtures.relay_config(relay.script, route, max_depth=2))

    def select(resume: dict) -> None:
        monkeypatch.setenv("FREEHAND_TEST_STUB_FREEHAND_META", json.dumps({"new": mixed, "resume": resume}))

    try:
        select(mixed)
        first = _invoke(agent, "fa1-first")
        assert first["status"] == "ok" and first["resume_id"]
        resume_id = first["resume_id"]
        first_parent = _parent(agent)

        sticky = _invoke(agent, "fa1-sticky", resume_id)
        sticky_parent = _parent(agent)
        select(trusted["04"])
        regression = _invoke(agent, "fa1-regression", resume_id)
        regression_parent = _parent(agent)
        select(trusted["06"])
        reanchor = _invoke(agent, "fa1-reanchor", resume_id)
        reanchor_parent = _parent(agent)
        select(trusted["07"])
        final = _invoke(agent, "fa1-final", resume_id)
        final_parent = _parent(agent)
        replay = _invoke(agent, "fa1-replay", resume_id)
        replay_parent = _parent(agent)

        observed = {
            "initial": _fa1_cost(_usage(first)),
            "sticky": _fa1_cost(_usage(sticky)),
            "regression": _fa1_cost(_usage(regression)),
            "reanchor": _fa1_cost(_usage(reanchor)),
            "final": _fa1_cost(_usage(final)),
            "parent_initial": _fa1_cost(first_parent, parent=True),
            "parent_sticky": _fa1_cost(sticky_parent, parent=True),
            "parent_regression": _fa1_cost(regression_parent, parent=True),
            "parent_reanchor": _fa1_cost(reanchor_parent, parent=True),
            "parent_final": _fa1_cost(final_parent, parent=True),
            "parent_replay": _fa1_cost(replay_parent, parent=True),
        }
        assert observed == {
            "initial": (0.5, False),
            "sticky": (None, False),
            "regression": (None, False),
            "reanchor": (None, False),
            "final": (0.1, True),
            "parent_initial": (0.5, False),
            "parent_sticky": (0.5, False),
            "parent_regression": (0.5, False),
            "parent_reanchor": (0.5, False),
            "parent_final": (0.6, False),
            "parent_replay": (0.6, False),
        }
        replay_cost, replay_known = _fa1_cost(_usage(replay))
        assert replay_cost in (None, 0) and (not replay_known or replay_cost == 0)
    finally:
        agent.cancel()


@pytest.mark.parametrize("amounts, deltas, parents", [
    ([0.4, 0.6, 0.7, 0.7],
     [(None, False), (None, False), (0.1, False), (None, False)],
     [(0.5, False), (0.5, False), (0.6, False), (0.6, False)]),
    ([0.5, 0.7], [(None, False), (0.2, False)],
     [(0.5, False), (0.7, False)]),
    ([0.6, 0.7], [(0.1, False), (0.1, False)],
     [(0.6, False), (0.7, False)]),
], ids=["regressed-lower", "equal-lower", "higher-lower"])
def test_fa1_known_to_lower_resume_reanchors_without_gap_charge(
        tmp_path, relay, monkeypatch, amounts, deltas, parents):
    """Producer-backed lower bounds quarantine regressions and re-anchor without charging unknown gaps."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_RUN_DIR", "1")

    def produce(name: str, cost: float, *, mixed: bool = False) -> dict:
        path = _fa1_producer(tmp_path, name, cost / (400 if mixed else 500), mixed=mixed)
        meta = json.loads(path.read_text(encoding="utf-8"))
        assert _fa1_cost(meta) == (cost, not mixed)
        return meta

    complete = produce("complete", 0.5)
    lower = {cost: produce(f"lower-{cost}", cost, mixed=True) for cost in dict.fromkeys(amounts)}
    route = {"route": {"provider": "Freehand", "model": "fh/model", "allow_delegation": True}}
    agent = fixtures.make_agent(tmp_path / "parent", fixtures.relay_config(relay.script, route, max_depth=2))

    def run(call_id: str, meta: dict, resume_id: str | None = None) -> tuple:
        monkeypatch.setenv("FREEHAND_TEST_STUB_FREEHAND_META",
                           json.dumps({"new": complete, "resume": meta}))
        result = _invoke(agent, call_id, resume_id)
        assert result["status"] == "ok"
        return result, _fa1_cost(_parent(agent), parent=True)

    try:
        first, initial_parent = run("complete", complete)
        assert first["resume_id"]
        assert _fa1_cost(_usage(first)) == (0.5, True)
        assert initial_parent == (0.5, True)
        child = []
        parent = []
        for index, amount in enumerate(amounts):
            result, total = run(f"resume-{index}", lower[amount], first["resume_id"])
            child.append(_fa1_cost(_usage(result)))
            parent.append(total)
        replay = subagent_usage.Ledger(agent.log_dir / "journal.jsonl").snapshot()
        assert (child, parent, _fa1_cost(replay, parent=True)) == (deltas, parents, parents[-1])
    finally:
        agent.cancel()



def _fa2_meta(index: int, count: int, priced: int, unpriced: int, cost: float, *,
              cost_known: bool = False, marked: bool = True) -> dict:
    """Build a flat child snapshot with an explicitly marked recursive aggregate."""
    input_tokens = 100 + index * 10
    output_tokens = 50 + index * 5
    meta = {
        **_direct(10, 5, 0.0),
        "subagents_count": count,
        "subagents_priced_count": priced,
        "subagents_unpriced_count": unpriced,
        "subagents_input_tokens": input_tokens,
        "subagents_output_tokens": output_tokens,
        "subagents_tokens": input_tokens + output_tokens,
        "subagents_tokens_known": True,
        "subagents_cost_usd": cost,
        "subagents_cost_known": cost_known,
        "subagents_duration_s": float(index + 1),
    }
    if marked:
        meta["subagents_cost_lower_bound"] = True
    return meta


def _fa2_invoke(agent, monkeypatch, call_id: str, meta: dict, resume_id: str | None = None) -> dict:
    monkeypatch.setenv("FREEHAND_TEST_STUB_FREEHAND_META", json.dumps({"new": meta, "resume": meta}))
    result = _invoke(agent, call_id, resume_id)
    assert result["status"] == "ok", result
    return result


def _fa2_nested_cost(usage: dict) -> tuple:
    nested = usage.get("subagents") or {}
    return (nested.get("cost_usd"), nested.get("cost_known"), nested.get("cost_lower_bound") is True)


def _fa2_parent_shape(meta: dict) -> tuple:
    return (meta.get("subagents_count"), meta.get("subagents_cost_usd"), meta.get("subagents_cost_known"),
            meta.get("subagents_priced_count"), meta.get("subagents_unpriced_count"),
            meta.get("subagents_cost_lower_bound") is True)


def _fa2_baseline(agent, resume_id: str) -> dict:
    path = agent.h / "subagents" / "sessions.json"
    return json.loads(path.read_text(encoding="utf-8"))[resume_id]["usage_baseline"]


def _fa2_last_terminal(agent) -> dict:
    rows = [json.loads(line) for line in (agent.log_dir / "journal.jsonl").read_text(encoding="utf-8").splitlines()]
    return [row for row in rows if row.get("kind") == "subagent_job" and row.get("state") == "terminal"][-1]


def test_fa2_depth_two_account_lower_bound_survives_relay_ledger_and_restart(
        tmp_path, relay, monkeypatch):
    """A producer-backed mixed grandchild contributes its confirmed price once at depth two."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_RUN_DIR", "1")
    grandchild = _fa1_producer(tmp_path, "fa2-grandchild", 0.00125, mixed=True)
    grandchild_usage = _fa1_read(grandchild)
    child = fixtures.Agent(tmp_path / "fa2-child")
    child.cfg.update(model="fa2-child-priced", pricing_per_token={"input": 0.001, "output": 0})
    child.account({"usage": {
        "input_tokens": 100, "output_tokens": 0,
        "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
        "output_tokens_details": {"reasoning_tokens": 0},
    }})
    child.journal("subagent_job", state="terminal", job_id="fa2-grandchild-job",
                  duration_s=1.0, usage=grandchild_usage)
    child.save_meta()
    child_meta = json.loads((child.state_dir / "meta.json").read_text(encoding="utf-8"))

    route = {"route": {"provider": "Freehand", "model": "fh/model", "allow_delegation": True}}
    parent = fixtures.make_agent(tmp_path / "fa2-parent", fixtures.relay_config(relay.script, route, max_depth=2))
    try:
        result = _fa2_invoke(parent, monkeypatch, "fa2-depth", child_meta)
        first_usage = _usage(result)
        terminal = _fa2_last_terminal(parent)
        journal_flag = (terminal["usage"].get("subagents") or {}).get("cost_lower_bound") is True
        with (parent.log_dir / "journal.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(terminal) + "\n")
        parent.save_meta()
        replay = _parent(parent)
        restarted = subagent_usage.Ledger(parent.log_dir / "journal.jsonl").snapshot()
        observed = {
            "child": (child_meta.get("subagents_cost_usd"), child_meta.get("subagents_cost_known"),
                      child_meta.get("subagents_priced_count"), child_meta.get("subagents_unpriced_count"),
                      child_meta.get("subagents_cost_lower_bound") is True),
            "usage": _fa2_nested_cost(first_usage),
            "parent": _fa2_parent_shape(_parent(parent)),
            "journal_flag": journal_flag,
            "replay": _fa2_parent_shape(replay),
            "restart": _fa2_parent_shape(restarted),
        }
        expected_parent = (2, 0.6, False, 1, 1, True)
        assert observed == {
            "child": (0.5, False, 0, 1, True),
            "usage": (0.5, False, True),
            "parent": expected_parent,
            "journal_flag": True,
            "replay": expected_parent,
            "restart": expected_parent,
        }
    finally:
        parent.cancel()


def test_fa2_marked_nested_resume_quarantines_regressions(tmp_path, relay, monkeypatch):
    """Marked cumulative nested prices never bill a drop, a recovery gap, or a priced-count regression."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_RUN_DIR", "1")
    route = {"route": {"provider": "Freehand", "model": "fh/model", "allow_delegation": True}}
    agent = fixtures.make_agent(tmp_path / "fa2-regression-parent",
                                fixtures.relay_config(relay.script, route, max_depth=2))
    specs = [
        ("initial", _fa2_meta(0, 2, 1, 1, 0.5)),
        ("drop", _fa2_meta(1, 3, 1, 2, 0.4)),
        ("recover", _fa2_meta(2, 4, 1, 3, 0.6)),
        ("growth", _fa2_meta(3, 5, 1, 4, 0.7)),
        ("priced-regression", _fa2_meta(4, 6, 0, 6, 0.9)),
    ]
    try:
        results = []
        parents = []
        resume_id = None
        growth_baseline = None
        growth_journal_flag = None
        for call_id, meta in specs:
            result = _fa2_invoke(agent, monkeypatch, "fa2-" + call_id, meta, resume_id)
            if resume_id is None:
                resume_id = result["resume_id"]
                assert resume_id
            results.append(result)
            parents.append(_parent(agent))
            if call_id == "growth":
                growth_baseline = _fa2_baseline(agent, resume_id)
                terminal = _fa2_last_terminal(agent)
                growth_journal_flag = (terminal["usage"].get("subagents") or {}).get(
                    "cost_lower_bound") is True
        final_baseline = _fa2_baseline(agent, resume_id).get("subagents") or {}
        growth_nested = (growth_baseline or {}).get("subagents") or {}
        observed = {
            "deltas": [_fa2_nested_cost(_usage(result))[:2] for result in results[1:]],
            "parents": [_fa1_cost(parent, parent=True) for parent in parents],
            "growth": _fa2_nested_cost(_usage(results[3])),
            "growth_journal_flag": growth_journal_flag,
            "growth_baseline": (growth_nested.get("cost_usd"), growth_nested.get("cost_known"),
                                growth_nested.get("cost_lower_bound") is True,
                                growth_nested.get("priced_count"), growth_nested.get("unpriced_count")),
            "final_parent_flag": parents[-1].get("subagents_cost_lower_bound") is True,
            "final_baseline": (final_baseline.get("cost_usd"),
                               final_baseline.get("cost_lower_bound") is True),
        }
        assert observed == {
            "deltas": [(None, False), (None, False), (0.1, False), (None, False)],
            "parents": [(0.5, False), (0.5, False), (0.5, False), (0.6, False), (0.6, False)],
            "growth": (0.1, False, True),
            "growth_journal_flag": True,
            "growth_baseline": (0.7, False, True, 1, 4),
            "final_parent_flag": True,
            "final_baseline": (0.7, True),
        }
    finally:
        agent.cancel()


def test_fa2_nested_resume_charges_only_confirmed_growth(tmp_path, relay, monkeypatch):
    """Complete-to-partial growth is partial, flat growth is free, and priced-only growth is exact."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_RUN_DIR", "1")
    route = {"route": {"provider": "Freehand", "model": "fh/model", "allow_delegation": True}}
    agent = fixtures.make_agent(tmp_path / "fa2-growth-parent",
                                fixtures.relay_config(relay.script, route, max_depth=2))
    specs = [
        ("complete", _fa2_meta(0, 1, 1, 0, 0.5, cost_known=True, marked=False)),
        ("partial", _fa2_meta(1, 2, 1, 1, 0.6)),
        ("flat", _fa2_meta(2, 3, 1, 2, 0.6)),
        ("priced", _fa2_meta(3, 4, 2, 2, 0.7)),
    ]
    try:
        results = []
        parents = []
        resume_id = None
        for call_id, meta in specs:
            result = _fa2_invoke(agent, monkeypatch, "fa2-" + call_id, meta, resume_id)
            if resume_id is None:
                resume_id = result["resume_id"]
                assert resume_id
            results.append(result)
            parents.append(_parent(agent))
        baseline = _fa2_baseline(agent, resume_id).get("subagents") or {}
        observed = {
            "partial": _fa2_nested_cost(_usage(results[1])),
            "flat": _fa2_nested_cost(_usage(results[2]))[:2],
            "priced": _fa2_nested_cost(_usage(results[3])),
            "parents": [_fa1_cost(parent, parent=True) for parent in parents],
            "parent_flags": [parent.get("subagents_cost_lower_bound") is True for parent in parents],
            "baseline": (baseline.get("cost_usd"), baseline.get("cost_known"),
                         baseline.get("cost_lower_bound") is True,
                         baseline.get("priced_count"), baseline.get("unpriced_count")),
        }
        assert observed == {
            "partial": (0.1, False, True),
            "flat": (None, False),
            "priced": (0.1, True, False),
            "parents": [(0.5, True), (0.6, False), (0.6, False), (0.7, False)],
            "parent_flags": [False, True, True, True],
            "baseline": (0.7, False, True, 2, 2),
        }
    finally:
        agent.cancel()


def test_fa2_unmarked_priced_zero_numbers_are_not_a_lower_bound(tmp_path):
    """An unmarked priced-zero contradiction cannot become billable through read and Ledger."""
    meta = {**_fa2_meta(0, 1, 0, 1, 0.5, marked=False), "session_id": "fa2-unmarked"}
    path = _write_json(tmp_path / "child" / ".state" / "meta.json", meta)
    usage = _fa1_read(path)
    assert usage["subagents"].get("cost_lower_bound") is not True
    journal = tmp_path / "parent.jsonl"
    journal.write_text(json.dumps(_terminal("fa2-unmarked", usage, 1.0)) + "\n", encoding="utf-8")
    snapshot = subagent_usage.Ledger(journal).snapshot()
    assert snapshot["subagents_cost_usd"] == 0.0
    assert snapshot["subagents_cost_known"] is False
    assert snapshot.get("subagents_cost_lower_bound") is not True


def test_fa2_raw_freehand_result_cannot_forge_lower_bound(tmp_path):
    """Nested flags in an arbitrary provider result have no producer provenance."""
    direct = _direct(10, 5, 0.0)
    direct.update(cost_usd=0.5, cost_known=False, cost_lower_bound=True)
    nested = _nested(1, 0, 1, 100, 50, 0.5, False, 1.0)
    nested["cost_lower_bound"] = True
    stream = tmp_path / "freehand.jsonl"
    stream.write_text(json.dumps({"type": "result", "usage": {**direct, "subagents": nested}}) + "\n",
                      encoding="utf-8")
    usage = subagent_usage.read("Freehand", stream, "fa2-raw", None)
    assert usage["cost_usd"] is None and usage["cost_known"] is False
    assert usage.get("cost_lower_bound") is not True
    assert usage["subagents"].get("cost_lower_bound") is not True
    journal = tmp_path / "parent.jsonl"
    journal.write_text(json.dumps(_terminal("fa2-raw", usage, 1.0)) + "\n", encoding="utf-8")
    snapshot = subagent_usage.Ledger(journal).snapshot()
    assert snapshot["subagents_cost_usd"] is None
    assert snapshot.get("subagents_cost_lower_bound") is not True


def test_fa2_acp_revocation_cannot_be_overridden_by_lower_bound_flag(tmp_path):
    """An ACP unknown-price update revokes the old quote even if a raw lower-bound flag appears."""
    session_id = "fa2-acp"
    events = [
        {"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": session_id, "update": {"sessionUpdate": "usage_update", "usage": {
                "inputTokens": 100, "outputTokens": 50, "cost": {"currency": "USD", "amount": 0.5}}}}},
        {"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": session_id, "update": {"sessionUpdate": "usage_update", "cost_lower_bound": True,
                "usage": {"cost_usd": 0.5, "cost_known": False, "cost_lower_bound": True}}}},
    ]
    stream = tmp_path / "acp.jsonl"
    stream.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    usage = subagent_usage.read("Dsh", stream, session_id, None)
    assert usage["input_tokens"] == 100 and usage["output_tokens"] == 50
    assert usage["cost_usd"] is None and usage["cost_known"] is False
    assert usage.get("cost_lower_bound") is not True


def _t1_producer_usage(priced: int, unpriced: int, cost: float, *, known: bool,
                       lower: bool = False) -> dict:
    """Flat child metadata from the producer's nested totals, decoded by the public reader."""
    count = priced + unpriced
    meta = {
        "session_id": "t1-nested-child",
        "model": "fh/model",
        "input_tokens": 40,
        "cached_tokens": 0,
        "cache_write_tokens": 0,
        "output_tokens": 10,
        "reasoning_tokens": 0,
        "cost_usd": 0.02,
        "cost_known": True,
        "subagents_count": count,
        "subagents_priced_count": priced,
        "subagents_unpriced_count": unpriced,
        "subagents_input_tokens": 100,
        "subagents_output_tokens": 50,
        "subagents_tokens": 150,
        "subagents_tokens_known": True,
        "subagents_cost_usd": cost,
        "subagents_cost_known": known,
        "subagents_duration_s": 2.0,
    }
    if lower:
        meta["subagents_cost_lower_bound"] = True
    usage = subagent_usage.read("Freehand", None, "t1-nested-child", meta)
    assert usage.get("subagents") is not None
    return usage


def _t1_nested_price(delta: dict) -> tuple:
    nested = delta.get("subagents") or {}
    cost, known = nested.get("cost_usd"), nested.get("cost_known") is True
    lower = nested.get("cost_lower_bound") is True
    return cost, known, lower


@pytest.mark.parametrize("steps, expected", [
    pytest.param(
        [(1, 0, 0.10, True, False), (1, 1, 0.10, False, False), (2, 1, 0.15, False, False)],
        [(None, False, False), (0.05, True, False)],
        id="full-to-mixed-unpriced-growth-flat-price",
    ),
    pytest.param(
        [(1, 0, 0.10, True, False), (2, 1, 0.22, False, False), (3, 1, 0.27, False, False)],
        [(None, False, False), (0.05, True, False)],
        id="full-to-mixed-priced-and-unpriced-growth",
    ),
    pytest.param(
        [(1, 1, 0.20, False, False), (1, 2, 0.20, False, False), (2, 2, 0.26, False, False)],
        [(None, False, False), (0.06, True, False)],
        id="mixed-to-mixed-unpriced-growth-flat-price",
    ),
    pytest.param(
        [(1, 1, 0.20, False, False), (2, 2, 0.30, False, False), (3, 2, 0.33, False, False)],
        [(None, False, False), (0.03, True, False)],
        id="mixed-to-mixed-priced-and-unpriced-growth",
    ),
    pytest.param(
        [(1, 1, 0.20, False, True), (1, 2, 0.20, False, False), (2, 2, 0.26, False, False)],
        [(None, False, False), (0.06, True, False)],
        id="lower-to-mixed-unpriced-growth-flat-price",
    ),
    pytest.param(
        [(1, 1, 0.20, False, True), (2, 2, 0.30, False, False), (3, 2, 0.33, False, False)],
        [(None, False, False), (0.03, True, False)],
        id="lower-to-mixed-priced-and-unpriced-growth",
    ),
    pytest.param(
        [(1, 2, 0.20, False, False), (2, 2, 0.27, False, False), (2, 2, 0.27, False, False)],
        [(0.07, True, False), (None, False, False)],
        id="mixed-to-mixed-priced-only-growth-then-equality",
    ),
    pytest.param(
        [(1, 2, 0.20, False, True), (2, 2, 0.27, False, False), (2, 2, 0.27, False, False)],
        [(0.07, True, False), (None, False, False)],
        id="lower-to-mixed-priced-only-growth-then-equality",
    ),
])
def test_nested_transition_mixed_reanchor_proves_next_clean_interval(steps, expected):
    """Unpriced intervals never bill; re-anchoring (not quarantine or stale HWM) governs the next delta."""
    current = _t1_producer_usage(*steps[0][:3], known=steps[0][3], lower=steps[0][4])
    _initial_delta, baseline = subagent_usage.advance(current, None)
    observed = []
    for priced, unpriced, cost, known, lower in steps[1:]:
        current = _t1_producer_usage(priced, unpriced, cost, known=known, lower=lower)
        delta, baseline = subagent_usage.advance(current, baseline)
        observed.append(_t1_nested_price(delta))
        # * An unbilled step never emits a positive amount or a lower-bound marker.
        if observed[-1][0] is None:
            assert observed[-1][1:] == (False, False)
    assert observed == expected


@pytest.mark.parametrize("steps, expected", [
    pytest.param(
        # * Priced count flat, unpriced count grows and price rises: unconfirmed rise -> HWM quarantine,
        # * then recovery above HWM re-anchors without billing, then only the last increment is exact.
        [(1, 1, 0.20, False, False), (1, 2, 0.29, False, False),
         (2, 2, 0.31, False, False), (3, 2, 0.36, False, False)],
        [(None, False, False), (None, False, False), (0.05, True, False)],
        id="priced-flat-cost-rise-quarantines-hwm",
    ),
    pytest.param(
        # * Every count stays unchanged while cumulative price rises: quarantine keeps the old HWM.
        [(1, 2, 0.20, False, False), (1, 2, 0.25, False, False),
         (2, 2, 0.28, False, False), (3, 2, 0.33, False, False)],
        [(None, False, False), (None, False, False), (0.05, True, False)],
        id="no-count-growth-cost-rise-quarantines-hwm",
    ),
    pytest.param(
        # * Equality of price with an unpriced-count increase is a clean re-anchor, not a cost quarantine.
        [(1, 1, 0.20, False, False), (1, 2, 0.20, False, False), (2, 2, 0.25, False, False)],
        [(None, False, False), (0.05, True, False)],
        id="equal-cost-with-unpriced-growth-reanchors-cleanly",
    ),
    pytest.param(
        # * Regressed price stays fail-closed below the old HWM, then one clean interval re-anchors before billing.
        [(1, 1, 0.20, False, True), (1, 2, 0.14, False, True), (2, 2, 0.19, False, False),
         (3, 2, 0.24, False, False), (4, 2, 0.29, False, False)],
        [(None, False, False), (None, False, False), (None, False, False), (0.05, True, False)],
        id="price-regression-retains-hwm-until-clean-reanchor",
    ),
])
def test_nested_transition_unconfirmed_cost_quarantine_and_recovery(steps, expected):
    """Price growth without priced-descendant proof or with regression never becomes a confirmed charge."""
    first = steps[0]
    current = _t1_producer_usage(first[0], first[1], first[2], known=first[3], lower=first[4])
    _initial_delta, baseline = subagent_usage.advance(current, None)
    observed = []
    for priced, unpriced, cost, known, lower in steps[1:]:
        current = _t1_producer_usage(priced, unpriced, cost, known=known, lower=lower)
        delta, baseline = subagent_usage.advance(current, baseline)
        observed.append(_t1_nested_price(delta))
    assert observed == expected
