"""Subagent job diagnostics, resume windows, and crash recovery through real relay wiring."""
from __future__ import annotations

import json
import socket
import sys
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fakes import FakeResponses, make_session, say
from test_subagent import (
    PWSH,
    _parent_environment,
    _stub_env,
    invoke,
    relay_config,
    set_freehand_report,
    write_child_session_tree,
    write_relay_stub,
)

from freehand.runtime import diagnostics
from freehand.runtime import subagent as subagent_mod
from freehand.runtime.agent import USAGE_LIMIT_CODE, Agent

OUTCOME_ONLY_OK = {"status", "timed_out"}
OUTCOME_INTERRUPTED = {"status", "timed_out", "error_code"}
INTERRUPTED_ONLY = {"status": "interrupted", "timed_out": False, "error_code": "interrupted"}
HOOK_MARKER = "if ($env:FREEHAND_TEST_STUB_REPORT_JSON) {"

# * Barrier mode pauses each stub process inside relay.execute; otherwise mutate child files before report exit.
HOOK_PS = r'''
$fhHookRaw = [Environment]::GetEnvironmentVariable('FH_DIAG_RELAY_HOOK')
if ($fhHookRaw) {
    $fhHook = $fhHookRaw | ConvertFrom-Json -AsHashtable
    $barrierPort = if ($fhHook['barrier_port']) { [int]$fhHook['barrier_port'] } else { 0 }
    if ($barrierPort -gt 0) {
        $client = [Net.Sockets.TcpClient]::new()
        try {
            $client.Connect('127.0.0.1', $barrierPort)
            $stream = $client.GetStream()
            $stream.ReadTimeout = 20000
            $stream.WriteTimeout = 20000
            $hello = $utf8.GetBytes("$PID`n")
            $stream.Write($hello, 0, $hello.Length)
            $stream.Flush()
            if ($stream.ReadByte() -lt 0) { throw 'diag barrier peer closed before release' }
        } finally {
            $client.Dispose()
        }
    } else {
        $childDir = [string]$fhHook['child_dir']
        $journalFile = Join-Path $childDir 'log/journal.jsonl'
        [IO.Directory]::CreateDirectory((Split-Path $journalFile -Parent)) | Out-Null
        if ($fhHook['rewrite_prefix']) {
            $existing = if ([IO.File]::Exists($journalFile)) { [IO.File]::ReadAllText($journalFile) } else { '' }
            [IO.File]::WriteAllText($journalFile, ('x' + $existing), $utf8)
        }
        if ($fhHook['truncate_journal']) {
            [IO.File]::WriteAllText($journalFile, '', $utf8)
        }
        $promptText = if ([IO.File]::Exists($PromptFile)) { [IO.File]::ReadAllText($PromptFile) } else { '' }
        foreach ($entry in $fhHook['rows']) {
            $row = @{} + $entry
            if ($row.ContainsKey('prompt_source')) {
                $row['source'] = $promptText
                $row.Remove('prompt_source')
            }
            $encoded = ($row | ConvertTo-Json -Depth 20 -Compress) + "`n"
            [IO.File]::AppendAllText($journalFile, $encoded, $utf8)
        }
        if ($null -ne $fhHook['meta']) {
            $stateDir = Join-Path $childDir '.state'
            [IO.Directory]::CreateDirectory($stateDir) | Out-Null
            $metaText = ($fhHook['meta'] | ConvertTo-Json -Depth 20 -Compress)
            [IO.File]::WriteAllText((Join-Path $stateDir 'meta.json'), $metaText, $utf8)
        }
    }
}
'''


@pytest.fixture
def relay(tmp_path, monkeypatch):
    if PWSH is None:
        pytest.skip("PowerShell 7 (pwsh) is not installed")
    _parent_environment(monkeypatch)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    traces = tmp_path / "relay-traces"
    traces.mkdir()
    script = write_relay_stub(tmp_path / "relay[1] scripts")
    monkeypatch.setenv("POWERSHELL_TELEMETRY_OPTOUT", "1")
    monkeypatch.setenv("FREEHAND_TEST_STUB_TRACE", str(traces))
    monkeypatch.setenv("FREEHAND_TEST_PYTHON", sys.executable)
    monkeypatch.delenv("FREEHAND_TEST_STUB_SCENARIO", raising=False)
    monkeypatch.delenv("FREEHAND_TEST_STUB_ANSWER", raising=False)
    monkeypatch.delenv("FREEHAND_TEST_READY_PORT", raising=False)
    monkeypatch.delenv(subagent_mod.ENV_RELAY, raising=False)
    return SimpleNamespace(script=script, traces=traces)


@pytest.fixture
def fh_hook_relay(tmp_path, relay):
    text = Path(relay.script).read_text(encoding="utf-8")
    assert text.count(HOOK_MARKER) == 1
    folder = tmp_path / "hook-relay"
    folder.mkdir(exist_ok=True)
    script = folder / "hook-relay.ps1"
    script.write_text(text.replace(HOOK_MARKER, HOOK_PS + "\n" + HOOK_MARKER, 1),
                      encoding="utf-8", newline="\n")
    return SimpleNamespace(script=script, traces=relay.traces)


@pytest.fixture
def hook_env(monkeypatch):
    def set_hook(spec):
        monkeypatch.setenv("FH_DIAG_RELAY_HOOK", json.dumps(spec))
    monkeypatch.delenv("FH_DIAG_RELAY_HOOK", raising=False)
    return set_hook


def _agent(tmp_path, script_path, *, provider="Freehand", model="fh/model", alias="route",
           script=None, base=None, extra_subagent=None):
    base = base or tmp_path
    models = {alias: {"provider": provider, "model": model}}
    settings = {"default_model": alias, "auto_background": False, "audit": "off"}
    settings.update(extra_subagent or {})
    srv_url = script if script is not None else "http://127.0.0.1:1"
    h = make_session(base, srv_url, subagent=relay_config(script_path, models, **settings),
                     auth="none", status_line=False)
    agent = Agent(h)
    agent.log_to_stderr = False
    agent.start()
    return agent


