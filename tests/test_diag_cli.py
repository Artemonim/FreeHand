"""Read-only `freehand diag` CLI contract, grouping, statistics, and label redaction."""
from __future__ import annotations

import json
import os
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from freehand import cli
from freehand.runtime.errors import USAGE_LIMIT_CODE


def _write_meta(home: Path, session: str, folder: str, data) -> Path:
    path = home / "sessions" / session / "subagents" / folder / "meta.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        path.write_text(data, encoding="utf-8")
    else:
        path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _job(job_id, *, status="ok", route="SWE: A", provider="Freehand", model="model-a",
         reasoning="high", started=None, duration=10, diagnostics=None, **extra):
    if started is None:
        started = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    data = {"job_id": job_id, "status": status, "route": route, "provider": provider,
            "model": model, "reasoning": reasoning, "started_at": started, "duration_s": duration}
    if diagnostics is not None:
        data["diagnostics"] = diagnostics
    data.update(extra)
    return data


def _cli_rc(argv) -> int:
    try:
        return int(cli.main(argv))
    except SystemExit as exc:
        return int(exc.code or 0)


def _json_report(capsys, argv=()):
    rc = cli.main(["diag", "--json", *argv])
    assert rc == 0
    out = capsys.readouterr().out
    report = json.loads(out)
    assert isinstance(report.get("groups"), list) and "days" in report
    return report, out


def test_diag_absent_home_never_initialized_and_invalid_days(tmp_path, monkeypatch, capsys):
    home = tmp_path / "absent-freehand-home"
    assert not home.exists()
    monkeypatch.setenv("FREEHAND_HOME", str(home))

    report, _ = _json_report(capsys)
    assert report["days"] == 7 and report["groups"] == []
    assert not home.exists()

    report, _ = _json_report(capsys, ["--days", "0.5", "--route", "SWE: A", "--provider", "Freehand"])
    assert report["days"] == 0.5 and report["groups"] == [] and not home.exists()

    assert cli.main(["diag"]) == 0 and capsys.readouterr().out.strip()
    assert not home.exists()

    for bad in ("0", "-1", "nan", "inf", "-inf"):
        assert _cli_rc(["diag", "--days", bad]) == 2
        assert capsys.readouterr().err
        assert not home.exists()


def test_diag_never_writes_config_locks_or_existing_home(tmp_path, monkeypatch, capsys):
    home = tmp_path / "existing-home"
    (home / ".state").mkdir(parents=True)
    (home / "config.json").write_text('{"model": "keep-original", "auth": "chatgpt"}', encoding="utf-8")
    (home / "auth.json").write_text('{"placeholder": "do-not-read-or-rewrite"}', encoding="utf-8")
    (home / "config.json.lock").write_bytes(b"")
    (home / ".state" / "session.lock").write_bytes(b"lock-bytes")
    _write_meta(home, "s1", "c1", _job("job_" + "1" * 32, route="SWE: A"))
    _write_meta(home, "s1", "c2", _job("job_" + "2" * 32, route="Other", status="error",
                                       diagnostics={"error_code": USAGE_LIMIT_CODE}))
    monkeypatch.setenv("FREEHAND_HOME", str(home))

    def snapshot():
        files = sorted(p for p in home.rglob("*") if p.is_file())
        return {str(p.relative_to(home)): (p.read_bytes(), p.stat().st_mtime_ns) for p in files}

    before = snapshot()
    before_dirs = sorted(str(p.relative_to(home)) for p in home.rglob("*"))
    for argv in ([], ["--json"], ["--json", "--route", "swe: a", "--provider", "FREEHAND"],
                 ["--days", "30", "--provider", "freehand"], ["--days", "bad-value"]):
        expected = 0 if "bad-value" not in argv else None
        rc = _cli_rc(["diag", *argv])
        if expected is None:
            assert rc != 0
        else:
            assert rc == expected
        capsys.readouterr()
        assert snapshot() == before
        assert sorted(str(p.relative_to(home)) for p in home.rglob("*")) == before_dirs


