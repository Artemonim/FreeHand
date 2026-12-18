"""Provider usage readers accept the measured wire shapes without inventing a free price."""
from __future__ import annotations

import json
from pathlib import Path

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