def _write_journal(directory: Path, rows: list) -> Path:
    path = directory / "log" / "journal.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    chunks = [(row if isinstance(row, str) else json.dumps(row)) + "\n" for row in rows]
    path.write_text("".join(chunks), encoding="utf-8")
    return path


def _append_journal(directory: Path, rows: list) -> None:
    path = directory / "log" / "journal.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row) + "\n")


def _child_tree(home: Path, sid: str, work: Path, *, meta=None, rows=None, omit=()):
    meta = dict({"session_id": sid, "model": "fh/model"}, **(meta or {}))
    directory = write_child_session_tree(home, sid, work, model="fh/model", meta=meta, omit=omit)
    if rows is not None:
        _write_journal(directory, rows)
    return directory


def _saved_diagnostics(result: dict) -> dict:
    meta_path = Path(result["metadata"])
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert isinstance(meta.get("diagnostics"), dict)
    assert "diagnostics" not in result
    return meta["diagnostics"]


def _call_model(turn, inp, cached, *, out=1, rin=0, transport="http", model="fh/model", **extra):
    return {"kind": "model_call", "turn": turn, "input_tokens": inp, "cached_tokens": cached,
            "reasoning_items_in": rin, "reasoning_items_out": out, "transport": transport,
            "request_model": model, "model": model, **extra}


def test_child_diagnostics_full_counters_drops_and_no_double_count(
        tmp_path, relay, monkeypatch, isolated_home):
    sid = uuid.uuid4().hex
    agent = _agent(tmp_path, relay.script, extra_subagent={"audit": "off"})
    work = Path(agent.cfg["workdir"]).resolve()

    rows = [
        # * Recovered last_error_code in meta must not mark a later successful run as failed.
        {"kind": "model_error", "terminal": False, "code": USAGE_LIMIT_CODE, "status": 429},
        {"kind": "transport_fallback", "from_transport": "websocket", "to_transport": "http"},
        {"kind": "model_retry_wait", "layer": "stream", "attempt": 1, "status": 503, "wait_s": 1.0},
        {"kind": "model_retry_wait", "layer": "stream", "attempt": 2, "status": 503, "wait_s": 2.0},
        {"kind": "compaction"},
        {"kind": "tool_result", "tool": "checkpoint", "status": "ok", "compacted_items": 4},
        {"kind": "tool_result", "tool": "checkpoint", "status": "noop", "compacted_items": 0},
        {"kind": "tool_result", "tool": "checkpoint", "status": "ok", "action": "add", "compacted_items": 0},
        {"kind": "tool_error", "tool": "checkpoint", "status": "error", "error_kind": "runtime_error"},
        {"kind": "tool_call", "tool": "write_file", "call_id": "t1"},
        {"kind": "tool_call", "tool": "write_file", "call_id": "t2"},
        {"kind": "tool_call", "tool": "edit_file", "call_id": "t3"},
        {"kind": "tool_call", "tool": "edit_file", "call_id": "t4"},
        {"kind": "tool_call", "tool": "edit_file", "call_id": "t5"},
        {"kind": "tool_call", "tool": "bash", "call_id": "t6"},
        {"kind": "tool_call", "tool": "some_exotic_tool", "call_id": "t7"},
        {"kind": "tool_error", "tool": "edit_file", "error_kind": "no_match"},
        {"kind": "tool_error", "tool": "edit_file", "error_kind": "no_match"},
        {"kind": "tool_error", "tool": "edit_file", "error_kind": "unlisted_kind"},
        {"kind": "tool_error", "tool": "bash_jobs", "error_kind": "timeout"},
        {"kind": "tool_result", "tool": "bash", "killed": True, "exit_code": 1},
        {"kind": "tool_result", "tool": "subagent", "result": {"status": "error"}},
        _call_model(1, 1000, 600, rin=0, out=2, transport="http"),
        _call_model(1, 120, 100, rin=0, out=1, transport="websocket", ws_continuation=True),
        _call_model(2, 2000, 1500, rin=3, out=1, transport="websocket"),
        _call_model(3, 800, 400, rin=0, out=1, transport="http"),
        _call_model(4, 500, 100, rin=0, out=3, transport="http", purpose="compaction"),
        _call_model(5, 700, 200, rin=2, out=0, transport="http"),
        {"kind": "finish", "status": "done"},
    ]
    child_meta = {
        "session_id": sid, "model": "fh/model", "status": "idle",
        "turn": 5, "model_calls": 6, "input_tokens": 5120, "cached_tokens": 2900,
        "throttle_waits": 3, "throttle_wait_s": 12.5, "ws_fallbacks": 1, "retry_waits": 2,
        "last_error_code": USAGE_LIMIT_CODE, "last_error_status": 429,
    }
    _child_tree(isolated_home, sid, work, meta=child_meta, rows=rows)
    _stub_env(monkeypatch, SCENARIO="none", SESSION_ID=sid)

    result = invoke(agent, {"description": "Full child", "prompt": "inspect", "model": "route"}, "fh-full")
    assert result["status"] == "ok" and result["resume_id"]
    diag = _saved_diagnostics(result)
    assert diag["status"] == "ok" and diag["timed_out"] is False
    assert "error_code" not in diag and "error_status" not in diag
    assert diag["model_calls"] == 6 and diag["turns"] == 5
    assert diag["peak_context_tokens"] == 2000
    assert diag["cache_hit_ratio"] == pytest.approx(2900 / 5120)
    assert diag["followup_cache_hit_ratio"] == pytest.approx(2300 / 4120)
    assert diag["transport_counts"] == {"http": 4, "websocket": 2}
    assert diag["ws_fallbacks"] == 1 and diag["retry_waits"] == 2
    assert diag["throttle_waits"] == 3 and diag["throttle_wait_s"] == 12.5
    assert diag["reasoning_items_in_total"] == 5 and diag["reasoning_items_out_total"] == 8
    assert diag["reasoning_drop_events"] == 1
    assert diag["compactions"] == 2
    assert diag["tool_calls_by_name"] == {"write_file": 2, "edit_file": 3, "bash": 1, "unknown": 1}
    assert diag["tool_errors_by_name"] == {
        "checkpoint": {"total": 1, "by_kind": {"runtime_error": 1}},
        "edit_file": {"total": 3, "by_kind": {"no_match": 2, "unknown": 1}},
        "bash_jobs": {"total": 1, "by_kind": {"timeout": 1}},
    }

    # * Summaries never retain prompt or payload text from the child journal.
    assert "some_exotic_tool" not in json.dumps(diag)
    assert "do not put this into summary" not in json.dumps(diag)
    assert "inspect" not in json.dumps(diag)