def test_diag_stats_partition_percentiles_weighted_followup_and_tool_denominator(
        tmp_path, monkeypatch, capsys):
    home = tmp_path / "stats-home"
    monkeypatch.setenv("FREEHAND_HOME", str(home))
    route, provider, model, reasoning = "SWE: A", "Freehand", "model-a", "high"

    jobs = []
    for i in range(10):
        status = "ok" if i < 5 else ("error" if i < 7 else
                                     ("timed_out" if i == 7 else ("violation" if i == 8 else "cancelled")))
        d = {}
        if i == 5:
            d["error_code"] = "rate_limit_exceeded"
        elif i == 6:
            d["error_code"] = USAGE_LIMIT_CODE
        if i == 0:
            d.update(peak_context_tokens=100, ws_fallbacks=2, retry_waits=3, throttle_waits=4, throttle_wait_s=7.5,
                     reasoning_drop_events=1, compactions=2,
                     followup_input_tokens=1000, followup_cached_tokens=800,
                     tool_calls_by_name={"edit_file": 10, "write_file": 4, "bash": 2},
                     tool_errors_by_name={"edit_file": {"total": 2,
                                                        "by_kind": {"no_match": 1, "ambiguous_match": 1}}})
        elif i == 1:
            d.update(peak_context_tokens=300, ws_fallbacks=1, retry_waits=2, throttle_waits=1, throttle_wait_s=2.5,
                     reasoning_drop_events=2, compactions=1,
                     followup_input_tokens=3000, followup_cached_tokens=300,
                     tool_calls_by_name={"edit_file": 10})
        if i == 2:
            # * Impossible cached > input pairs contribute no follow-up sums.
            d.update(peak_context_tokens=200, followup_input_tokens=100, followup_cached_tokens=500)
        jobs.append((f"j{i}", status, i + 1, d))

    for idx, (tag, status, duration, d) in enumerate(jobs):
        extra = {}
        if status == "violation":
            extra["timed_out"] = True
        _write_meta(home, "s1", tag, _job(f"job_{idx:032d}",
                                          status=status, route=route, provider=provider, model=model,
                                          reasoning=reasoning, duration=duration, diagnostics=d, **extra))
    # * One interrupted job maps to cancel; running jobs are excluded.
    _write_meta(home, "s1", "inter", _job("job_" + "a" * 32, status="interrupted", route=route,
                                          provider=provider, model=model, reasoning=reasoning, duration=20))
    _write_meta(home, "s1", "running", _job("job_" + "b" * 32, status="running", route=route,
                                           provider=provider, model=model, reasoning=reasoning, duration=999))

    report, _ = _json_report(capsys)
    assert len(report["groups"]) == 1
    row = report["groups"][0]
    assert (row["route"], row["provider"], row["model"], row["reasoning"]) == (route, provider, model, reasoning)
    assert row["n"] == 11
    assert (row["ok"], row["err"], row["timeout"], row["violation"], row["cancel"]) == (5, 2, 1, 1, 2)
    assert row["ok"] + row["err"] + row["timeout"] + row["violation"] + row["cancel"] == row["n"]

    durations = row["duration_s"]
    assert durations["n"] == 11 and durations["median"] == 6
    assert durations["p90"] == 10
    assert row["peak_context_tokens"] == {"n": 3, "median": 200, "max": 300}

    assert row["followup_input_tokens"] == 4000 and row["followup_cached_tokens"] == 1100
    assert row["followup_cache_hit_pct"] == pytest.approx(27.5)
    assert row["ws_fallbacks"] == 3 and row["retry_waits"] == 5
    assert row["throttle_waits"] == 5 and row["throttle_wait_s"] == 10.0
    assert row["reasoning_drop_events"] == 3 and row["compactions"] == 3
    assert row["error_codes"][USAGE_LIMIT_CODE] == 1 and row["error_codes"]["rate_limit_exceeded"] == 1
    assert row["error_codes"]["timed_out"] == 1 and row["error_codes"]["violation"] == 1
    assert "insufficient_quota" not in row["error_codes"]

    edit = row["tools"]["edit_file"]
    assert edit["calls"] == 20 and edit["measured_calls"] == 10
    assert edit["errors"] == 2 and edit["error_pct"] == pytest.approx(20.0)
    assert edit["by_kind"]["no_match"] == {"count": 1, "pct": 10.0}
    assert edit["by_kind"]["ambiguous_match"] == {"count": 1, "pct": 10.0}
    # * Explicit tool error tallies with zero counts differ from an absent tally map.
    assert row["tools"]["write_file"] == {
        "calls": 4, "measured_calls": 4, "errors": 0, "error_pct": 0.0, "by_kind": {}}
    assert row["tools"]["bash"] == {
        "calls": 2, "measured_calls": 2, "errors": 0, "error_pct": 0.0, "by_kind": {}}

    rc = cli.main(["diag"])
    table_text = capsys.readouterr().out
    assert rc == 0 and route in table_text and model in table_text


