"""Regression coverage for configurable, fail-closed subagent workspace audits."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import pytest

import test_subagent as fixtures
from fakes import call, say
from freehand import session
from freehand.runtime import subagent


relay = fixtures.relay
job_session = fixtures.job_session
relay_gate = fixtures.relay_gate


def _make_agent(tmp_path: Path, relay, **overrides):
    models = {"route": {"provider": "Pi", "model": "pi/model"}}
    config = fixtures.relay_config(relay.script, models, default_model="route", **overrides)
    return fixtures.make_agent(tmp_path, config)


def _invoke(agent, *, mode="read_only", prompt="none", background=False):
    return fixtures.invoke(agent, {
        "description": "Workspace audit",
        "prompt": prompt,
        "model": "route",
        "mode": mode,
        "background": background,
    })


def _full_integrity(result: dict) -> dict:
    metadata = json.loads(Path(result["metadata"]).read_text(encoding="utf-8"))
    return metadata["integrity"]


def _deny_lstat(monkeypatch, target: Path) -> None:
    real_lstat = Path.lstat

    def fail_target(path, *args, **kwargs):
        if path == target:
            raise PermissionError("fixture filesystem read failure")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", fail_target)


def test_audit_timeout_settings_default_round_trip_and_validation(isolated_home):
    """The public settings API persists the new deadline and rejects invalid values without a rewrite."""
    isolated_home.mkdir()
    default = session.subagent_settings(session.read_settings().get("subagent"))
    assert default["audit_timeout_s"] == 30

    for value in (1, 17, 3600):
        saved = session.save_subagent_settings({"action": "update", "values": {"audit_timeout_s": value}})
        assert saved["audit_timeout_s"] == value
        stored = session.read_settings()["subagent"]
        assert stored["audit_timeout_s"] == value
        assert session.subagent_settings(stored)["audit_timeout_s"] == value

    for value in (0, 3601, True, 1.5, "17", None):
        before = session.settings_path().read_bytes()
        with pytest.raises(ValueError):
            session.save_subagent_settings({"action": "update", "values": {"audit_timeout_s": value}})
        assert session.settings_path().read_bytes() == before


@pytest.mark.parametrize("mode", ["read_only", "no_tools"])
@pytest.mark.parametrize("kind", ["timeout", "read_error", "busy"])
def test_restricted_incomplete_audit_cause_status_and_continuation(tmp_path, relay, monkeypatch, mode, kind):
    """Each incomplete cause stays distinct, preserves provider success, and cannot create a continuation."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "none")
    agent = _make_agent(tmp_path, relay)
    workers = None
    if kind == "timeout":
        monkeypatch.setattr(subagent, "AUDIT_MAX_SECONDS", 0)
    elif kind == "busy":
        workers = threading.BoundedSemaphore(1)
        assert workers.acquire(blocking=False)
        monkeypatch.setattr(subagent, "_AUDIT_WORKERS", workers)
    else:
        blocked = Path(agent.cfg["workdir"]).resolve() / "blocked.txt"
        blocked.write_text("blocked", encoding="utf-8")
        _deny_lstat(monkeypatch, blocked)

    try:
        result = _invoke(agent, mode=mode)
    finally:
        if workers is not None:
            workers.release()

    assert result["status"] == "error"
    assert result["underlying_status"] == "ok"
    assert result["resume_id"] is None
    for integrity in (result["integrity"], _full_integrity(result)):
        assert integrity["status"] == "incomplete"
        assert integrity["incomplete"] is True
        assert integrity["reason_kind"] == kind
    catalog = Path(agent.h) / "subagents" / "sessions.json"
    assert not catalog.exists() or json.loads(catalog.read_text(encoding="utf-8")) == {}