@pytest.mark.parametrize("breaker", [
    "api_switch", "model_switch", "reasoning_strip", "compaction",
    "transcript_edit", "transcript_revert", "rewind", "refusal",
])
def test_reasoning_drop_breakers_and_continuation_reset_chain(tmp_path, breaker):
    sid = "child_" + uuid.uuid4().hex[:12]
    directory = tmp_path / sid
    (directory / ".state").mkdir(parents=True)
    (directory / ".state" / "meta.json").write_text("{}", encoding="utf-8")
    rows = [
        _call_model(1, 500, 100, rin=1, out=2),
        {"kind": breaker},
        _call_model(2, 600, 100, rin=0, out=1),
    ]
    _write_journal(directory, rows)
    # * Context/model boundaries break reasoning comparability, so a following zero is not a drop.
    assert diagnostics.collect(directory, None)["reasoning_drop_events"] == 0

    # * A model identity change also breaks comparability without an explicit breaker event.
    rows_no_breaker = [rows[0], _call_model(2, 600, 100, rin=0, out=1, model="other/model")]
    _write_journal(directory, rows_no_breaker)
    assert diagnostics.collect(directory, None)["reasoning_drop_events"] == 0

    # * WS continuation segments and compaction summaries are not full-request drops.
    ws_rows = [rows[0], _call_model(1, 10, 0, rin=0, out=1, ws_continuation=True),
               _call_model(2, 10, 0, rin=0, out=2, purpose="compaction")]
    _write_journal(directory, ws_rows)
    assert diagnostics.collect(directory, None)["reasoning_drop_events"] == 0

    # * Without a breaker, zero reasoning input after a comparable output is a drop.
    _write_journal(directory, [rows[0], _call_model(2, 600, 100, rin=0, out=1)])
    assert diagnostics.collect(directory, None)["reasoning_drop_events"] == 1


def test_child_terminal_usage_limit_vs_recovered_meta_last_error(tmp_path, relay, monkeypatch, isolated_home):
    # * Terminal usage-limit runs propagate the child error code and HTTP status.
    sid_term = uuid.uuid4().hex
    base_agent = _agent(tmp_path, relay.script, base=tmp_path / "term")
    work = Path(base_agent.cfg["workdir"]).resolve()
    term_rows = [
        _call_model(1, 800, 100, out=1),
        {"kind": "model_error", "turn": 2, "terminal": True, "code": USAGE_LIMIT_CODE,
         "status": 429, "error_type": "StreamFailure", "message": "structural"},
    ]
    _child_tree(isolated_home, sid_term, work,
                meta={"status": "stopped_usage_limit", "last_error_code": USAGE_LIMIT_CODE,
                      "last_error_status": 429, "model_calls": 1},
                rows=term_rows)
    _stub_env(monkeypatch, SCENARIO="none", SESSION_ID=sid_term)
    set_freehand_report(monkeypatch, exit_code=3, status="failed", session_id=sid_term,
                        reason="provider stopped", model="fh/model")
    failed = invoke(base_agent, {"description": "Limit", "prompt": "limit", "model": "route"}, "fh-limit")
    assert failed["status"] == "error"
    term_diag = _saved_diagnostics(failed)
    assert term_diag["status"] == "error" and term_diag["error_code"] == USAGE_LIMIT_CODE
    assert term_diag["error_status"] == 429 and term_diag["model_calls"] == 1

    # * A stale recovered last_error_code must not replace the actual terminal relay failure.
    sid_rec = uuid.uuid4().hex
    rec_rows = [
        {"kind": "model_error", "turn": 1, "terminal": False, "code": USAGE_LIMIT_CODE, "status": 429},
        _call_model(1, 900, 300, out=1),
        _call_model(2, 950, 400, out=1),
    ]
    _child_tree(isolated_home, sid_rec, work,
                meta={"status": "idle", "last_error_code": USAGE_LIMIT_CODE, "last_error_status": 429,
                      "model_calls": 2, "input_tokens": 1850, "cached_tokens": 700},
                rows=rec_rows)
    _stub_env(monkeypatch, SCENARIO="none", SESSION_ID=sid_rec)
    set_freehand_report(monkeypatch, exit_code=5, status="failed", session_id=sid_rec,
                        reason="relay wrapper failed after child recovery PRIVATE_RELAY_REASON",
                        model="fh/model")
    other_fail = invoke(base_agent, {"description": "Other failure", "prompt": "again", "model": "route"}, "fh-other")
    assert other_fail["status"] == "error"
    rec_diag = _saved_diagnostics(other_fail)
    assert rec_diag["error_code"] != USAGE_LIMIT_CODE and rec_diag.get("error_status") != 429
    assert rec_diag["error_code"] == "relay_error"
    assert "PRIVATE_RELAY_REASON" not in json.dumps(rec_diag)