def test_diag_dedup_legacy_time_window_partial_and_corrupt_files(tmp_path, monkeypatch, capsys):
    home = tmp_path / "dedup-home"
    monkeypatch.setenv("FREEHAND_HOME", str(home))
    now = datetime.now(UTC)
    common = {"provider": "Freehand", "model": "m1"}

    # * Duplicate job_ids deduplicate; missing or invalid ids deduplicate per file.
    dup_id = "job_" + "c" * 32
    _write_meta(home, "s1", "d1", _job(dup_id, route="DedupRoute", duration=10, **common))
    _write_meta(home, "s2", "d1", _job(dup_id, route="DedupRoute", duration=90, **common))
    _write_meta(home, "s3", "no-id", _job(None, route="DedupRoute", duration=30, **common))
    _write_meta(home, "s3", "bad-id", _job("../bad-id", route="DedupRoute", duration=50, **common))

    # * Legacy jobs lack diagnostics while partial jobs have only tool tallies.
    _write_meta(home, "s4", "legacy", _job(None, route="LegacyRoute", duration=12, **common))
    _write_meta(home, "s4", "partial", _job("job_" + "d" * 32, route="LegacyRoute", status="error",
                                          duration=14, common_error="ignored",
                                          diagnostics={"tool_calls_by_name": {"edit_file": 5}},
                                          reason="SECRET_LEGACY_REASON", **common))

    # * A 10-day-old job is outside the default 7-day window.
    old_start = (now - timedelta(days=10)).isoformat()
    _write_meta(home, "s5", "old", _job("job_" + "e" * 32, route="OldRoute", started=old_start,
                                        duration=33, **common))
    # * Naive ISO timestamps are interpreted as UTC.
    naive_start = (now - timedelta(hours=2)).replace(tzinfo=None).isoformat()
    _write_meta(home, "s5", "naive", _job("job_" + "f" * 32, route="NaiveRoute", started=naive_start,
                                          duration=21, **common))
    # * Invalid started_at falls back to file mtime.
    _write_meta(home, "s5", "mtime", _job("job_" + "1" * 31 + "0", route="MtimeRoute",
                                         started="not-a-timestamp", duration=22, **common))
    # * Future timestamps after now are excluded.
    _write_meta(home, "s5", "future", _job("job_" + "2" * 32, route="FutureRoute",
                                          started=(now + timedelta(days=1)).isoformat(),
                                          duration=23, **common))

    # * Corrupt documents and running jobs are skipped.
    _write_meta(home, "s6", "corrupt1", "{not json")
    _write_meta(home, "s6", "corrupt2", "[1, 2, 3]")
    _write_meta(home, "s6", "corrupt3", "")
    _write_meta(home, "s6", "running", _job("job_" + "3" * 32, route="RunningRoute", status="running", **common))

    # * 13h is outside a fractional 0.5-day (12h) window.
    _write_meta(home, "s7", "13h", _job("job_" + "4" * 32, route="WindowRoute",
                                       started=(now - timedelta(hours=13)).isoformat(), **common))

    report, _ = _json_report(capsys)
    by_route = {r["route"]: r for r in report["groups"]}
    assert by_route["DedupRoute"]["n"] == 3
    assert by_route["DedupRoute"]["duration_s"]["n"] == 3
    assert by_route["LegacyRoute"]["n"] == 2
    legacy = by_route["LegacyRoute"]
    assert legacy["ok"] == 1 and legacy["err"] == 1
    assert legacy["duration_s"]["median"] == 13.0
    assert legacy["peak_context_tokens"]["median"] is None and legacy["followup_cache_hit_pct"] is None
    assert legacy["tools"]["edit_file"]["calls"] == 5
    assert legacy["tools"]["edit_file"]["measured_calls"] is None
    assert legacy["tools"]["edit_file"]["error_pct"] is None
    assert legacy["error_codes"] == {"relay_error": 1}
    assert "SECRET_LEGACY_REASON" not in json.dumps(report)

    assert "OldRoute" not in by_route and "FutureRoute" not in by_route
    assert by_route["NaiveRoute"]["n"] == 1 and by_route["MtimeRoute"]["n"] == 1
    assert "RunningRoute" not in by_route

    window_report, _ = _json_report(capsys, ["--days", "0.5"])
    assert "WindowRoute" not in {r["route"] for r in window_report["groups"]}
    assert "NaiveRoute" in {r["route"] for r in window_report["groups"]}

    full_report, _ = _json_report(capsys, ["--days", "30"])
    assert {r["route"] for r in full_report["groups"]} & {"OldRoute", "WindowRoute"}


