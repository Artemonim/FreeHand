"""Provider usage readers accept the measured wire shapes without inventing a free price."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from freehand.runtime import subagent_usage


def _write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


def _lines(*events: dict) -> bytes:
    return ("\n".join(json.dumps(event) for event in events) + "\n").encode("utf-8")


def test_usage_read_provider_shapes_and_unknown_cost(tmp_path):
    """Independent totals over Codex, Cursor, Claude, Pi and Freehand artifacts keep unknown prices unknown."""
    codex = _write(tmp_path / "codex.jsonl", _lines(
        {"type": "turn.started"},
        {"type": "turn.completed", "usage": {
            "input_tokens": 120, "cached_input_tokens": 30, "output_tokens": 40, "reasoning_output_tokens": 12}},
    ))
    usage = subagent_usage.read("Codex", codex, "sid", None)
    assert usage["input_tokens"] == 120 and usage["cached_tokens"] == 30
    assert usage["cache_write_tokens"] is None and usage["output_tokens"] == 40
    assert usage["reasoning_tokens"] == 12 and usage["usage_known"] is True
    assert usage["cost_usd"] is None and usage["cost_known"] is False
    assert usage["source"] == "codex.turn.completed"

    cursor = _write(tmp_path / "cursor.jsonl", _lines(
        {"type": "system", "subtype": "init"},
        {"type": "result", "usage": {
            "inputTokens": 100, "cacheReadTokens": 20, "cacheWriteTokens": 5, "outputTokens": 40}},
    ))
    usage = subagent_usage.read("Cursor", cursor, "sid", None)
    assert usage["input_tokens"] == 100 + 20 + 5
    assert usage["cached_tokens"] == 20 and usage["cache_write_tokens"] == 5
    assert usage["output_tokens"] == 40 and usage["usage_known"] is True
    assert usage["cost_usd"] is None and usage["cost_known"] is False

    claude_record = {"type": "result", "total_cost_usd": 0.25, "modelUsage": {
        "claude-opus-5-5": {"inputTokens": 100, "cacheReadInputTokens": 20, "cacheCreationInputTokens": 5,
                            "outputTokens": 40},
        "claude-haiku-4-5": {"inputTokens": 10, "cacheReadInputTokens": 2, "cacheCreationInputTokens": 1,
                             "outputTokens": 8},
    }}
    claude_text = json.dumps([{"type": "system", "subtype": "init"}, claude_record], indent=2)
    claude = _write(tmp_path / "claude.json", b"\xef\xbb\xbf" + claude_text.encode("utf-8"))
    usage = subagent_usage.read("Claude", claude, "sid", None)
    assert usage["input_tokens"] == (100 + 20 + 5) + (10 + 2 + 1)
    assert usage["cached_tokens"] == 22 and usage["cache_write_tokens"] == 6
    assert usage["output_tokens"] == 48 and usage["usage_known"] is True
    assert usage["cost_usd"] == 0.25 and usage["cost_known"] is True
    assert usage["source"] == "claude.result"

    claude_no_price = _write(tmp_path / "claude-no-price.json", _lines({**claude_record, "total_cost_usd": None}))
    usage = subagent_usage.read("Claude", claude_no_price, "sid", None)
    assert usage["input_tokens"] == 138 and usage["output_tokens"] == 48
    assert usage["cost_usd"] is None and usage["cost_known"] is False

    pi = _write(tmp_path / "pi.jsonl", _lines(
        {"type": "session", "id": "sid"},
        {"type": "message_end", "message": {"role": "assistant", "usage": {
            "input": 10, "cacheRead": 2, "cacheWrite": 1, "output": 5, "cost": {"total": 0.01}}}},
        {"type": "message_end", "message": {"role": "assistant", "usage": {
            "input": 20, "cacheRead": 0, "cacheWrite": 0, "output": 7, "cost": {"total": 0.02}}}},
    ))
    usage = subagent_usage.read("Pi", pi, "sid", None)
    assert usage["input_tokens"] == (10 + 2 + 1) + (20 + 0 + 0)
    assert usage["cached_tokens"] == 2 and usage["cache_write_tokens"] == 1
    assert usage["output_tokens"] == 12 and usage["usage_known"] is True
    assert abs(usage["cost_usd"] - 0.03) < 1e-12 and usage["cost_known"] is True
    assert usage["source"] == "pi.message_end"

    pi_no_cost = _write(tmp_path / "pi-no-cost.jsonl", _lines(
        {"type": "message_end", "message": {"role": "assistant", "usage": {
            "input": 10, "cacheRead": 0, "cacheWrite": 0, "output": 5}}},
    ))
    usage = subagent_usage.read("Pi", pi_no_cost, "sid", None)
    assert usage["input_tokens"] == 10 and usage["output_tokens"] == 5 and usage["usage_known"] is True
    assert usage["cost_usd"] is None and usage["cost_known"] is False

    freehand_jsonl = _write(tmp_path / "freehand.jsonl", _lines(
        {"type": "result", "usage": {
            "input_tokens": 15, "cached_tokens": 0, "cache_write_tokens": 0, "output_tokens": 5,
            "reasoning_tokens": 0, "cost_usd": 0.01, "cost_known": True}},
    ))
    child = tmp_path / "child" / ".state" / "meta.json"
    child.parent.mkdir(parents=True)
    child.write_text(json.dumps({
        "input_tokens": 100, "cached_tokens": 20, "cache_write_tokens": 0, "output_tokens": 30,
        "reasoning_tokens": 7, "cost_usd": 0.10, "cost_known": True,
    }), encoding="utf-8")
    usage = subagent_usage.read("Freehand", freehand_jsonl, "sid", child)
    assert usage["input_tokens"] == 100 and usage["cached_tokens"] == 20
    assert usage["output_tokens"] == 30 and usage["reasoning_tokens"] == 7
    assert usage["cost_usd"] == 0.10 and usage["cost_known"] is True
    assert usage["source"] == "freehand.meta"

    legacy = _write(tmp_path / "freehand-legacy.jsonl", _lines(
        {"type": "result", "usage": {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0}},
    ))
    usage = subagent_usage.read("Freehand", legacy, "sid", None)
    assert usage["cost_usd"] is None and usage["cost_known"] is False
    assert usage["input_tokens"] == 0 and usage["output_tokens"] == 0 and usage["usage_known"] is True

    missing_price = subagent_usage.normalize({"input_tokens": 5, "output_tokens": 6})
    assert missing_price["cost_usd"] is None and missing_price["cost_known"] is False
    explicit_unknown = subagent_usage.normalize({"input_tokens": 5, "output_tokens": 6, "cost_usd": 0,
                                                 "cost_known": False})
    assert explicit_unknown["cost_usd"] is None and explicit_unknown["cost_known"] is False


def test_usage_read_optional_cache_fields_keep_available_tokens(tmp_path):
    """Streams that omit cache keys still expose input/output and their own known price."""
    pi = _write(tmp_path / "pi-optional.jsonl", _lines(
        {"type": "message_end", "message": {"role": "assistant", "usage": {"input": 10, "output": 5}}},
    ))
    usage = subagent_usage.read("Pi", pi, "sid", None)
    assert usage["input_tokens"] == 10 and usage["output_tokens"] == 5
    assert usage["usage_known"] is True
    assert usage["cost_usd"] is None and usage["cost_known"] is False

    claude = _write(tmp_path / "claude-optional.json", _lines({
        "type": "result", "total_cost_usd": 0.25,
        "modelUsage": {"claude-opus-5-5": {"inputTokens": 100, "outputTokens": 40}},
    }))
    usage = subagent_usage.read("Claude", claude, "sid", None)
    assert usage["input_tokens"] == 100 and usage["output_tokens"] == 40
    assert usage["usage_known"] is True
    assert usage["cost_usd"] == 0.25 and usage["cost_known"] is True


def _acp_update(session_id: str | None, **update: object) -> dict:
    params = {"update": {"sessionUpdate": "usage_update", **update}}
    if session_id is not None:
        params["sessionId"] = session_id
    return {"jsonrpc": "2.0", "method": "session/update", "params": params}


def test_codex_usage_sums_all_turn_completed_events(tmp_path):
    """Every Codex turn.completed contributes to the total; a missing required counter stays unknown."""
    codex = _write(tmp_path / "codex-turns.jsonl", _lines(
        {"type": "turn.started"},
        {"type": "turn.completed", "usage": {
            "input_tokens": 100, "cached_input_tokens": 20, "output_tokens": 30,
            "reasoning_output_tokens": 5}},
        {"type": "turn.completed", "usage": {"input_tokens": 50, "output_tokens": 10}},
    ))
    usage = subagent_usage.read("Codex", codex, "sid", None)
    assert usage["input_tokens"] == 150 and usage["output_tokens"] == 40
    assert usage["cached_tokens"] == 20 and usage["reasoning_tokens"] == 5
    assert usage["cache_write_tokens"] is None and usage["usage_known"] is True
    assert usage["cost_usd"] is None and usage["cost_known"] is False
    assert usage["source"] == "codex.turn.completed"

    missing_output = _write(tmp_path / "codex-missing-output.jsonl", _lines(
        {"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 30}},
        {"type": "turn.completed", "usage": {"input_tokens": 50}},
    ))
    usage = subagent_usage.read("Codex", missing_output, "sid", None)
    assert usage["input_tokens"] == 150 and usage["output_tokens"] is None
    assert usage["usage_known"] is False and usage["cost_known"] is False
    assert usage["source"] == "codex.turn.completed"

    missing_input = _write(tmp_path / "codex-missing-input.jsonl", _lines(
        {"type": "turn.completed", "usage": {"output_tokens": 30}},
        {"type": "turn.completed", "usage": {"input_tokens": 50, "output_tokens": 10}},
    ))
    usage = subagent_usage.read("Codex", missing_input, "sid", None)
    assert usage["input_tokens"] is None and usage["output_tokens"] == 40
    assert usage["usage_known"] is False and usage["cost_known"] is False


@pytest.mark.parametrize(("provider", "source"), [("Dsh", "dsh.acp"), ("Kimi", "kimi.acp")])
def test_acp_usage_snapshots_ignore_used_size_filter_session_and_keep_last_usd_price(
        tmp_path, provider, source):
    """ACP usage snapshots keep cumulative counters and the last USD price; context occupancy is not usage."""
    path = _write(tmp_path / f"{provider.lower()}-snapshots.jsonl", _lines(
        _acp_update("sid", used=1000, size=4096),
        _acp_update("sid", usage={"inputTokens": 100, "cachedReadTokens": 20, "outputTokens": 10,
                                  "cost": {"currency": "USD", "amount": 0.05}}),
        _acp_update("sid", usage={"outputTokens": 30}),
        _acp_update("sid", usage={"cost": {"currency": "EUR", "amount": 9.5}}),
        _acp_update("sid", usage={"cost_usd": "1.00"}),
        _acp_update("sid", usage={"cost_usd": -1}),
        _acp_update("foreign", usage={"inputTokens": 999, "outputTokens": 999, "cost_usd": 9}),
        _acp_update(None, usage={"inputTokens": 888, "outputTokens": 888, "cost_usd": 8}),
    ))
    usage = subagent_usage.read(provider, path, "sid", None)
    assert usage["input_tokens"] == 100 and usage["cached_tokens"] == 20
    assert usage["output_tokens"] == 30 and usage["usage_known"] is True
    assert usage["cache_write_tokens"] is None and usage["reasoning_tokens"] is None
    assert abs(usage["cost_usd"] - 0.05) < 1e-12 and usage["cost_known"] is True
    assert usage["source"] == source

    occupancy = _write(tmp_path / f"{provider.lower()}-used-size.jsonl", _lines(
        _acp_update("sid", used=4000, size=200000),
    ))
    usage = subagent_usage.read(provider, occupancy, "sid", None)
    assert usage["usage_known"] is False and usage["cost_known"] is False
    assert usage["input_tokens"] is None and usage["output_tokens"] is None


def test_acp_terminal_result_tokens_take_priority_and_preserve_update_price(tmp_path):
    """Terminal prompt tokens replace any stale snapshot counters while a prior USD update price survives."""
    snapshot = {"inputTokens": 100, "cachedReadTokens": 20, "thoughtTokens": 7, "outputTokens": 10,
                "cost": {"currency": "USD", "amount": 0.04}}
    path = _write(tmp_path / "dsh-terminal.jsonl", _lines(
        _acp_update("sid", usage=snapshot),
        {"jsonrpc": "2.0", "id": 7, "method": "session/fs/read", "params": {"sessionId": "sid"}},
        {"jsonrpc": "2.0", "id": 7, "result": {
            "stopReason": "end_turn", "usage": {"inputTokens": 999, "outputTokens": 999}}},
        {"jsonrpc": "2.0", "id": 3, "method": "session/prompt", "params": {"sessionId": "sid"}},
        {"jsonrpc": "2.0", "id": 3, "result": {
            "stopReason": "end_turn", "usage": {"inputTokens": 120, "outputTokens": 40}}},
    ))
    usage = subagent_usage.read("Dsh", path, "sid", None)
    assert usage["input_tokens"] == 120 and usage["output_tokens"] == 40
    assert usage["cached_tokens"] is None and usage["reasoning_tokens"] is None
    assert abs(usage["cost_usd"] - 0.04) < 1e-12 and usage["cost_known"] is True
    assert usage["source"] == "dsh.acp"

    stop_only = _write(tmp_path / "dsh-stop-only.jsonl", _lines(
        _acp_update("sid", usage=snapshot),
        {"jsonrpc": "2.0", "id": 3, "method": "session/prompt", "params": {"sessionId": "sid"}},
        {"jsonrpc": "2.0", "id": 3, "result": {"stopReason": "end_turn"}},
    ))
    usage = subagent_usage.read("Dsh", stop_only, "sid", None)
    assert usage["input_tokens"] == 100 and usage["output_tokens"] == 10
    assert usage["cached_tokens"] == 20 and usage["reasoning_tokens"] == 7
    assert abs(usage["cost_usd"] - 0.04) < 1e-12 and usage["cost_known"] is True

    override = _write(tmp_path / "dsh-cost-override.jsonl", _lines(
        _acp_update("sid", usage=snapshot),
        {"jsonrpc": "2.0", "id": 3, "result": {
            "stopReason": "end_turn", "usage": {"inputTokens": 120, "outputTokens": 40}, "cost_usd": 0.09}},
    ))
    usage = subagent_usage.read("Dsh", override, "sid", None)
    assert usage["input_tokens"] == 120 and usage["output_tokens"] == 40
    assert abs(usage["cost_usd"] - 0.09) < 1e-12 and usage["cost_known"] is True

    bound = _write(tmp_path / "dsh-bound-prompt.jsonl", _lines(
        _acp_update("sid", usage={"inputTokens": 1, "outputTokens": 1}),
        {"jsonrpc": "2.0", "id": 5, "result": {
            "stopReason": "end_turn", "usage": {"inputTokens": 999, "outputTokens": 999}}},
        {"jsonrpc": "2.0", "id": 9, "result": {
            "stopReason": "end_turn", "usage": {"inputTokens": 150, "outputTokens": 50}}},
    ))
    usage = subagent_usage.read("Dsh", bound, "sid", None, prompt_id=9)
    assert usage["input_tokens"] == 150 and usage["output_tokens"] == 50


@pytest.mark.parametrize("location", ["usage", "update"])
def test_acp_explicit_cost_unknown_revokes_prior_usd_price(tmp_path, location):
    """An explicit unknown price clears an earlier USD quote without discarding reported tokens."""
    update = (_acp_update("sid", usage={"cost_known": False}) if location == "usage"
              else _acp_update("sid", cost_known=False))
    path = _write(tmp_path / f"dsh-unknown-{location}.jsonl", _lines(
        _acp_update("sid", usage={"inputTokens": 100, "outputTokens": 20, "cost_usd": 0.05}),
        update,
    ))
    usage = subagent_usage.read("Dsh", path, "sid", None)
    assert usage["input_tokens"] == 100 and usage["output_tokens"] == 20
    assert usage["usage_known"] is True
    assert usage["cost_usd"] is None and usage["cost_known"] is False


def test_report_fallback_lowercase_uppercase_conflict_and_independent_gap_fill(tmp_path):
    """The verified relay report fills only missing counters; conflicts stay unknown and zeros are kept."""
    incomplete = _write(tmp_path / "codex-incomplete.jsonl", _lines(
        {"type": "turn.completed", "usage": {"input_tokens": 10}},
    ))
    usage = subagent_usage.read("Codex", incomplete, "sid", None, report={
        "usage_output_tokens": 5, "usage_cost_usd": 0.03, "usage_cost_known": True})
    assert usage["input_tokens"] == 10 and usage["output_tokens"] == 5
    assert abs(usage["cost_usd"] - 0.03) < 1e-12 and usage["cost_known"] is True
    assert usage["usage_known"] is True

    usage = subagent_usage.read("Codex", incomplete, "sid", None, report={
        "USAGE_OUTPUT_TOKENS": 5, "USAGE_COST_USD": 0.04, "USAGE_COST_KNOWN": True})
    assert usage["output_tokens"] == 5 and abs(usage["cost_usd"] - 0.04) < 1e-12
    assert usage["cost_known"] is True and usage["usage_known"] is True

    usage = subagent_usage.read("Codex", incomplete, "sid", None, report={
        "usage_output_tokens": 5, "USAGE_OUTPUT_TOKENS": 6,
        "usage_cached_tokens": 4, "USAGE_REASONING_TOKENS": 2,
        "usage_cost_usd": 0.03, "usage_cost_known": True})
    assert usage["output_tokens"] is None and usage["usage_known"] is False
    assert usage["cached_tokens"] == 4 and usage["reasoning_tokens"] == 2
    assert abs(usage["cost_usd"] - 0.03) < 1e-12 and usage["cost_known"] is True

    complete = _write(tmp_path / "pi-complete.jsonl", _lines(
        {"type": "message_end", "message": {"role": "assistant", "usage": {
            "input": 10, "output": 5, "cost": {"total": 0.01}}}},
    ))
    usage = subagent_usage.read("Pi", complete, "sid", None, report={
        "usage_cached_tokens": 3, "USAGE_REASONING_TOKENS": 2,
        "usage_cost_usd": 0.09, "usage_cost_known": True})
    assert usage["cached_tokens"] == 3 and usage["reasoning_tokens"] == 2
    assert usage["input_tokens"] == 10 and usage["output_tokens"] == 5
    assert abs(usage["cost_usd"] - 0.01) < 1e-12 and usage["cost_known"] is True
    assert usage["usage_known"] is True

    zeros = _write(tmp_path / "pi-zeros.jsonl", _lines(
        {"type": "message_end", "message": {"role": "assistant", "usage": {
            "input": 10, "cacheRead": 0, "cacheWrite": 0, "output": 5, "cost": {"total": 0}}}},
    ))
    usage = subagent_usage.read("Pi", zeros, "sid", None, report={
        "usage_cached_tokens": 9, "usage_cache_write_tokens": 8,
        "usage_cost_usd": 0.07, "usage_cost_known": True})
    assert usage["cached_tokens"] == 0 and usage["cache_write_tokens"] == 0
    assert usage["cost_usd"] == 0 and usage["cost_known"] is True

    usage = subagent_usage.read("Codex", incomplete, "sid", None, report={
        "usage_output_tokens": 5, "usage_cost_usd": 0.07, "USAGE_COST_KNOWN": False})
    assert usage["output_tokens"] == 5 and usage["usage_known"] is True
    assert usage["cost_usd"] is None and usage["cost_known"] is False


def test_report_fallback_preserves_freehand_legacy_ambiguous_zero(tmp_path):
    """A Freehand report with no explicit cost flag keeps zero ambiguous; other providers accept a free price."""
    freehand = _write(tmp_path / "freehand-report.jsonl", _lines(
        {"type": "result", "usage": {"input_tokens": 100, "output_tokens": 20, "cost_usd": 0}},
    ))
    for report in ({"usage_cost_usd": 0}, {"USAGE_COST_USD": 0},
                   {"usage_cost_usd": 0, "usage_cost_known": False}):
        usage = subagent_usage.read("Freehand", freehand, "sid", None, report=report)
        assert usage["cost_usd"] is None and usage["cost_known"] is False
        assert usage["input_tokens"] == 100 and usage["output_tokens"] == 20
        assert usage["usage_known"] is True
    for report in ({"usage_cost_usd": 0, "usage_cost_known": True},
                   {"USAGE_COST_USD": 0, "USAGE_COST_KNOWN": True}):
        usage = subagent_usage.read("Freehand", freehand, "sid", None, report=report)
        assert usage["cost_usd"] == 0 and usage["cost_known"] is True
        assert usage["input_tokens"] == 100 and usage["output_tokens"] == 20

    pi = _write(tmp_path / "pi-report.jsonl", _lines(
        {"type": "message_end", "message": {"role": "assistant", "usage": {"input": 10, "output": 5}}},
    ))
    usage = subagent_usage.read("Pi", pi, "sid", None, report={"usage_cost_usd": 0})
    assert usage["cost_usd"] == 0 and usage["cost_known"] is True


def test_ledger_priced_unpriced_counts_and_legacy_snapshot_format(tmp_path):
    """The ledger counts priced and unpriced children once and keeps legacy snapshot formatting partial."""
    journal = tmp_path / "journal.jsonl"
    journal.write_text("\n".join(json.dumps(row) for row in (
        {"ts": 1, "kind": "subagent_job", "state": "running", "job_id": "job_a",
         "usage": {"input_tokens": 999, "output_tokens": 999, "cost_usd": 9, "cost_known": True}},
        {"ts": 2, "kind": "subagent_job", "state": "terminal", "job_id": "job_a", "duration_s": 1.5,
         "usage": {"input_tokens": 100, "cached_tokens": 0, "output_tokens": 20,
                   "cost_usd": 0.10, "cost_known": True}},
        {"ts": 3, "kind": "subagent_job", "state": "terminal", "job_id": "job_a",
         "usage": {"input_tokens": 7, "output_tokens": 7, "cost_usd": 7, "cost_known": True}},
        {"ts": 4, "kind": "tool_result", "tool": "subagent"},
        {"ts": 5, "kind": "subagent_job", "state": "terminal", "job_id": "job_b",
         "usage": {"input_tokens": 40, "cached_tokens": 0, "output_tokens": 10}},
    )) + "\n", encoding="utf-8")
    snapshot = subagent_usage.Ledger(journal).snapshot()
    assert snapshot["subagents_count"] == 2
    assert snapshot["subagents_priced_count"] == 1 and snapshot["subagents_unpriced_count"] == 1
    assert abs(snapshot["subagents_cost_usd"] - 0.10) < 1e-12
    assert snapshot["subagents_cost_known"] is False
    assert snapshot["subagents_tokens"] == 170 and snapshot["subagents_tokens_known"] is True
    assert abs(snapshot["subagents_duration_s"] - 1.5) < 1e-12

    unpriced = tmp_path / "unpriced.jsonl"
    unpriced.write_text(json.dumps(
        {"ts": 1, "kind": "subagent_job", "state": "terminal", "job_id": "job_c",
         "usage": {"input_tokens": 10, "output_tokens": 5}}) + "\n", encoding="utf-8")
    snapshot = subagent_usage.Ledger(unpriced).snapshot()
    assert snapshot["subagents_count"] == 1
    assert snapshot["subagents_priced_count"] == 0 and snapshot["subagents_unpriced_count"] == 1
    assert snapshot["subagents_cost_usd"] is None and snapshot["subagents_cost_known"] is False
    assert snapshot["subagents_tokens"] == 15 and snapshot["subagents_tokens_known"] is True

    priced = tmp_path / "priced.jsonl"
    priced.write_text(json.dumps(
        {"ts": 1, "kind": "subagent_job", "state": "terminal", "job_id": "job_d",
         "usage": {"input_tokens": 10, "output_tokens": 5, "cost_usd": 0.02, "cost_known": True}})
        + "\n", encoding="utf-8")
    snapshot = subagent_usage.Ledger(priced).snapshot()
    assert snapshot["subagents_priced_count"] == 1 and snapshot["subagents_unpriced_count"] == 0
    assert abs(snapshot["subagents_cost_usd"] - 0.02) < 1e-12
    assert snapshot["subagents_cost_known"] is True

    legacy = {"subagents_count": 2, "subagents_tokens": 170, "subagents_tokens_known": True,
              "subagents_cost_usd": 0.10, "subagents_cost_known": False}
    assert subagent_usage.delegation_cost(legacy) == "$0.1+"
    assert subagent_usage.delegation_cost({**legacy, "subagents_cost_usd": None}) == "170 tok, cost unknown"
    assert subagent_usage.delegation_cost(
        {**legacy, "subagents_cost_usd": 0, "subagents_priced_count": 0,
         "subagents_unpriced_count": 2}, include_tokens=True) == "170 tok, cost unknown"


def test_freehand_jsonl_cost_used_when_child_meta_missing_or_corrupt(tmp_path):
    """Freehand JSONL usage survives missing or broken child meta while a valid child meta overrides it."""
    jsonl = _write(tmp_path / "freehand.jsonl", _lines(
        {"type": "result", "usage": {
            "input_tokens": 15, "cached_tokens": 0, "output_tokens": 5,
            "reasoning_tokens": 0, "cost_usd": 0.01, "cost_known": True}},
    ))
    empty = tmp_path / "empty.json"
    empty.write_text("{}", encoding="utf-8")
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{", encoding="utf-8")
    partial = tmp_path / "partial.json"
    partial.write_text(json.dumps({"input_tokens": 100}), encoding="utf-8")
    for child in (None, tmp_path / "missing.json", corrupt, empty):
        usage = subagent_usage.read("Freehand", jsonl, "sid", child)
        assert usage["input_tokens"] == 15 and usage["output_tokens"] == 5
        assert usage["cost_usd"] == 0.01 and usage["cost_known"] is True
        assert usage["usage_known"] is True

    usage = subagent_usage.read("Freehand", jsonl, "sid", partial)
    assert usage["input_tokens"] == 100 and usage["output_tokens"] == 5
    assert usage["cost_usd"] == 0.01 and usage["cost_known"] is True
    assert usage["source"] == "freehand.meta"

    valid = tmp_path / "valid.json"
    valid.write_text(json.dumps({
        "input_tokens": 200, "cached_tokens": 10, "output_tokens": 30,
        "cost_usd": 0.10, "cost_known": True}), encoding="utf-8")
    usage = subagent_usage.read("Freehand", jsonl, "sid", valid)
    assert usage["input_tokens"] == 200 and usage["output_tokens"] == 30
    assert usage["cost_usd"] == 0.10 and usage["cost_known"] is True
    assert usage["source"] == "freehand.meta"

    unknown = tmp_path / "unknown.json"
    unknown.write_text(json.dumps({
        "input_tokens": 100, "output_tokens": 20, "cost_usd": 0.10, "cost_known": False}), encoding="utf-8")
    usage = subagent_usage.read("Freehand", jsonl, "sid", unknown)
    assert usage["input_tokens"] == 100 and usage["output_tokens"] == 20
    assert usage["cost_usd"] is None and usage["cost_known"] is False


def test_breakdown_separates_root_subagents_partial_and_team_total():
    """Root, delegated and team totals stay separate and partial prices keep their plus marker."""
    totals = {"subagents_count": 2, "subagents_priced_count": 1, "subagents_unpriced_count": 1,
              "subagents_cost_usd": 0.10, "subagents_cost_known": False,
              "subagents_tokens": 170, "subagents_tokens_known": True}
    root = {"cost_usd": 0.25, "cost_known": True, "input_tokens": 100, "output_tokens": 50,
            "model_calls": 2}
    result = subagent_usage.breakdown(root, totals)
    assert result["root_cost_usd"] == 0.25 and result["root_cost_known"] is True
    assert result["root_cost_text"] == "$0.25"
    assert result["subagents_cost_text"] == "$0.1+"
    assert result["team_cost_usd"] == 0.35 and result["team_cost_known"] is False
    assert result["team_cost_text"] == "$0.35+"

    priced = {"subagents_count": 1, "subagents_priced_count": 1, "subagents_unpriced_count": 0,
              "subagents_cost_usd": 0.05, "subagents_cost_known": True,
              "subagents_tokens": 120, "subagents_tokens_known": True}
    result = subagent_usage.breakdown({"cost_usd": 0.20, "cost_known": False, "input_tokens": 50,
                                       "output_tokens": 10, "model_calls": 1}, priced)
    assert result["root_cost_usd"] is None and result["root_cost_known"] is False
    assert result["root_cost_text"] == "60 tok, cost unknown"
    assert result["subagents_cost_text"] == "$0.05"
    assert result["team_cost_usd"] == 0.05 and result["team_cost_known"] is False
    assert result["team_cost_text"] == "$0.05+"

    unpriced = {"subagents_count": 1, "subagents_priced_count": 0, "subagents_unpriced_count": 1,
                "subagents_cost_usd": 0, "subagents_cost_known": False,
                "subagents_tokens": 15, "subagents_tokens_known": True}
    result = subagent_usage.breakdown({"cost_usd": 0.25, "cost_known": True, "input_tokens": 100,
                                       "output_tokens": 50, "model_calls": 2}, unpriced)
    assert result["subagents_cost_text"] == "15 tok, cost unknown"
    assert result["team_cost_usd"] == 0.25 and result["team_cost_known"] is False
    assert result["team_cost_text"] == "$0.25+"

    result = subagent_usage.breakdown({**root, "auth": "chatgpt"}, totals)
    assert result["root_cost_text"] == "≈$0.25" and result["team_cost_text"] == "≈$0.35+"
    assert result["subagents_cost_text"] == "$0.1+"

    empty = subagent_usage.breakdown({"cost_usd": 0, "cost_known": True, "input_tokens": 0,
                                      "output_tokens": 0, "model_calls": 0}, unpriced)
    assert empty["root_cost_usd"] is None and empty["root_cost_known"] is False
    assert empty["root_cost_text"] == "cost unknown" and "$" not in empty["root_cost_text"]
    assert empty["team_cost_text"] == "15 tok, cost unknown"

    solo = subagent_usage.breakdown({"cost_usd": 0, "cost_known": True, "input_tokens": 0,
                                     "output_tokens": 0, "model_calls": 0}, {})
    assert solo["root_cost_text"] == "cost unknown" and solo["team_cost_text"] == "cost unknown"