def test_child_non_freehand_minimum_timeout_and_outcome_codes(tmp_path, relay, monkeypatch, isolated_home):
    agent = _agent(tmp_path, relay.script, provider="Codex", model="codex/model", alias="codexroute")
    _stub_env(monkeypatch, SCENARIO="none")
    set_freehand_report(monkeypatch, exit_code=1, status="failed",
                        reason="missing_status_complete SECRET_NONFREEHAND_REASON")
    failed = invoke(agent, {"description": "Codex fail", "prompt": "work", "model": "codexroute"}, "codex-fail")
    assert failed["status"] == "error"
    diag = _saved_diagnostics(failed)
    assert set(diag) <= {"status", "timed_out", "error_code", "error_status"}
    assert diag["error_code"] == "missing_status_complete"
    assert diag["timed_out"] is False and "model_calls" not in diag
    assert "SECRET_NONFREEHAND_REASON" not in json.dumps(diag)

    # * Relay-reported wall timeouts map to timed_out without inventing child model calls.
    sid_to = uuid.uuid4().hex
    fh_agent = _agent(tmp_path, relay.script, base=tmp_path / "fh-timeout")
    work = Path(fh_agent.cfg["workdir"]).resolve()
    write_child_session_tree(isolated_home, sid_to, work)
    _stub_env(monkeypatch, SCENARIO="none", SESSION_ID=sid_to)
    set_freehand_report(monkeypatch, exit_code=124, status="failed", session_id=sid_to,
                        timeout_kind="wall", resume_hint="", model="fh/model")
    timed = invoke(fh_agent, {"description": "Timeout", "prompt": "wait", "model": "route"}, "fh-timeout")
    assert timed["status"] == "timed_out"
    tdiag = _saved_diagnostics(timed)
    assert tdiag["status"] == "timed_out" and tdiag["timed_out"] is True
    assert tdiag["error_code"] == "timed_out"

    # * Outcome mapping preserves violation precedence over underlying timeout.
    violation = diagnostics.outcome({"status": "violation", "underlying_status": "timed_out"}, {}, {})
    cancelled = diagnostics.outcome({"status": "cancelled"}, {}, {})
    assert violation["error_code"] == "violation" and violation["status"] == "violation"
    assert cancelled["error_code"] == "cancelled" and cancelled["timed_out"] is False


def test_child_missing_corrupt_torn_and_unsafe_files_and_ids(tmp_path, relay, monkeypatch, isolated_home):
    # * Missing child meta and journal files do not fail delegation.
    sid_missing = uuid.uuid4().hex
    agent = _agent(tmp_path, relay.script)
    work = Path(agent.cfg["workdir"]).resolve()
    _child_tree(isolated_home, sid_missing, work, omit=(".state/meta.json",))
    _stub_env(monkeypatch, SCENARIO="none", SESSION_ID=sid_missing)
    missing = invoke(agent, {"description": "Missing files", "prompt": "m", "model": "route"}, "m1")
    assert missing["status"] == "ok"
    mdiag = _saved_diagnostics(missing)
    assert mdiag["status"] == "ok" and mdiag["timed_out"] is False and "model_calls" not in mdiag

    # * Corrupt meta and non-object JSONL records do not discard valid model_call rows.
    sid_corrupt = uuid.uuid4().hex
    complete_lines = [
        json.dumps(_call_model(1, 640, 320, rin=2, out=3)),
        "[1, 2, 3]",
        "null",
        '{"kind": 42, "unknown_nested": {"text": "PAYLOAD_SECRET"}}',
    ]
    directory = _child_tree(isolated_home, sid_corrupt, work)
    # * Unterminated final JSON is torn and skipped after complete records.
    raw = "\n".join(complete_lines) + "\n" + '{"kind": "model_call", "turn":'
    journal_path = directory / "log" / "journal.jsonl"
    journal_path.parent.mkdir(parents=True, exist_ok=True)
    journal_path.write_text(raw, encoding="utf-8")
    (directory / ".state" / "meta.json").write_text("{broken json", encoding="utf-8")
    _stub_env(monkeypatch, SCENARIO="none", SESSION_ID=sid_corrupt)
    corrupt = invoke(agent, {"description": "Corrupt child", "prompt": "c", "model": "route"}, "m2")
    assert corrupt["status"] == "ok"
    cdiag = _saved_diagnostics(corrupt)
    assert cdiag.get("model_calls") == 1 and cdiag.get("peak_context_tokens") == 640
    assert cdiag.get("reasoning_items_in_total") == 2 and cdiag.get("reasoning_items_out_total") == 3
    assert "PAYLOAD_SECRET" not in json.dumps(cdiag)

    # * Traversal session ids never resolve outside sessions/, even beside a decoy directory.
    decoy = isolated_home / "escape-child"
    (decoy / ".state").mkdir(parents=True)
    (decoy / ".state" / "meta.json").write_text(
        json.dumps({"model_calls": 777, "input_tokens": 7777}), encoding="utf-8")
    _write_journal(decoy, [_call_model(1, 7777, 7777)] * 3)
    _stub_env(monkeypatch, SCENARIO="none", SESSION_ID="../escape-child")
    unsafe = invoke(agent, {"description": "Unsafe id", "prompt": "u", "model": "route"}, "m3")
    assert unsafe["status"] == "ok"
    udiag = _saved_diagnostics(unsafe)
    assert "model_calls" not in udiag and udiag.get("peak_context_tokens") != 7777


@pytest.mark.parametrize("case", ["interactive_second", "model_retry_cold", "control"])
def test_cold_new_child_d3_02_second_submission_or_retry_drops_meta_too(
        tmp_path, relay, monkeypatch, isolated_home, case):
    sid = uuid.uuid4().hex
    agent = _agent(tmp_path, relay.script)
    work = Path(agent.cfg["workdir"]).resolve()
    if case == "interactive_second":
        rows = [{"kind": "user", "headless": True, "text": "first task"},
                {"kind": "user", "text": "interactive follow-up"},
                _call_model(1, 1000, 500, out=1), _call_model(2, 1000, 800, out=1)]
        meta = {"model_calls": 50, "input_tokens": 90000, "cached_tokens": 1, "turn": 9}
    elif case == "model_retry_cold":
        rows = [{"kind": "user", "headless": True, "text": "first task"},
                {"kind": "model_retry"}, _call_model(1, 1000, 500, out=1)]
        meta = {"model_calls": 40, "input_tokens": 80000, "cached_tokens": 1, "turn": 8}
    else:
        rows = [{"kind": "user", "headless": True, "text": "first task"},
                _call_model(1, 1000, 500, out=1), _call_model(2, 1000, 1000, out=1)]
        meta = {"model_calls": 2, "input_tokens": 2000, "cached_tokens": 1500, "turn": 2}
    _child_tree(isolated_home, sid, work, meta=meta, rows=rows)
    _stub_env(monkeypatch, SCENARIO="none", SESSION_ID=sid)
    result = invoke(agent, {"description": "Cold D3-02", "prompt": "task", "model": "route"}, "cold-" + case)
    assert result["status"] == "ok"
    diag = _saved_diagnostics(result)
    if case == "control":
        assert diag["model_calls"] == 2 and diag["followup_cache_hit_ratio"] == pytest.approx(1.0)
    else:
        assert set(diag) == OUTCOME_ONLY_OK