def test_diag_four_field_grouping_sort_order_and_case_filters(tmp_path, monkeypatch, capsys):
    home = tmp_path / "groups-home"
    monkeypatch.setenv("FREEHAND_HOME", str(home))
    combos = [
        ("R1", "Freehand", "m1", "low"),
        ("R2", "Freehand", "m1", "low"),
        ("R1", "Codex", "m1", "low"),
        ("R1", "Freehand", "m2", "low"),
        ("R1", "Freehand", "m1", "high"),
        ("SWE: A", "Freehand", "m1", "high"),
    ]
    for i, (r, p, m, e) in enumerate(combos):
        _write_meta(home, "s1", f"g{i}", _job(f"job_{i:032d}", route=r, provider=p, model=m, reasoning=e))

    report, _ = _json_report(capsys)
    tuples = [(r["route"], r["provider"], r["model"], r["reasoning"]) for r in report["groups"]]
    assert len(tuples) == 6 and len(set(tuples)) == 6
    assert tuples == sorted(tuples)

    filtered, _ = _json_report(capsys, ["--route", "swe: a", "--provider", "freehand"])
    assert len(filtered["groups"]) == 1
    row = filtered["groups"][0]
    assert (row["route"], row["provider"]) == ("SWE: A", "Freehand")

    only_codex, _ = _json_report(capsys, ["--provider", "codex"])
    assert len(only_codex["groups"]) == 1 and only_codex["groups"][0]["provider"] == "Codex"


