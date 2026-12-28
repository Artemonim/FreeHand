"""Workbench actions are offline, user-triggered, scoped and recoverable."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import time
from urllib.parse import quote

import pytest

from conftest import symlink_or_skip
from freehand import session, ui_state, workbench
from freehand.runtime import auth
from freehand.snapshots import SnapshotError
from waiting import wait_until
from test_server import Client


@pytest.fixture()
def client(tmp_path):
    c = Client(tmp_path / "project")
    session.set_trust(c.hub.cwd, True)
    yield c
    c.close()


def create(client, no_project=False):
    status, data = client.request("/api/sessions", {"project": None} if no_project else {})
    assert status == 200, data
    return data["id"]


def get(client, action, sid=None, **data):
    args = {**({"session": sid} if sid else {}), **data}
    query = "&".join(f"{key}={quote(str(value))}" for key, value in args.items())
    return client.request(f"/api/workbench/{action}?{query}")


def post(client, route, sid=None, **data):
    return client.request(f"/api/workbench/{route}", {"session": sid, **data})


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                           "-c", "commit.gpgsign=false", *args], cwd=cwd, capture_output=True,
                          text=True, check=True).stdout


def test_state_survives_server_ports_and_merges_separate_drafts(client, tmp_path):
    assert post(client, "state", changes={"freehand.drafts": {"a": "first"}, "freehand.sideWidth": "333"})[0] == 200
    assert post(client, "state", changes={"freehand.drafts": {"b": "second"}})[0] == 200
    assert post(client, "state", changes={"freehand.drafts": {"a": "new"}})[0] == 200
    other = Client(tmp_path / "another")
    try:
        data = get(other, "state")[1]
        assert json.loads(data["freehand.drafts"]) == {"a": "new", "b": "second"}
        assert data["freehand.sideWidth"] == "333" and client.base != other.base
        assert other.request("/api/workbench/state", token=False)[0] == 403
        assert other.request("/api/workbench/state", {"changes": {}}, headers={"Origin": "https://bad.test"})[0] == 403
        assert post(other, "state", changes={"not-a-preference": "x"})[0] == 400
        if os.name != "nt":
            assert (auth.home() / "workbench.sqlite3").stat().st_mode & 0o777 == 0o600
    finally:
        other.close()
    assert post(client, "state", changes={"freehand.drafts": {"a": None}})[0] == 200
    assert json.loads(get(client, "state")[1]["freehand.drafts"]) == {"b": "second"}


def test_explorer_independent_of_replies_and_symlink_boundaries(client, tmp_path):
    sid = create(client, True)
    cwd = client.hub.controller(sid).cwd
    (cwd / "notes").mkdir()
    (cwd / "notes" / "report.csv").write_text('name,value\n"A,B","<script>"\n', encoding="utf-8")
    assert get(client, "files", sid, path="../")[0] == 403
    info = client.request(f"/api/sessions/{sid}/file-preview?path=notes/report.csv")[1]
    assert info["kind"] == "csv" and info["rows"][1] == ["A,B", "<script>"]
    assert not (client.hub.cwd / "notes").exists()
    assert get(client, "files", sid, root="session")[1]["root"].endswith(sid)
    symlink_or_skip(cwd / "outside", tmp_path, target_is_directory=True)
    status, data = get(client, "files", sid)
    assert status == 200 and [f["name"] for f in data["items"]] == ["notes"]
    assert get(client, "files", sid, path="outside")[0] == 403


def test_pdf_is_data_only_with_size_and_magic_checks(client):
    sid = create(client)
    path = client.hub.cwd / "report.pdf"
    path.write_bytes(b"%PDF-1.4\n%%EOF")
    assert client.request(f"/api/sessions/{sid}/file-preview?path=report.pdf")[1]["kind"] == "pdf"
    headers, data = client.raw(f"/api/sessions/{sid}/pdf?path=report.pdf")
    assert data == path.read_bytes() and headers["Content-Type"] == "application/pdf"
    assert "sandbox" in headers["Content-Security-Policy"]
    path.write_text("<script>evil()</script>")
    assert client.request(f"/api/sessions/{sid}/pdf?path=report.pdf")[0] == 415
    path.write_bytes(b"%PDF-" + b"x" * 30_000_000)
    assert client.request(f"/api/sessions/{sid}/file-preview?path=report.pdf")[0] == 413


def test_export_and_project_promotion_preserve_old_context(client, tmp_path):
    sid = create(client, True)
    c = client.hub.controller(sid)
    (c.cwd / "a.txt").write_text("hello")
    old_cfg = (c.dir / "config.json").read_bytes()
    c.agent.save_transcript()
    old_transcript = (c.dir / "transcript.json").read_bytes()
    target = tmp_path / "copy.txt"
    assert post(client, "save-as", sid, path="a.txt", destination=str(target))[0] == 200
    assert target.read_text() == "hello"
    assert post(client, "save-as", sid, path="a.txt", destination=str(target))[0] == 409
    project = tmp_path / "promoted"
    assert post(client, "promote", sid, destination=str(project))[0] == 200
    assert (project / "a.txt").read_text() == "hello" and (c.cwd / "a.txt").exists()
    assert (c.dir / "config.json").read_bytes() == old_cfg
    assert (c.dir / "transcript.json").read_bytes() == old_transcript
    assert session.trust(project) is None


def test_empty_and_trashed_sessions_keep_workspace_ownership(client):
    sid = create(client, True)
    cwd = client.hub.controller(sid).cwd
    (cwd / "asset").write_bytes(b"12345")
    row = get(client, "workspaces")[1]["items"][0]
    assert row["owners"][0]["id"] == sid and row["bytes"] == 5
    assert post(client, "cleanup", id=cwd.name, confirm=cwd.name)[0] == 409
    client.request(f"/api/sessions/{sid}/delete", {})
    row = get(client, "workspaces")[1]["items"][0]
    assert row["owners"][0]["trash"]
    assert post(client, "cleanup", id=cwd.name, confirm=cwd.name)[0] == 409
    assert post(client, "restore", id=sid)[1]["id"] == sid
    assert (session.sessions_dir() / sid).is_dir() and (cwd / "asset").read_bytes() == b"12345"
    client.request(f"/api/sessions/{sid}/delete", {})
    assert post(client, "purge", id=sid, confirm="wrong")[0] == 400
    assert post(client, "purge", id=sid, confirm=sid)[0] == 200
    assert post(client, "cleanup", id=cwd.name, confirm=cwd.name)[0] == 200
    assert not cwd.exists()


def test_advanced_settings_and_skill_management(client):
    legacy = {"space": {"command": "/path with spaces/server", "args": ["one two", ""],
                        "env": {"HOME": "a b", "ARG": "a=b"}}}
    session.save_setting("mcp_servers", legacy)
    config = {"provider": "openai-chat", "api_base": "https://gateway.example/v1", "api_key_env": "CUSTOM_API_KEY",
              "request_extra": {"temperature": 0.1}, "bash_timeout_s": 30}
    assert post(client, "advanced", values=config)[0] == 200
    advanced = get(client, "advanced")[1]["values"]
    assert advanced["request_extra"] == {"temperature": 0.1} and "mcp_servers" not in advanced
    assert session.read_settings()["mcp_servers"] == legacy
    for value in ("http://remote.example/v1", "https://user:password@example.com", "file:///tmp/api"):
        assert post(client, "advanced", values={"api_base": value})[0] == 400
    assert post(client, "advanced", values={"unknown": True})[0] == 400
    assert post(client, "skill", name="writer", text="# Writer\nUseful skill")[0] == 200
    assert post(client, "skill", name="writer", text="replacement")[0] == 409
    assert post(client, "skill", name="writer", text="replacement", replace=True)[0] == 200
    assert get(client, "skills")[1]["items"][0]["text"] == "replacement"
    assert post(client, "skill", name="../escape", text="bad")[0] == 400
    assert post(client, "skill", name="writer", remove=True, confirm=True)[0] == 200
    assert not get(client, "skills")[1]["items"]


def test_git_operations_and_isolated_worktree(client):
    sid = create(client)
    cwd = client.hub.cwd
    git(cwd, "init", "-b", "main")
    (cwd / "a space.txt").write_text("first\n")
    assert post(client, "git", sid, action="stage", paths=["a space.txt"])[0] == 200
    assert get(client, "git", sid)[1]["files"][0]["index"] == "A"
    assert post(client, "git", sid, action="unstage", paths=["a space.txt"])[0] == 200
    assert get(client, "git", sid)[1]["files"][0]["index"] == "?"
    git(cwd, "add", ".")
    git(cwd, "commit", "-m", "initial")
    (cwd / "a space.txt").write_text("second\n")
    diff = get(client, "git-diff", sid, path="a space.txt")[1]
    assert "+second" in diff["patch"] and "-first" in diff["patch"]
    assert post(client, "git", sid, action="discard", paths=["a space.txt"])[0] == 400
    assert post(client, "git", sid, action="discard", paths=["a space.txt"], confirm=True)[0] == 200
    assert (cwd / "a space.txt").read_text() == "first\n"
    assert post(client, "git", sid, action="stage", paths=["../outside"])[0] == 403
    status, new = post(client, "git", sid, action="worktree-add", branch="task-isolated")
    assert status == 200, new
    path = Path(new["path"])
    assert path.is_dir() and path != cwd
    (path / "a space.txt").write_text("isolated\n")
    assert (cwd / "a space.txt").read_text() == "first\n"
    assert post(client, "git", sid, action="worktree-remove", path=str(path), confirm=True)[0] == 409
    git(path, "restore", "a space.txt")
    assert post(client, "git", sid, action="worktree-remove", path=str(path), confirm=True)[0] == 200
    assert not path.exists()


def test_terminal_interaction_interrupt_and_owner_isolation(client):
    sid, other = create(client), create(client, True)
    status, terminal = post(client, "terminal", sid, action="start")
    assert status == 200, terminal
    tid = terminal["id"]
    assert post(client, "terminal", other, action="input", id=tid, text="echo wrong\n")[0] == 404
    assert post(client, "terminal", sid, action="input", id=tid, text="printf 'term-%s\\n' ready\n")[0] == 200
    def output():
        return get(client, "terminals", sid, id=tid)[1]["items"][0]["output"]
    wait_until(lambda: "term-ready" in output(), what="interactive terminal output")
    assert post(client, "terminal", sid, action="resize", id=tid, rows=40, cols=110)[0] == 200
    post(client, "terminal", sid, action="input", id=tid, text="sleep 30\n")
    time.sleep(0.2)
    assert post(client, "terminal", sid, action="input", id=tid, text="\x03")[0] == 200
    post(client, "terminal", sid, action="input", id=tid, text="printf 'after-%s\\n' interrupt\n")
    wait_until(lambda: "after-interrupt" in output(), what="terminal interrupt")
    assert post(client, "terminal", sid, action="close", id=tid)[0] == 200
    assert not get(client, "terminals", sid)[1]["items"]
    assert client.hub.controller(sid).agent.meta["model_calls"] == 0


def test_safe_undo_preserves_other_files_and_refuses_same_file_edit(client):
    sid = create(client)
    c = client.hub.controller(sid)
    file = c.cwd / "mine.txt"
    file.write_text("before")
    commit = c.snaps.checkpoint("turn A")
    file.write_text("after A")
    c.report_changes(commit)
    (c.cwd / "external.txt").write_text("not the model")
    assert client.request(f"/api/sessions/{sid}/undo", {})[0] == 200
    assert file.read_text() == "before" and (c.cwd / "external.txt").read_text() == "not the model"
    commit = c.snaps.checkpoint("another A")
    file.write_text("A")
    c.report_changes(commit)
    file.write_text("later editor")
    status, data = client.request(f"/api/sessions/{sid}/undo", {})
    assert status == 409 and "changed after" in data["error"]
    assert file.read_text() == "later editor"


def test_safe_undo_refuses_ambiguous_overlapping_turns(client):
    a, b = [client.hub.controller(create(client)) for _ in range(2)]
    ca = a.snaps.checkpoint("A start")
    cb = b.snaps.checkpoint("B start")
    (a.cwd / "shared.txt").write_text("overlap")
    b.report_changes(cb)
    a.report_changes(ca)
    with pytest.raises(SnapshotError, match="overlapped"):
        a.snaps.undo()
    assert (a.cwd / "shared.txt").read_text() == "overlap"


def test_health_invalid_config_backup_and_no_model_calls(client):
    session.settings_path().write_text("{broken")
    data = get(client, "health")[1]
    assert not data["config_ok"] and data["git"]
    assert client.request("/api/sessions", {"project": None})[0] == 409
    status, done = post(client, "repair-config", confirm=True)
    assert status == 200 and Path(done["backup"]).read_text() == "{broken"
    reset = session.read_settings()
    assert set(reset) == {"connections_version", "active_connection", "connections"}
    assert session.active_profile(reset) == {} and get(client, "health")[1]["config_ok"]
    assert get(client, "usage")[1]["items"] == []
    assert get(client, "tasks")[1]["items"] == []
    assert get(client, "not-a-route")[0] == 409


def test_state_bad_values_are_transactional():
    ui_state.patch({"freehand.drafts": {"A": "kept"}})
    with pytest.raises(ValueError):
        ui_state.patch({"freehand.drafts": {"A": "bad"}, "freehand.large": 123})
    assert json.loads(ui_state.read()["freehand.drafts"])["A"] == "kept"


def test_out_of_order_unload_writes_cannot_replace_newer_draft():
    ui_state.patch({"freehand.drafts": {"A": "new"}}, "tab", 2)
    ui_state.patch({"freehand.drafts": {"A": "old", "B": "other"}}, "tab", 1)
    assert json.loads(ui_state.read()["freehand.drafts"]) == {"A": "new", "B": "other"}
    ui_state.patch({"freehand.drafts": {"A": None}}, "tab", 3)
    ui_state.patch({"freehand.drafts": {"A": "new"}}, "tab", 2)
    assert json.loads(ui_state.read()["freehand.drafts"]) == {"B": "other"}


def test_explicit_project_move_leaves_original_context_and_empty_folder(client, tmp_path):
    sid = create(client, True)
    c = client.hub.controller(sid)
    (c.cwd / "a.txt").write_text("move me")
    destination = tmp_path / "moved-project"
    assert post(client, "promote", sid, destination=str(destination), move=True)[0] == 400
    status, data = post(client, "promote", sid, destination=str(destination), move=True, confirm=True)
    assert status == 200 and not data["original_kept"]
    assert (destination / "a.txt").read_text() == "move me" and c.cwd.is_dir() and not list(c.cwd.iterdir())
    assert session.info(c.dir)["cwd"] == str(c.cwd)


def test_legacy_or_unfinished_undo_is_not_assumed_to_be_this_sessions_work(client):
    sid = create(client)
    c = client.hub.controller(sid)
    c.snaps.checkpoint("no recorded turn end")
    (c.cwd / "external.txt").write_text("unknown authorship")
    status, data = client.request(f"/api/sessions/{sid}/undo", {})
    assert status == 409 and "authorship" in data["error"]
    assert (c.cwd / "external.txt").read_text() == "unknown authorship"


def test_git_commit_branch_remote_configuration_and_history(client):
    sid = create(client)
    cwd = client.hub.cwd
    git(cwd, "init", "-b", "main")
    git(cwd, "config", "user.name", "Workbench test")
    git(cwd, "config", "user.email", "workbench@example.invalid")
    git(cwd, "config", "commit.gpgsign", "false")
    git(cwd, "config", "core.hooksPath", str(cwd / "no-hooks"))
    (cwd / "note.txt").write_text("hello\n")
    assert post(client, "git", sid, action="stage", paths=["note.txt"])[0] == 200
    assert post(client, "git", sid, action="commit", message="Workbench commit")[0] == 200
    state = get(client, "git", sid)[1]
    sha = state["log"].split("\t")[0]
    assert "+hello" in get(client, "git-commit", sid, commit=sha)[1]["patch"]
    assert get(client, "git-commit", sid, commit="--help")[0] == 400
    assert post(client, "git", sid, action="branch", branch="review")[0] == 200
    assert post(client, "git", sid, action="switch", branch="main")[0] == 200
    assert post(client, "git", sid, action="branch-delete", branch="review", confirm=True)[0] == 200
    assert post(client, "git", sid, action="remote-add", name="origin", url="https://example.invalid/repo.git",
                confirm=True)[0] == 200
    assert get(client, "git", sid)[1]["remotes"] == ["origin"]
    assert post(client, "git", sid, action="remote-remove", name="origin", confirm=True)[0] == 200
    assert not get(client, "git", sid)[1]["remotes"]
    assert post(client, "git", sid, action="remote-add", name="bad", url="ext::echo bad", confirm=True)[0] == 400
    assert post(client, "git", sid, action="push")[0] == 400  # no network operation without an explicit user action


def test_editor_argv_and_busy_folder_writes(client, monkeypatch):
    sid = create(client)
    c = client.hub.controller(sid)
    (c.cwd / "a space.py").write_text("pass\n")
    calls = []
    monkeypatch.setattr(workbench, "run", lambda cwd, args, timeout=20: calls.append(args) or "")
    assert post(client, "editor", sid, editor="code", path="a space.py", line=7)[0] == 200
    assert calls == [["code", "--goto", str(c.cwd / "a space.py") + ":7"]]
    assert post(client, "editor", sid, editor="arbitrary-executable")[0] == 400
    c.busy = True
    try:
        assert post(client, "save-as", sid, path="a space.py", destination=str(c.cwd.parent / "out"))[0] == 409
    finally:
        c.busy = False


def test_app_inbox_keeps_outcomes_and_usage_is_local(client):
    from test_no_project import record
    sid = create(client, True)
    c = client.hub.controller(sid)
    record(c.dir, "Failed task", 1)
    c.emit({"type": "turn_end", "status": "error"})
    client.hub.controllers.pop(sid)
    rows = get(client, "tasks")[1]["items"]
    assert rows[0]["id"] == sid and rows[0]["status"] == "error"
    assert get(client, "usage")[1]["items"][0]["id"] == sid


def test_active_terminal_keeps_its_session_and_workspace(client, tmp_path):
    sid = create(client, True)
    t = post(client, "terminal", sid, action="start")[1]["id"]
    try:
        assert client.request(f"/api/sessions/{sid}/delete", {})[0] == 409
        assert post(client, "promote", sid, destination=str(tmp_path / "move"), move=True, confirm=True)[0] == 409
        assert client.hub.idle_for() == 0
        assert client.request("/api/ping")[1]["busy"]
    finally:
        post(client, "terminal", sid, action="close", id=t)
    assert client.request(f"/api/sessions/{sid}/delete", {})[0] == 200


def test_compaction_settings_defaults_validation_and_current_session(client):
    sid = create(client)
    config = {"enabled": True, "threshold_tokens": 100000, "reserve_tokens": 16384, "keep_recent_tokens": 20000,
              "model_overrides": {"anthropic/claude-opus-5-5": {"threshold_tokens": 150000}}}
    assert not client.hub.controller(sid).agent.cfg["compaction"]["enabled"]
    assert post(client, "advanced", values={"compaction": config})[0] == 200
    assert get(client, "advanced")[1]["values"]["compaction"] == config
    assert session.new_config(client.hub.cwd, interactive=True)["compaction"] == config
    assert not client.hub.controller(sid).agent.cfg["compaction"]["enabled"]
    for value in (True, {"enabled": "true"}, {"threshold_tokens": -1}, {"model_overrides": {"x": {}}}):
        assert post(client, "advanced", values={"compaction": value})[0] == 400
        assert client.request(f"/api/sessions/{sid}/config", {"key": "compaction", "value": value})[0] == 409
    status, data = client.request(f"/api/sessions/{sid}/config", {"key": "compaction", "value": config})
    assert status == 200 and data["state"]["compaction"] == config
    controller = client.hub.controller(sid)
    assert json.loads((controller.dir / "config.json").read_text())["compaction"] == config
    controller.busy = True
    try:
        controller.configure("compaction", {"enabled": False})
        assert controller.agent.cfg["compaction"]["enabled"]
        assert controller.pending["compaction"] == {"enabled": False}
    finally:
        controller.busy = False
    assert controller.agent.meta["model_calls"] == 0


def _write_usage_meta(sid: str, **fields) -> None:
    path = session.sessions_dir() / sid / ".state" / "meta.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"turn": 1, **fields}), encoding="utf-8")


def _write_usage_journal(sid: str, usages: list[dict]) -> None:
    path = session.sessions_dir() / sid / "log" / "journal.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        for index, usage in enumerate(usages):
            stream.write(json.dumps({"ts": float(index + 1), "turn": 1, "kind": "subagent_job",
                                     "state": "terminal", "job_id": f"job_{sid[:8]}_{index}",
                                     "usage": usage}) + "\n")


def test_workbench_usage_rows_expose_team_breakdown_and_legacy_journal_rebuild(client):
    """Usage rows carry team breakdowns and rebuild legacy counts only from a complete journal."""
    current = create(client)
    _write_usage_meta(
        current, cost_usd=0.25, cost_known=True, input_tokens=100, output_tokens=50, model_calls=2,
        subagents_count=2, subagents_priced_count=1, subagents_unpriced_count=1,
        subagents_cost_usd=0.10, subagents_cost_known=False,
        subagents_tokens=170, subagents_tokens_known=True)
    legacy = create(client)
    _write_usage_meta(
        legacy, cost_usd=0.30, cost_known=True, input_tokens=100, output_tokens=50, model_calls=2,
        subagents_count=2, subagents_cost_usd=0.10, subagents_cost_known=False,
        subagents_tokens=170, subagents_tokens_known=True)
    _write_usage_journal(legacy, [
        {"input_tokens": 100, "cached_tokens": 0, "output_tokens": 20, "cost_usd": 0.10, "cost_known": True},
        {"input_tokens": 40, "cached_tokens": 0, "output_tokens": 10},
    ])
    partial = create(client)
    _write_usage_meta(
        partial, cost_usd=0.30, cost_known=True, input_tokens=100, output_tokens=50, model_calls=2,
        subagents_count=2, subagents_cost_usd=0.10, subagents_cost_known=False,
        subagents_tokens=170, subagents_tokens_known=True)
    _write_usage_journal(partial, [
        {"input_tokens": 100, "cached_tokens": 0, "output_tokens": 20, "cost_usd": 0.02, "cost_known": True},
    ])
    solo = create(client)
    _write_usage_meta(solo, cost_usd=0.25, cost_known=True, input_tokens=100, output_tokens=50, model_calls=2)

    status, data = get(client, "usage")
    assert status == 200, data
    rows = {row["id"]: row for row in data["items"]}

    row = rows[current]
    assert row["subagents_count"] == 2
    assert row["subagents_priced_count"] == 1 and row["subagents_unpriced_count"] == 1
    assert row["root_cost_text"] == "$0.25" and row["subagents_cost_text"] == "$0.1+"
    assert row["team_cost_usd"] == 0.35 and row["team_cost_text"] == "$0.35+"

    rebuilt = rows[legacy]
    assert rebuilt["subagents_priced_count"] == 1 and rebuilt["subagents_unpriced_count"] == 1
    assert rebuilt["subagents_cost_usd"] == 0.10 and rebuilt["subagents_cost_known"] is False
    assert rebuilt["subagents_tokens"] == 170 and rebuilt["subagents_tokens_known"] is True
    assert rebuilt["root_cost_text"] == "$0.3" and rebuilt["subagents_cost_text"] == "$0.1+"
    assert rebuilt["team_cost_text"] == "$0.4+"

    mismatched = rows[partial]
    assert mismatched["subagents_priced_count"] is None and mismatched["subagents_unpriced_count"] is None
    assert mismatched["subagents_cost_usd"] == 0.10 and mismatched["subagents_tokens"] == 170
    assert mismatched["subagents_cost_text"] == "$0.1+"
    assert mismatched["team_cost_text"] == "$0.4+"

    empty = rows[solo]
    assert empty["subagents_count"] == 0
    assert empty["subagents_priced_count"] == 0 and empty["subagents_unpriced_count"] == 0
    assert empty["subagents_cost_known"] is True and empty["subagents_tokens_known"] is True
    assert empty["root_cost_text"] == "$0.25" and empty["team_cost_text"] == "$0.25"


def test_save_as_and_promote_reject_relative_destinations_without_writes(client, tmp_path):
    sid = create(client, True)
    c = client.hub.controller(sid)
    cwd = Path(c.agent.cfg.get("workdir") or c.cwd).resolve()
    (cwd / "a.txt").write_bytes(b"hello workspace")
    home = Path(os.environ["HOME"])
    profile = Path(os.environ["USERPROFILE"])
    assert home.is_dir() and profile.is_dir() and cwd.is_dir()

    def snapshot(root):
        entries = {}
        for path in sorted(root.rglob("*")):
            rel = path.relative_to(root).as_posix()
            if path.is_symlink():
                entries[rel] = ("link", os.readlink(path))
            elif path.is_dir():
                entries[rel] = ("dir", None)
            elif path.is_file():
                entries[rel] = ("file", path.read_bytes())
        return entries

    roots = {cwd, home, profile}
    before = {root: snapshot(root) for root in roots}

    invalid = ["./~/copy.txt", "copy.txt", "sub/copy.txt", "", "C:relative", 123, None]
    for destination in invalid:
        status, body = post(client, "save-as", sid, path="a.txt", destination=destination)
        assert status == 400, (destination, status, body)
        assert isinstance(body.get("error"), str) and body["error"]
        status, body = post(client, "promote", sid, destination=destination)
        assert status == 400, (destination, status, body)
        assert isinstance(body.get("error"), str) and body["error"]

    for route, extra in (("save-as", {"path": "a.txt"}), ("promote", {})):
        status, body = post(client, route, sid, destination="~", **extra)
        assert status == 409, (route, status, body)
        assert isinstance(body.get("error"), str) and body["error"]

    after = {root: snapshot(root) for root in roots}
    assert after == before
    assert (cwd / "a.txt").read_bytes() == b"hello workspace"

    # * Positive controls prove native absolute and ~/ destinations still succeed.
    save_target = tmp_path / "valid-save-copy.txt"
    status, body = post(client, "save-as", sid, path="a.txt", destination=str(save_target))
    assert status == 200, (status, body)
    assert save_target.read_bytes() == b"hello workspace"
    assert Path(body["path"]).resolve() == save_target.resolve()

    home_save = home / "expanded-save-copy.txt"
    status, body = post(client, "save-as", sid, path="a.txt", destination="~/expanded-save-copy.txt")
    assert status == 200, (status, body)
    assert home_save.read_bytes() == b"hello workspace"

    promote_target = tmp_path / "valid-promote"
    status, body = post(client, "promote", sid, destination=str(promote_target))
    assert status == 200, (status, body)
    assert (promote_target / "a.txt").read_bytes() == b"hello workspace"
    assert (cwd / "a.txt").read_bytes() == b"hello workspace"


def _history_ts(year, month, day, hour=12, minute=0):
    from datetime import datetime
    return datetime(year, month, day, hour, minute).timestamp()


def _model_call(ts, cost, inp=10, out=1, model="alpha-model", auth_kind="api_key", **extra):
    return {
        "ts": ts, "turn": 1, "kind": "model_call", "request_model": model, "model": model,
        "auth_kind": auth_kind, "input_tokens": inp, "output_tokens": out, "cost_usd": cost, **extra,
    }


def _put_usage_files(sid, *, events=None, raw=None, meta=None, mtime=None, continued_from=None, append=False):
    directory = session.sessions_dir() / sid
    log = directory / "log" / "journal.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    if raw is not None:
        text = raw
    else:
        text = "".join(json.dumps(event) + "\n" for event in events or [])
    if append:
        with log.open("a", encoding="utf-8") as stream:
            stream.write(text)
    else:
        log.write_text(text, encoding="utf-8")
    meta_path = directory / ".state" / "meta.json"
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    current = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    current.update({"turn": 1, "cost_usd": 0.0, "cost_known": True, "model_calls": 0,
                    "input_tokens": 0, "output_tokens": 0})
    current.update(meta or {})
    meta_path.write_text(json.dumps(current), encoding="utf-8")
    if mtime is not None:
        os.utime(meta_path, (mtime, mtime))
    if continued_from is not None:
        header_path = directory / "session.json"
        header = json.loads(header_path.read_text(encoding="utf-8"))
        header["continued_from"] = continued_from
        header_path.write_text(json.dumps(header), encoding="utf-8")
    return directory


def _usage_row_for(client, sid):
    status, data = get(client, "usage")
    assert status == 200, data
    return next(row for row in data["items"] if row["id"] == sid)


def test_usage_history_keeps_call_dates_when_session_continues(client):
    sid = create(client)
    t1 = _history_ts(2026, 12, 23, 10)
    t2 = _history_ts(2026, 12, 23, 14)
    t3 = _history_ts(2026, 12, 28, 12)
    old_mtime = _history_ts(2026, 12, 23, 15)
    new_mtime = _history_ts(2026, 12, 28, 14)
    _put_usage_files(
        sid, events=[_model_call(t1, 0.40, 30, 3), _model_call(t2, 0.25, 20, 2)],
        meta={"cost_usd": 0.65, "model_calls": 2, "input_tokens": 50, "output_tokens": 5}, mtime=old_mtime)
    first = _usage_row_for(client, sid)
    assert first["updated"] == pytest.approx(old_mtime)
    assert [call["ts"] for call in first["history"]["calls"]] == [t1, t2]
    assert first["history"]["undated"] is None and first["history"]["incomplete"] is False
    # * Only Usage reads call history; other workbench listings keep their shape and read cost.
    tasks_status, tasks_data = get(client, "tasks")
    assert tasks_status == 200
    assert all("history" not in row for row in tasks_data["items"])

    # * Continue the same chat on a later day and move meta mtime, as runtime does on the new turn.
    _put_usage_files(
        sid, events=[_model_call(t3, 0.30, 50, 5)], append=True,
        meta={"cost_usd": 0.95, "model_calls": 3, "input_tokens": 100, "output_tokens": 10}, mtime=new_mtime)
    second = _usage_row_for(client, sid)
    assert second["updated"] > first["updated"]
    assert second["cost"] == pytest.approx(0.95)
    calls = second["history"]["calls"]
    assert [call["ts"] for call in calls] == [t1, t2, t3]
    assert [call["cost_micros"] for call in calls] == [400000, 250000, 300000]
    assert second["history"]["undated"] is None and second["history"]["incomplete"] is False
    # * Re-reading unchanged state must neither duplicate nor drop indexed calls.
    again = _usage_row_for(client, sid)["history"]
    assert again == second["history"]


def test_usage_history_unpriced_rounding_and_missing_price_field(client):
    sid = create(client)
    agent = client.hub.controller(sid).agent
    agent.cfg["model"] = "offline-model-x"
    agent.meta["auth"] = "api_key"
    agent.meta["turn"] = 1
    for usage in (
        {"input_tokens": 1000, "output_tokens": 100, "cost_usd": 0.015625},
        {"input_tokens": 2000, "output_tokens": 200, "cost_usd": 0.0078125},
        {"input_tokens": 400, "output_tokens": 40},
    ):
        agent.account({"model": "offline-model-x", "usage": usage})
    agent.save_meta()

    journal = session.sessions_dir() / sid / "log" / "journal.jsonl"
    saved = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines() if '"model_call"' in line]
    # * runtime.account rounds saved journal costs to 6 decimals while meta sums then rounds to 0.023438.
    assert [row["cost_usd"] for row in saved] == [0.015625, 0.007812, None]
    meta = json.loads((session.sessions_dir() / sid / ".state" / "meta.json").read_text(encoding="utf-8"))
    assert meta["cost_usd"] == 0.023438 and meta["cost_known"] is False and meta["model_calls"] == 3

    history = _usage_row_for(client, sid)["history"]
    assert [call["cost_micros"] for call in history["calls"]] == [15625, 7812, None]
    assert [call["input"] for call in history["calls"]] == [1000, 2000, 400]
    assert [call["output"] for call in history["calls"]] == [100, 200, 40]
    assert all(call["auth_kind"] == "api_key" and call["model"] == "offline-model-x" for call in history["calls"])
    # * Known saved micros sum to 23437; the 1-micro rounding gap is not undated usage or damage.
    assert sum(call["cost_micros"] for call in history["calls"] if call["cost_micros"] is not None) == 23437
    assert history["undated"] is None and history["incomplete"] is False

    ts1, ts2 = _history_ts(2026, 12, 26, 10), _history_ts(2026, 12, 26, 11)
    for corruption in ("missing", "string", "bool"):
        damaged_sid = create(client)
        first_call = _model_call(ts1, 0.01, 100, 10)
        second_call = _model_call(ts2, 0.02, 200, 20)
        if corruption == "missing":
            del second_call["cost_usd"]
        elif corruption == "string":
            second_call["cost_usd"] = "not-a-price"
        else:
            second_call["cost_usd"] = True
        _put_usage_files(
            damaged_sid, events=[first_call, second_call],
            meta={"cost_usd": 0.025, "cost_known": True, "model_calls": 2, "input_tokens": 300, "output_tokens": 30})
        broken = _usage_row_for(client, damaged_sid)["history"]
        assert [call["cost_micros"] for call in broken["calls"]] == [10000, None]
        assert broken["undated"] is not None
        assert broken["undated"]["cost_micros"] == 15000
        assert 10000 + broken["undated"]["cost_micros"] == 25000
        assert broken["incomplete"] is True


def test_usage_history_branch_counts_after_fork_not_inherited_or_rewound(client):
    sid = create(client)
    p1, p2 = _history_ts(2026, 12, 20, 10), _history_ts(2026, 12, 21, 10)
    b1, b2 = _history_ts(2026, 12, 24, 10), _history_ts(2026, 12, 25, 10)
    events = [
        _model_call(p1, 1.0, 100, 10, model="parent-model"),
        _model_call(p2, 2.0, 100, 10, model="parent-model"),
        {"ts": p2 + 60, "kind": "rewind", "users": 1},
        {"kind": "fork"},
        _model_call(b1, 0.50, 30, 3, model="branch-model"),
        _model_call(b2, 0.25, 50, 5, model="branch-model", purpose="compaction"),
        {"ts": b2 + 60, "kind": "rewind", "users": 1},
    ]
    # * A real branch inherits the parent's lifetime counters in meta.json and the journal before the fork marker.
    _put_usage_files(
        sid, events=events,
        meta={"cost_usd": 3.75, "model_calls": 4, "input_tokens": 280, "output_tokens": 28, "cost_known": True})
    row = _usage_row_for(client, sid)
    assert row["cost"] == pytest.approx(3.75)
    history = row["history"]
    assert [call["ts"] for call in history["calls"]] == [b1, b2]
    assert sum(call["cost_micros"] for call in history["calls"]) == 750000
    assert sum(call["input"] for call in history["calls"]) == 80
    assert history["undated"] is None and history["incomplete"] is False


def test_usage_history_continued_session_lost_call_residual_is_undated(client):
    parent = create(client)
    sid = create(client)
    old_ts = _history_ts(2026, 12, 19, 9)
    own_ts = _history_ts(2026, 12, 24, 11)
    events = [
        _model_call(old_ts, 5.0, 500, 50, model="legacy-model"),
        {"kind": "fork"},
        _model_call(own_ts, 0.01, 100, 10, model="new-model"),
    ]
    _put_usage_files(
        sid, events=events, continued_from=parent,
        meta={"cost_usd": 0.03, "cost_known": True, "model_calls": 2, "input_tokens": 250, "output_tokens": 25})
    history = _usage_row_for(client, sid)["history"]
    assert len(history["calls"]) == 1
    assert history["calls"][0]["ts"] == own_ts and history["calls"][0]["cost_micros"] == 10000
    assert history["incomplete"] is True
    undated = history["undated"]
    assert undated is not None
    assert undated["cost_micros"] == 20000 and undated["input"] == 150 and undated["output"] == 15


def test_usage_history_incremental_reads_handle_partial_tail_replace_and_truncate(client):
    sid = create(client)
    t1, t2, t3 = _history_ts(2026, 12, 24, 9), _history_ts(2026, 12, 25, 9), _history_ts(2026, 12, 26, 9)
    first_line = json.dumps(_model_call(t1, 0.01, 10, 1)) + "\n"
    second_full = json.dumps(_model_call(t2, 0.01, 10, 1))
    cut = len(second_full) - 20
    partial_tail = second_full[:cut]
    rest_of_tail = second_full[cut:] + "\n"
    _put_usage_files(
        sid, raw=first_line + partial_tail,
        meta={"cost_usd": 0.02, "model_calls": 2, "input_tokens": 20, "output_tokens": 2})

    initial = _usage_row_for(client, sid)["history"]
    assert [call["ts"] for call in initial["calls"]] == [t1] and initial["incomplete"] is True

    # * Finishing the interrupted last line appends bytes without rewriting the indexed prefix.
    _put_usage_files(
        sid, raw=rest_of_tail, append=True,
        meta={"cost_usd": 0.02, "model_calls": 2, "input_tokens": 20, "output_tokens": 2})
    completed = _usage_row_for(client, sid)["history"]
    assert [call["ts"] for call in completed["calls"]] == [t1, t2]
    assert [call["cost_micros"] for call in completed["calls"]] == [10000, 10000]
    assert completed["incomplete"] is False and completed["undated"] is None

    # * Truncating the journal drops removed calls instead of serving them from the index.
    _put_usage_files(
        sid, raw=first_line,
        meta={"cost_usd": 0.01, "model_calls": 1, "input_tokens": 10, "output_tokens": 1})
    truncated = _usage_row_for(client, sid)["history"]
    assert [call["ts"] for call in truncated["calls"]] == [t1]

    # * In-place replacement serves only the replacement's calls, once per line on repeated reads.
    replacement = [
        _model_call(t2, 0.03, 30, 3, model="new-model"),
        _model_call(t3, 0.04, 40, 4, model="new-model"),
        _model_call(t3 + 60, 0.05, 50, 5, model="new-model"),
    ]
    _put_usage_files(
        sid, events=replacement,
        meta={"cost_usd": 0.12, "model_calls": 3, "input_tokens": 120, "output_tokens": 12})
    replaced = _usage_row_for(client, sid)["history"]
    assert [call["ts"] for call in replaced["calls"]] == [t2, t3, t3 + 60]
    assert [call["cost_micros"] for call in replaced["calls"]] == [30000, 40000, 50000]
    assert replaced["incomplete"] is False and replaced["undated"] is None
    assert _usage_row_for(client, sid)["history"] == replaced