def _resumable_child(tmp_path, script_path, monkeypatch, isolated_home, name="base", extra_subagent=None):
    sid = uuid.uuid4().hex
    base_agent = _agent(tmp_path, script_path, base=tmp_path / name, extra_subagent=extra_subagent)
    work = Path(base_agent.cfg["workdir"]).resolve()
    initial_rows = [
        {"kind": "user", "headless": True, "text": "initial delegated task"},
        _call_model(1, 1000, 100, out=2, transport="http"),
        _call_model(2, 1000, 900, out=1, transport="http"),
    ]
    meta = {"session_id": sid, "model": "fh/model", "status": "idle",
            "turn": 2, "model_calls": 2, "input_tokens": 2000, "cached_tokens": 1000}
    directory = _child_tree(isolated_home, sid, work, meta=meta, rows=initial_rows)
    _stub_env(monkeypatch, SCENARIO="none", SESSION_ID=sid)
    first = invoke(base_agent, {"description": "Initial", "prompt": "first", "model": "route"}, name + "-first")
    assert first["status"] == "ok" and first["resume_id"]
    return base_agent, sid, first["resume_id"], directory


def test_resume_child_metrics_only_new_invocation_and_warm_followup(
        tmp_path, fh_hook_relay, monkeypatch, isolated_home, hook_env):
    agent, sid, resume_id, directory = _resumable_child(
        tmp_path, fh_hook_relay.script, monkeypatch, isolated_home)

    first_meta_files = [p for p in (agent.h / "subagents").glob("*/meta.json")
                        if json.loads(p.read_text()).get("relay_session_id") == sid
                        and json.loads(p.read_text()).get("status") == "ok"]
    assert len(first_meta_files) == 1
    first_diag = json.loads(first_meta_files[0].read_text())["diagnostics"]
    assert first_diag["cache_hit_ratio"] == pytest.approx(0.5)
    assert first_diag["followup_cache_hit_ratio"] == pytest.approx(0.9)

    hook_env({
        "child_dir": str(directory),
        "rows": [
            {"kind": "user", "prompt_source": True, "headless": True},
            _call_model(3, 2000, 1500, rin=1, out=1, transport="http"),
            _call_model(4, 1000, 1000, rin=1, out=0, transport="websocket"),
        ],
        # * Journal count (2) exceeds the meta delta (1) when a meta counter write lags.
        "meta": {"session_id": sid, "model": "fh/model", "status": "idle",
                 "model_calls": 3, "input_tokens": 5000, "cached_tokens": 3500, "turn": 4},
    })
    args = {"description": "Resume", "prompt": "continue task", "model": "route",
            "resume_id": resume_id, "mode": "read_only"}
    resumed = invoke(agent, args, "resume-warm")
    assert resumed["status"] == "ok" and resumed["resume_id"] == resume_id
    diag = _saved_diagnostics(resumed)
    assert diag["model_calls"] == 2 and diag["turns"] == 2
    assert diag["input_tokens"] == 3000 and diag["cached_tokens"] == 2500
    assert diag["cache_hit_ratio"] == pytest.approx(2500 / 3000)
    assert diag["followup_cache_hit_ratio"] == pytest.approx(2500 / 3000)
    assert diag["transport_counts"] == {"http": 1, "websocket": 1}
    assert diag["status"] == "ok" and "error_code" not in diag


@pytest.mark.parametrize("case", [
    "valid_control", "missing_submission", "interactive_only", "second_interactive",
    "model_retry", "pre_submission_model", "lost_anchor", "short_journal",
])
def test_resume_unverifiable_boundaries_leave_only_outcome(
        tmp_path, fh_hook_relay, monkeypatch, isolated_home, hook_env, case):
    agent, sid, resume_id, directory = _resumable_child(
        tmp_path, fh_hook_relay.script, monkeypatch, isolated_home, name=case)
    user_headless = {"kind": "user", "prompt_source": True, "headless": True}
    new_call = _call_model(3, 1200, 900, out=1)

    rows = [user_headless, new_call]
    extra = {}
    if case == "missing_submission":
        rows = [new_call]
    elif case == "interactive_only":
        rows = [{"kind": "user", "prompt_source": True}, new_call]
    elif case == "second_interactive":
        rows = [user_headless, {"kind": "user", "prompt_source": True}, new_call]
    elif case == "model_retry":
        rows = [user_headless, {"kind": "model_retry"}, new_call]
    elif case == "pre_submission_model":
        rows = [new_call, user_headless]
    elif case == "lost_anchor":
        extra["rewrite_prefix"] = True
    elif case == "short_journal":
        extra["truncate_journal"] = True
        rows = []

    hook_env({
        "child_dir": str(directory),
        "rows": rows,
        **extra,
        "meta": ({"session_id": sid, "model": "fh/model", "model_calls": 3,
                   "input_tokens": 3200, "cached_tokens": 1900, "turn": 3}
                  if case == "valid_control" else
                  {"session_id": sid, "model": "fh/model", "model_calls": 12,
                   "input_tokens": 99999, "cached_tokens": 99999, "turn": 12}),
    })
    args = {"description": "Resume boundary", "prompt": "resume prompt", "model": "route",
            "resume_id": resume_id, "mode": "read_only"}
    resumed = invoke(agent, args, "resume-" + case)
    assert resumed["status"] == "ok"
    diag = _saved_diagnostics(resumed)
    if case == "valid_control":
        assert diag["model_calls"] == 1 and diag["turns"] == 1
        assert diag["followup_cache_hit_ratio"] == pytest.approx(900 / 1200)
    else:
        assert set(diag) == OUTCOME_ONLY_OK


RECOVERY_OUTCOME_CASES = {
    "A_late_interactive", "B_model_retry", "A_second_headless", "B_retry_after_finish",
    "C_resume_prompt_missing", "C_resume_prompt_mismatch", "C_legacy_no_report",
    "C_cold_late_interactive", "C_cold_model_retry", "C_cold_retry_after_finish",
    "C_legacy_omitted_resume_id",
}
COLD_EXPLICIT_CASES = {
    "C_cold_clean", "C_cold_late_interactive", "C_cold_model_retry", "C_cold_retry_after_finish",
    "C_legacy_no_report",
}