def test_diag_reasoning_case_distinction_and_masking_without_text_leaks(tmp_path, monkeypatch, capsys):
    home = tmp_path / "privacy-home"
    monkeypatch.setenv("FREEHAND_HOME", str(home))
    route_secret_a = "sk-" + "a" * 40
    route_secret_b = "sk-" + "b" * 40
    bad_model_url = "https://secret.example.com/" + "c" * 40
    custom_provider = "InternalSecretRelay"
    weird_effort = "ultraPrivateEffort"

    _write_meta(home, "s1", "m1", _job("job_" + "1" * 32, route=route_secret_a, provider=custom_provider,
                                       model=bad_model_url, reasoning=weird_effort, status="error",
                                       diagnostics={"error_code": "sk-fake-error-code-not-allowlisted",
                                                    "note": "SECRET_NOTE_PAYLOAD",
                                                    "tool_errors_by_name": {"secret_tool_key_xyz": {
                                                        "total": 1, "by_kind": {}}}},
                                       reason="plain failure without code words SECRETWORDPAYLOAD"))
    _write_meta(home, "s1", "m2", _job("job_" + "2" * 32, route=route_secret_b, provider=custom_provider,
                                       model="openai/gpt-6.3-astra", reasoning="high"))
    _write_meta(home, "s1", "m3", _job("job_" + "3" * 32, route="SWE: A", model="model-a", reasoning="high"))
    _write_meta(home, "s1", "m4", _job("job_" + "4" * 32, route="SWE: A", model="model-a", reasoning="HIGH"))

    report, raw_json = _json_report(capsys)
    for secret in (route_secret_a, route_secret_b, bad_model_url, custom_provider, weird_effort,
                   "sk-fake-error-code-not-allowlisted", "SECRET_NOTE_PAYLOAD", "secret_tool_key_xyz",
                   "SECRETWORDPAYLOAD"):
        assert secret not in raw_json

    groups = report["groups"]
    hidden_routes = {g["route"] for g in groups if g["provider"].startswith("?")}
    assert len(hidden_routes) == 2 and all(re.fullmatch(r"\?[0-9]+", v) for v in hidden_routes)
    # * Distinct masked values keep distinct labels within a column.
    first = next(g for g in groups if g["route"] in hidden_routes and g["model"].startswith("?"))
    second = next(g for g in groups if g["route"] in hidden_routes and g["model"] == "openai/gpt-6.3-astra")
    assert first["route"] != second["route"]
    assert first["model"] != second["model"]
    assert all(g["reasoning"] != weird_effort for g in groups)

    # * Case-colliding known effort labels remain distinct.
    efforts = {g["reasoning"] for g in groups if g["route"] == "SWE: A"}
    assert efforts == {"high", "HIGH"}
    # * Ordinary short model labels remain unmasked.
    assert any(g["model"] == "openai/gpt-6.3-astra" for g in groups)
    # * Unknown failure codes map to an allowlisted structural code.
    err_row = next(g for g in groups if g["err"] == 1)
    assert err_row["error_codes"] == {"relay_error": 1}

    # * Unredacted route and provider names still drive case-insensitive filters.
    filtered, _ = _json_report(capsys, ["--route", route_secret_a.upper(), "--provider", custom_provider.upper()])
    assert len(filtered["groups"]) == 1 and filtered["groups"][0]["n"] == 1

    # * Plain-text tables also omit sensitive labels.
    assert cli.main(["diag"]) == 0
    table_out = capsys.readouterr().out
    for secret in (route_secret_a, route_secret_b, bad_model_url, custom_provider, weird_effort):
        assert secret not in table_out
    assert "openai/gpt-6.3-astra" in table_out and "SWE: A" in table_out


def test_diag_mtime_fallback_uses_metadata_file_time(tmp_path, monkeypatch, capsys):
    home = tmp_path / "mtime-home"
    monkeypatch.setenv("FREEHAND_HOME", str(home))
    path = _write_meta(home, "s1", "c1", _job("job_" + "5" * 32, route="MtimeOnly", started="broken",
                                             model="mtime-model"))
    recent = time.time() - 3600
    os.utime(path, (recent, recent))
    report, _ = _json_report(capsys, ["--days", "0.2"])
    assert len(report["groups"]) == 1 and report["groups"][0]["route"] == "MtimeOnly"


def test_diag_nonfinite_measurements_and_strict_json_output(tmp_path, monkeypatch, capsys):
    home = tmp_path / "nonfinite-home"
    monkeypatch.setenv("FREEHAND_HOME", str(home))
    _write_meta(home, "s1", "n1", _job("job_" + "6" * 32, route="FiniteRoute", duration=float("nan"),
                                      diagnostics={"peak_context_tokens": float("inf"),
                                                   "followup_input_tokens": 100,
                                                   "followup_cached_tokens": float("nan")}))
    _write_meta(home, "s1", "n2", _job("job_" + "7" * 32, route="FiniteRoute", duration=8,
                                      diagnostics={"peak_context_tokens": 500}))

    report, raw = _json_report(capsys)

    def reject_constant(value):
        raise ValueError(f"non-finite JSON constant in output: {value}")

    # * RFC 8259 strict parsing rejects NaN and Infinity.
    strict = json.loads(raw, parse_constant=reject_constant)
    assert strict == report
    row = report["groups"][0]
    assert row["duration_s"] == {"n": 1, "median": 8, "p90": 8}
    assert row["peak_context_tokens"] == {"n": 1, "median": 500, "max": 500}
    assert row["followup_cache_hit_pct"] is None and row["followup_input_tokens"] is None
    assert cli.main(["diag"]) == 0
    table_out = capsys.readouterr().out
    assert "nan" not in table_out.lower() and "FiniteRoute" in table_out