def test_confirmed_change_and_read_error_share_one_incomplete_snapshot(tmp_path, relay, monkeypatch):
    """A visible child write remains a violation while an unrelated read failure explains incompleteness."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "create")
    agent = _make_agent(tmp_path, relay)
    work = Path(agent.cfg["workdir"]).resolve()
    blocked = work / "blocked.txt"
    blocked.write_text("blocked", encoding="utf-8")
    _deny_lstat(monkeypatch, blocked)

    result = _invoke(agent, prompt="create")

    assert result["status"] == "violation"
    assert result["underlying_status"] == "ok"
    assert result["resume_id"] is None
    created = str((work / "created.txt").resolve())
    unreadable = str(blocked.resolve())
    for integrity in (result["integrity"], _full_integrity(result)):
        assert integrity["status"] == "changed"
        assert integrity["incomplete"] is True
        assert integrity["reason_kind"] == "read_error"
        assert created in integrity["created"]
        assert unreadable in integrity["unreadable"]


def test_mixed_overlap_incomplete_audit_keeps_restricted_error_and_writer_ok(
        job_session, relay_gate, monkeypatch):
    """Shared mixed snapshots preserve overlap and read error without attributing the writer's change."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "mixed-access")
    tools = [
        call("subagent", 1, description="Restricted", prompt="restricted", model="route",
             mode="read_only", execution="parallel"),
        call("subagent", 2, description="Writer", prompt="writer", model="route",
             mode="read_write", execution="parallel"),
    ]
    agent, _, pool = job_session([tools, [say("finished")]])
    work = Path(agent.cfg["workdir"]).resolve()
    blocked = work / "blocked.txt"
    blocked.write_text("blocked", encoding="utf-8")
    _deny_lstat(monkeypatch, blocked)
    running = pool.submit(agent.submit, "Run a reader and a writer together")
    try:
        children = [relay_gate.next(), relay_gate.next()]
        for child in children:
            relay_gate.release(child["pid"])
        assert running.result(timeout=20) == ("replied", "finished")
    finally:
        if not running.done():
            agent.cancel()
    assert (work / "created.txt").read_text(encoding="utf-8") == "created"
    assert blocked.read_text(encoding="utf-8") == "blocked"
    outputs = fixtures.tool_outputs(agent)
    by_mode = {result["mode"]: result for result in outputs}
    assert set(by_mode) == {"read_only", "read_write"}
    created = str((work / "created.txt").resolve())
    unreadable = str(blocked.resolve())
    restricted = by_mode["read_only"]
    assert restricted["status"] == "error" and restricted["underlying_status"] == "ok"
    assert restricted["resume_id"] is None
    for integrity in (restricted["integrity"], _full_integrity(restricted)):
        assert integrity["status"] == "observed"
        assert integrity["incomplete"] is True
        assert integrity["reason_kind"] == "read_error"
        assert integrity["concurrent_read_write_in_same_cwd"] is True
        assert created in integrity["created"] and unreadable in integrity["unreadable"]
        assert integrity["reason"]
    writer = by_mode["read_write"]
    assert writer["status"] == "ok" and "underlying_status" not in writer
    for integrity in (writer["integrity"], _full_integrity(writer)):
        assert integrity["status"] == "observed"
        assert integrity["incomplete"] is True
        assert integrity["reason_kind"] == "read_error"
        assert integrity["concurrent_read_write_in_same_cwd"] is True
        assert created in integrity["created"] and unreadable in integrity["unreadable"]
        assert integrity["reason"]


def test_default_timeout_module_hook_reaches_background_result(tmp_path, relay, monkeypatch):
    """An explicit built-in default still uses the legacy module hook in a real background job."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "none")
    monkeypatch.setattr(subagent, "AUDIT_MAX_SECONDS", 0)
    agent = _make_agent(tmp_path, relay, audit_timeout_s=30)
    receipt = _invoke(agent, background=True)
    assert receipt["status"] == "started" and receipt["background"] is True
    job_id = receipt["job_id"]
    try:
        waited = json.loads(agent.subagent_jobs.tool({
            "action": "wait", "job_ids": [job_id], "wait_for": "all", "timeout_s": 20,
        }))
    finally:
        if agent.has_background_jobs():
            agent.subagent_jobs.cancel([job_id])

    assert waited["status"] == "ok", waited
    result, = waited["completed"]
    assert result["job_id"] == job_id
    assert result["status"] == "error" and result["underlying_status"] == "ok"
    assert result["integrity"]["status"] == "incomplete"
    assert result["integrity"]["incomplete"] is True
    assert result["integrity"]["reason_kind"] == "timeout"
    assert _full_integrity(result)["reason_kind"] == "timeout"


def test_custom_audit_timeout_reaches_background_result(tmp_path, relay, monkeypatch):
    """A custom deadline overrides the module hook while a real background filesystem read is released."""
    monkeypatch.setenv("FREEHAND_TEST_STUB_SCENARIO", "none")
    monkeypatch.setattr(subagent, "AUDIT_MAX_SECONDS", 0)
    agent = _make_agent(tmp_path, relay, audit_timeout_s=5)
    target = Path(agent.cfg["workdir"]).resolve() / "read.txt"
    target.write_bytes(b"content")
    info = target.stat()
    identity = (info.st_dev, info.st_ino)
    read_started, release_read = threading.Event(), threading.Event()
    real_read = os.read

    def blocking_read(descriptor, count):
        opened = os.fstat(descriptor)
        if (opened.st_dev, opened.st_ino) == identity and not read_started.is_set():
            read_started.set()
            if not release_read.wait(10):
                raise OSError("fixture read was not released")
        return real_read(descriptor, count)

    monkeypatch.setattr(os, "read", blocking_read)
    receipt = _invoke(agent, background=True)
    assert receipt["status"] == "started" and receipt["background"] is True
    job_id = receipt["job_id"]
    try:
        assert read_started.wait(10), "the background audit did not reach the filesystem boundary"
        release_read.set()
        waited = json.loads(agent.subagent_jobs.tool({
            "action": "wait", "job_ids": [job_id], "wait_for": "all", "timeout_s": 20,
        }))
    finally:
        release_read.set()
        if agent.has_background_jobs():
            agent.subagent_jobs.cancel([job_id])

    assert waited["status"] == "ok", waited
    result, = waited["completed"]
    assert result["status"] == "ok" and "underlying_status" not in result
    assert result["integrity"]["status"] == "clean"
    assert result["integrity"]["incomplete"] is False
    assert result["integrity"]["reason_kind"] == ""