@pytest.mark.parametrize("case", [
    "A_late_interactive", "B_model_retry", "C_queued_retry_wait",
    "A_second_headless", "B_retry_after_finish", "C_resume_prompt_missing",
    "C_resume_prompt_mismatch", "C_nonresume_baseline_clean",
    "C_cold_clean", "C_cold_late_interactive", "C_cold_model_retry", "C_cold_retry_after_finish",
    "C_legacy_no_report", "C_legacy_omitted_resume_id",
])
def test_reopen_and_submit_recovers_running_marker_diagnostics(
        tmp_path, isolated_home, case):
    parent_srv = FakeResponses([[say("parent after recovery")]])
    try:
        models = {"route": {"provider": "Freehand", "model": "fh/model"}}
        h = make_session(tmp_path, parent_srv.url,
                         subagent=relay_config(str(tmp_path / "unused-relay.ps1"), models,
                                               default_model="route", auto_background=False, audit="off"),
                         auth="none", status_line=False)
        agent = Agent(h)
        agent.log_to_stderr = False
        agent.start()
        agent.save_meta()
        work = Path(agent.cfg["workdir"]).resolve()

        child_sid = uuid.uuid4().hex
        prompt_text = "delegated crash-recovery task\n"
        job_id = "job_" + uuid.uuid4().hex
        call_id = "call_crashed_" + uuid.uuid4().hex[:6]
        call_dir = agent.h / "subagents" / call_id
        call_dir.mkdir(parents=True)
        if case != "C_resume_prompt_missing":
            text_on_disk = "unrelated prompt text\n" if case == "C_resume_prompt_mismatch" else prompt_text
            (call_dir / "prompt.md").write_text(text_on_disk, encoding="utf-8")
        if case != "C_legacy_no_report":
            (call_dir / "report.json").write_text(json.dumps({
                "session_id": child_sid, "provider": "Freehand", "model": "fh/model", "cwd": str(work),
                "status": "ok",
            }), encoding="utf-8")

        legacy_omitted = case == "C_legacy_omitted_resume_id"
        has_prior_session = case not in COLD_EXPLICIT_CASES and not legacy_omitted
        if has_prior_session:
            prior_rows = [{"kind": "user", "headless": True, "text": "earlier"},
                          _call_model(1, 1000, 100, out=1)]
            prior_meta = {"session_id": child_sid, "model": "fh/model", "status": "idle",
                          "model_calls": 1, "input_tokens": 1000, "cached_tokens": 100, "turn": 1}
        else:
            prior_rows = []
            prior_meta = {"session_id": child_sid, "model": "fh/model", "status": "running"}
        child_dir = _child_tree(isolated_home, child_sid, work, meta=prior_meta, rows=prior_rows)
        before = diagnostics.baseline(child_dir)

        delegated_user = {"kind": "user", "source": prompt_text, "text": prompt_text, "headless": True}
        if case in ("A_late_interactive", "C_cold_late_interactive"):
            new_rows = [delegated_user,
                        {"kind": "user", "text": "person typed later interactively"},
                        _call_model(2 if has_prior_session else 1, 1500, 1200, out=1)]
        elif case == "A_second_headless":
            new_rows = [delegated_user, dict(delegated_user), _call_model(2, 1500, 1200, out=1)]
        elif case in ("B_model_retry", "C_cold_model_retry"):
            new_rows = [delegated_user, {"kind": "model_retry"},
                        _call_model(2 if has_prior_session else 1, 1500, 1200, out=1)]
        elif case in ("B_retry_after_finish", "C_cold_retry_after_finish"):
            new_rows = [delegated_user, _call_model(2 if has_prior_session else 1, 1500, 1200, out=1),
                        {"kind": "finish", "status": "done"}, {"kind": "model_retry"}]
        elif case in ("C_queued_retry_wait", "C_nonresume_baseline_clean"):
            new_rows = [
                delegated_user,
                {"kind": "user", "text": "queued note", "headless": True, "queued": True},
                {"kind": "user", "text": "context only note", "context_only": True},
                {"kind": "model_retry_wait", "layer": "stream", "attempt": 1, "status": 503, "wait_s": 0.5},
                _call_model(2, 1000, 800, out=1),
                _call_model(3, 2000, 1000, out=1),
            ]
        else:
            new_rows = [
                delegated_user,
                {"kind": "user", "text": "queued", "headless": True, "queued": True},
                {"kind": "user", "text": "context", "headless": True, "context_only": True},
                {"kind": "model_retry_wait", "layer": "stream", "attempt": 1, "status": 429, "wait_s": 0.25},
                _call_model(1, 1000, 100, out=1),
                _call_model(2, 2000, 1800, out=1),
            ]
        if case in RECOVERY_OUTCOME_CASES:
            post_meta = {"session_id": child_sid, "model": "fh/model", "status": "idle",
                         "model_calls": 25, "input_tokens": 70000, "cached_tokens": 60000, "turn": 7}
        elif case in ("C_queued_retry_wait", "C_nonresume_baseline_clean"):
            post_meta = {"session_id": child_sid, "model": "fh/model", "status": "idle",
                         "model_calls": 3, "input_tokens": 4000, "cached_tokens": 1900, "turn": 3}
        else:
            post_meta = {"session_id": child_sid, "model": "fh/model", "status": "idle",
                         "model_calls": 2, "input_tokens": 3000, "cached_tokens": 1900, "turn": 2}
        _append_journal(child_dir, new_rows)
        (child_dir / ".state" / "meta.json").write_text(json.dumps(post_meta), encoding="utf-8")

        # * "status" leads the JSON object for the 256-byte marker prefix probe.
        marker = {
            "status": "running", "job_id": job_id, "parent_call_id": call_id, "parent_turn": 1,
            "call_id": call_id, "background": False, "description": "Crashed Freehand child",
            "index": 0, "route": "route", "mode": "read_only", "cwd": str(work),
            "session_id": agent.meta["session_id"], "provider": "Freehand", "model": "fh/model",
            "started_at": datetime.now(UTC).isoformat(),
        }
        if case in COLD_EXPLICIT_CASES:
            marker["requested_resume_id"] = None
        elif not legacy_omitted:
            marker["requested_resume_id"] = "res-id-1"
        if has_prior_session:
            marker["relay_session_id"] = child_sid
            marker["diagnostics_baseline"] = before
        if case == "C_nonresume_baseline_clean":
            marker["requested_resume_id"] = None
        (call_dir / "meta.json").write_text(json.dumps(marker), encoding="utf-8")

        agent.cancel()
        reopened = Agent(h)
        reopened.log_to_stderr = False
        try:
            assert reopened.start() is True
            assert reopened.submit("continue") == ("replied", "parent after recovery")
        finally:
            reopened.cancel()

        recovered = json.loads((call_dir / "meta.json").read_text(encoding="utf-8"))
        assert recovered["status"] == "interrupted"
        diag = recovered["diagnostics"]
        saved_items = json.loads((agent.h / "transcript.json").read_text(encoding="utf-8"))["items"]
        assert all("diagnostics" not in item for item in saved_items)
        if case in RECOVERY_OUTCOME_CASES:
            assert diag == INTERRUPTED_ONLY
        elif case == "C_cold_clean":
            assert diag["status"] == "interrupted" and diag["error_code"] == "interrupted"
            assert diag["timed_out"] is False and diag["model_calls"] == 2 and diag["turns"] == 2
            assert diag["retry_waits"] == 1 and diag["cache_hit_ratio"] == pytest.approx(1900 / 3000)
            # * Cold follow-up excludes only the session's first model call.
            assert diag["input_tokens"] == 3000 and diag["cached_tokens"] == 1900
            assert diag["followup_input_tokens"] == 2000 and diag["followup_cached_tokens"] == 1800
            assert diag["followup_cache_hit_ratio"] == pytest.approx(0.9)
        else:
            assert diag["status"] == "interrupted" and diag["error_code"] == "interrupted"
            assert diag["model_calls"] == 2
            assert diag["input_tokens"] == 3000 and diag["cached_tokens"] == 1800
            assert diag["followup_cache_hit_ratio"] == pytest.approx(1800 / 3000)
    finally:
        parent_srv.close()


def test_two_running_markers_for_same_child_both_outcome_only(tmp_path, isolated_home):
    parent_srv = FakeResponses([[say("parent after recovery")]])
    try:
        models = {"route": {"provider": "Freehand", "model": "fh/model"}}
        h = make_session(tmp_path, parent_srv.url,
                         subagent=relay_config(str(tmp_path / "unused-relay.ps1"), models,
                                               default_model="route", auto_background=False, audit="off"),
                         auth="none", status_line=False)
        agent = Agent(h)
        agent.log_to_stderr = False
        agent.start()
        agent.save_meta()
        work = Path(agent.cfg["workdir"]).resolve()

        child_sid = uuid.uuid4().hex
        prompt_text = "shared delegated task\n"
        prior_rows = [{"kind": "user", "headless": True, "text": "earlier"}, _call_model(1, 800, 100, out=1)]
        prior_meta = {"session_id": child_sid, "model": "fh/model", "status": "idle",
                      "model_calls": 1, "input_tokens": 800, "cached_tokens": 100, "turn": 1}
        child_dir = _child_tree(isolated_home, child_sid, work, meta=prior_meta, rows=prior_rows)
        before = diagnostics.baseline(child_dir)
        _append_journal(child_dir, [{"kind": "user", "source": prompt_text, "text": prompt_text,
                                     "headless": True}, _call_model(2, 1200, 1000, out=1)])
        (child_dir / ".state" / "meta.json").write_text(
            json.dumps({"session_id": child_sid, "model": "fh/model", "status": "idle",
                        "model_calls": 2, "input_tokens": 2000, "cached_tokens": 1100, "turn": 2}),
            encoding="utf-8")

        call_dirs = []
        for tag in ("a", "b"):
            call_id = "call_overlap_" + tag
            call_dir = agent.h / "subagents" / call_id
            call_dir.mkdir(parents=True)
            (call_dir / "prompt.md").write_text(prompt_text, encoding="utf-8")
            (call_dir / "report.json").write_text(json.dumps({
                "session_id": child_sid, "provider": "Freehand", "model": "fh/model", "cwd": str(work),
                "status": "ok",
            }), encoding="utf-8")
            marker = {
                "status": "running", "job_id": "job_" + uuid.uuid4().hex, "parent_call_id": call_id,
                "parent_turn": 1, "call_id": call_id, "background": False, "description": "Overlapping child",
                "index": 0, "route": "route", "mode": "read_only", "cwd": str(work),
                "session_id": agent.meta["session_id"], "provider": "Freehand", "model": "fh/model",
                "started_at": datetime.now(UTC).isoformat(), "requested_resume_id": "res-overlap-" + tag,
                "relay_session_id": child_sid, "diagnostics_baseline": before,
            }
            (call_dir / "meta.json").write_text(json.dumps(marker), encoding="utf-8")
            call_dirs.append(call_dir)

        agent.cancel()
        reopened = Agent(h)
        reopened.log_to_stderr = False
        try:
            assert reopened.start() is True
            assert reopened.submit("continue") == ("replied", "parent after recovery")
        finally:
            reopened.cancel()

        for call_dir in call_dirs:
            recovered = json.loads((call_dir / "meta.json").read_text(encoding="utf-8"))
            assert recovered["status"] == "interrupted"
            assert recovered["diagnostics"] == INTERRUPTED_ONLY
    finally:
        parent_srv.close()


def test_concurrent_resume_same_child_in_one_manager_both_outcome_only(
        tmp_path, fh_hook_relay, monkeypatch, isolated_home, hook_env):
    agent, sid, resume_id, directory = _resumable_child(
        tmp_path, fh_hook_relay.script, monkeypatch, isolated_home, name="conc-base",
        extra_subagent={"max_parallel": 2, "audit": "off"})
    journal_path = directory / "log" / "journal.jsonl"
    offset_before = journal_path.stat().st_size
    listener = socket.create_server(("127.0.0.1", 0), backlog=8)
    listener.settimeout(30)
    hook_env({"barrier_port": listener.getsockname()[1]})
    args = {"description": "Concurrent resume", "prompt": "continue task", "model": "route",
            "resume_id": resume_id, "mode": "read_only"}
    clients = []
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = {tag: pool.submit(invoke, agent, dict(args), "resume-conc-" + tag)
                       for tag in ("a", "b")}
            # * Both stub relays block on loopback until released, proving two processes overlap in one Manager.
            pids = []
            for _ in range(2):
                conn, _addr = listener.accept()
                conn.settimeout(30)
                clients.append(conn)
                data = b""
                while not data.endswith(b"\n"):
                    chunk = conn.recv(64)
                    assert chunk
                    data += chunk
                pids.append(int(data.strip()))
            assert len(set(pids)) == 2

            traces = [json.loads(p.read_text(encoding="utf-8"))
                      for p in Path(fh_hook_relay.traces).glob("trace-*.json")]
            resume_traces = [t for t in traces if t.get("resume")]
            assert len(resume_traces) == 2 and {t["pid"] for t in resume_traces} == set(pids)
            prompt_text = resume_traces[0]["prompt"]
            assert resume_traces[1]["prompt"] == prompt_text

            # * Publish a single clean in-window delta while both processes are held at the barrier.
            added_rows = [
                {"kind": "user", "source": prompt_text, "text": prompt_text, "headless": True},
                _call_model(3, 2000, 1500, rin=1, out=1, transport="http"),
                _call_model(4, 1000, 1000, rin=1, out=1, transport="http"),
            ]
            _append_journal(directory, added_rows)
            (directory / ".state" / "meta.json").write_text(json.dumps({
                "session_id": sid, "model": "fh/model", "status": "idle",
                "model_calls": 4, "input_tokens": 5000, "cached_tokens": 3500, "turn": 4,
            }), encoding="utf-8")

            for conn in clients:
                conn.sendall(b"1")
            results = {tag: futures[tag].result(timeout=60) for tag in ("a", "b")}
    finally:
        for conn in clients:
            conn.close()
        listener.close()

    tail_lines = journal_path.read_bytes()[offset_before:].decode("utf-8").splitlines()
    tail_rows = [json.loads(line) for line in tail_lines]
    assert tail_rows == added_rows
    assert sum(1 for r in tail_rows if r.get("kind") == "user" and r.get("headless") is True) == 1

    assert set(results) == {"a", "b"} and results["a"]["metadata"] != results["b"]["metadata"]
    job_ids = []
    for res in results.values():
        assert res["status"] == "ok" and res.get("resume_id") == resume_id
        saved_meta = json.loads(Path(res["metadata"]).read_text(encoding="utf-8"))
        job_ids.append(saved_meta["job_id"])
        diag = _saved_diagnostics(res)
        assert diag == {"status": "ok", "timed_out": False}
    assert len(set(job_ids)) == 2


def test_child_measurements_rejected_when_report_identity_conflicts(
        tmp_path, relay, monkeypatch, isolated_home):
    agent = _agent(tmp_path, relay.script)
    work = Path(agent.cfg["workdir"]).resolve()

    sid_control = uuid.uuid4().hex
    _child_tree(isolated_home, sid_control, work,
                meta={"status": "idle", "model_calls": 1, "input_tokens": 500, "cached_tokens": 100, "turn": 1},
                rows=[{"kind": "user", "headless": True, "text": "task"}, _call_model(1, 500, 100, out=1)])
    _stub_env(monkeypatch, SCENARIO="none", SESSION_ID=sid_control)
    control = invoke(agent, {"description": "Control", "prompt": "task", "model": "route"}, "id-ok")
    assert control["status"] == "ok"
    assert _saved_diagnostics(control)["model_calls"] == 1

    sid_bad = uuid.uuid4().hex
    _child_tree(isolated_home, sid_bad, work,
                meta={"status": "idle", "model_calls": 1, "input_tokens": 500, "cached_tokens": 100, "turn": 1},
                rows=[{"kind": "user", "headless": True, "text": "task"}, _call_model(1, 500, 100, out=1)])
    _stub_env(monkeypatch, SCENARIO="none", SESSION_ID=sid_bad)
    set_freehand_report(monkeypatch, exit_code=0, status="ok", session_id=sid_bad,
                        model="other-model-not-this-route", cwd=str(work))
    mismatched = invoke(agent, {"description": "Mismatch", "prompt": "task", "model": "route"}, "id-bad")
    diag = _saved_diagnostics(mismatched)
    assert set(diag) <= {"status", "timed_out", "error_code", "error_status"}
    assert "model_calls" not in diag and "peak_context_tokens" not in diag


def test_legacy_checkpoint_compaction_and_summary_chain_continuity_guard(tmp_path):
    directory = tmp_path / "legacy-compact"
    (directory / ".state").mkdir(parents=True)
    (directory / ".state" / "meta.json").write_text("{}", encoding="utf-8")
    rows = [
        # * Legacy compaction receipts need compacted_items; bare ok without action facts does not count.
        {"kind": "tool_result", "tool": "checkpoint", "status": "ok", "compacted_items": 3},
        {"kind": "tool_result", "tool": "checkpoint", "status": "ok"},
        {"kind": "tool_result", "tool": "checkpoint", "status": "ok", "action": "compact", "compacted_items": 2},
        {"kind": "tool_result", "tool": "checkpoint", "status": "ok", "action": "compact", "ok": False},
        _call_model(1, 100, 0, rin=0, out=2, model="m1"),
        _call_model(1, 50, 0, rin=0, out=9, model="m1", purpose="compaction"),
        _call_model(2, 120, 0, rin=0, out=1, model="m1"),
    ]
    _write_journal(directory, rows)
    diag = diagnostics.collect(directory, None)
    assert diag["compactions"] == 2
    assert diag["model_calls"] == 3 and diag["reasoning_drop_events"] == 1
    assert diag["reasoning_items_out_total"] == 12 and diag["reasoning_items_in_total"] == 0
