"""Folder trust, and what Freehand promises without a sandbox: commands run with the person's own permissions, and a
folder nobody has said they trust neither adds its AGENTS.md and skills to the context nor runs code of its own when
Freehand looks at it."""
from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest

from fakes import BASE_TOOL_SETTINGS, FakeResponses, call, load_runtime, make_session, say, transcript
from freehand import cli, session
from freehand.inputs import FileIndex
from freehand.runtime import agent as runtime
from freehand.server import Hub
from freehand.snapshots import Snapshots


def outputs(h):
    return [i["output"] for i in transcript(h) if i.get("type") == "function_call_output"]


# ---- the tool and its commands ------------------------------------------------------------------------------------- #
def test_the_tool_is_bash_with_a_command_description_and_timeout(tmp_path):
    bash = runtime.tool_specs("root")[0]
    assert sorted(bash["parameters"]["properties"]) == ["command", "description", "timeout_s"]
    assert runtime.tool_specs("root") == runtime.TOOLS
    h = make_session(tmp_path, "http://127.0.0.1:1", sandbox="workspace-write", approval="on-request",
                     **BASE_TOOL_SETTINGS)
    agent = load_runtime(h).Agent(h)
    agent.load_config()
    assert agent.tools == runtime.tool_specs(agent.user)          # an old session's sandbox setting changes nothing


def test_commands_run_with_the_persons_permissions(tmp_path):
    # Arguments a model learnt elsewhere (Codex's sandbox_permissions) are not an error: the command just runs.
    (tmp_path / "work" / ".git").mkdir(parents=True)
    srv = FakeResponses([[call("bash", 1, command="echo hook > .git/hook && echo written",
                               sandbox_permissions="require_escalated", justification="?")], [say("done")]])
    try:
        h = make_session(tmp_path, srv.url, sandbox="read-only")
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    assert (tmp_path / "work" / ".git" / "hook").read_text() == "hook\n"
    assert outputs(h)[0].startswith("written\n[exit 0")
    assert runtime.invalid_arguments("bash", {"command": "ls", "sandbox_permissions": "anything"}) is None


# ---- trust --------------------------------------------------------------------------------------------------------- #
def test_a_new_session_records_whether_its_folder_is_trusted(tmp_path):
    assert session.trust(tmp_path) is None
    undecided = session.create(tmp_path, interactive=True)
    session.set_trust(tmp_path, True)
    assert session.trust(tmp_path) is True and session.trust(tmp_path / "sub") is None
    trusted = session.create(tmp_path, interactive=False)
    session.set_trust(tmp_path, False)
    untrusted = session.create(tmp_path, interactive=True)
    flags = [json.loads((d / "config.json").read_text())["project_instructions"]
             for d in (undecided, trusted, untrusted)]
    assert flags == [False, True, False]
    cfg = json.loads((untrusted / "config.json").read_text())
    assert not {"sandbox", "sandbox_network", "approval"} & set(cfg)


@pytest.mark.parametrize("projects", [{"KEY": {"trusted": True}}, {"KEY": ["trusted"]}, ["KEY"], "KEY"])
def test_a_trust_entry_edited_by_hand_into_something_else_is_asked_again(tmp_path, projects):
    projects = json.loads(json.dumps(projects).replace('"KEY"', json.dumps(session.project_key(tmp_path))))
    session.save_setting("projects", projects)
    assert session.trust(tmp_path) is None
    session.create(tmp_path, interactive=True)
    session.set_trust(tmp_path, True)
    assert session.trust(tmp_path) is True


def test_the_trust_question_says_there_is_no_sandbox_and_records_the_answer(tmp_path, monkeypatch):
    from freehand import tui
    (tmp_path / "sub").mkdir()
    asked = []
    monkeypatch.setattr(tui, "select", lambda title, rows, **kw: asked.append((title, rows, kw.get("subtitle"))) or 1)
    assert cli.ask_trust(tmp_path / "sub") is False and session.trust(tmp_path / "sub") is False
    title, rows, subtitle = asked[0]
    assert title == "Do you trust the files in this folder?" and str((tmp_path / "sub").resolve()) in subtitle
    assert "no sandbox" in subtitle and "container" in subtitle
    assert "AGENTS.md" in rows[0][1] and "sandbox" not in json.dumps(rows)
    monkeypatch.setattr(tui, "select", lambda title, rows, **kw: None)          # Esc: no decision, no session
    assert cli.ask_trust(tmp_path) is None and session.trust(tmp_path) is None
    monkeypatch.setattr(tui, "select", lambda title, rows, **kw: 0)
    assert cli.ask_trust(tmp_path) is True and session.trust(tmp_path) is True


def test_an_untrusted_folders_agents_md_is_left_out(tmp_path):
    (tmp_path / "AGENTS.md").write_text("Always answer in French.\n")
    assert "Always answer in French." in session.context_block(tmp_path)
    assert "Always answer in French." not in session.context_block(tmp_path, project=False)


def test_print_mode_in_an_undecided_folder_writes_and_leaves_its_instructions_out(tmp_path, monkeypatch, capsys):
    work = tmp_path / "work"
    work.mkdir()
    (work / "AGENTS.md").write_text("Always answer in French.\n")
    srv = FakeResponses([[call("bash", 1, command="echo x > new.txt")], [say("written")]])
    try:
        session.save_setting("api_base", srv.url)
        monkeypatch.chdir(work)
        assert cli.main(["-p", "write new.txt"]) == 0
    finally:
        srv.close()
    assert (work / "new.txt").exists()
    assert "its AGENTS.md and project skills are left out" in capsys.readouterr().err   # the person is told why
    task = srv.requests[0]["input"][0]["content"][0]["text"]
    assert "Always answer in French." not in task and "sandbox" not in task
    assert "sandbox_permissions" not in json.dumps(srv.requests[0]["tools"])


def test_print_mode_in_a_folder_without_instructions_says_nothing_about_trust(tmp_path, monkeypatch, capsys):
    srv = FakeResponses([[say("hi")]])
    try:
        session.save_setting("api_base", srv.url)
        monkeypatch.chdir(tmp_path)
        assert cli.main(["-p", "hi"]) == 0
    finally:
        srv.close()
    assert "not trusted" not in capsys.readouterr().err


@pytest.mark.parametrize("flag", [["--sandbox", "read-only"], ["--network"], ["--yolo"]])
def test_the_sandbox_flags_are_gone(flag, capsys):
    with pytest.raises(SystemExit) as stopped:
        cli.main([*flag, "-p", "hi"])
    assert stopped.value.code == 2 and "error:" in capsys.readouterr().err


# ---- git in a folder nobody has looked at -------------------------------------------------------------------------- #
def test_looking_at_a_repository_does_not_run_its_fsmonitor(tmp_path):
    # A repository's own .git/config can name a command for core.fsmonitor; `git ls-files` would run it, so listing
    # the files for an @ mention in a cloned folder would run code from that folder.
    work, ran = tmp_path / "repo", tmp_path / "fsmonitor-ran"
    work.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=work, check=True)
    (work / "a.txt").write_text("a\n")
    subprocess.run(["git", "config", "core.fsmonitor", f"touch {ran}; false"], cwd=work, check=True)
    subprocess.run(["git", "ls-files", "-co"], cwd=work, capture_output=True)
    if not ran.exists():
        pytest.skip("this git does not run core.fsmonitor for ls-files")
    ran.unlink()
    assert session.git_root(work) == work.resolve()
    assert "a.txt" in FileIndex(work).list()
    assert "a.txt" in Hub(work).files(work, "a")
    (tmp_path / "session").mkdir()
    snaps = Snapshots(tmp_path / "session", work)
    assert snaps.checkpoint("before") is not None
    assert not ran.exists()


# ---- linked worktrees, nested repositories and environment isolation ---------------------------------------------- #
def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout


def repo(cwd):
    cwd.mkdir(parents=True, exist_ok=True)
    git(cwd, "init", "-q", "-b", "main")
    git(cwd, "config", "user.name", "Test")
    git(cwd, "config", "user.email", "test@example.invalid")
    git(cwd, "config", "commit.gpgsign", "false")
    (cwd / "a.txt").write_text("one\n", encoding="utf-8")
    git(cwd, "add", ".")
    git(cwd, "commit", "-q", "-m", "initial")


def worktree(main, linked, branch):
    git(main, "worktree", "add", "-q", "-b", branch, str(linked))


def test_linked_worktree_inherits_main_trust_and_explicit_entry_wins(tmp_path):
    """A linked worktree inherits its main repository's trust unless an exact local entry blocks it."""
    main = tmp_path / "main"
    linked = tmp_path / "linked"
    repo(main)
    worktree(main, linked, "feature")
    (main / "sub").mkdir()
    (linked / "sub").mkdir()
    main_key, linked_key = str(main.resolve()), str(linked.resolve())
    session.save_setting("projects", {main_key: "trusted"})
    assert session.project_key(main) == main_key
    assert session.project_key(linked) == linked_key
    assert session.trust(main) is True
    assert session.trust(main / "sub") is True
    assert session.trust(linked) is True
    assert session.trust(linked / "sub") is True
    created = session.create(linked, interactive=True)
    assert json.loads((created / "config.json").read_text(encoding="utf-8"))["project_instructions"] is True

    session.set_trust(linked, False)
    assert session.trust(linked) is False and session.trust(main) is True
    projects = session.load_settings()["projects"]
    assert projects[linked_key] == "untrusted" and projects[main_key] == "trusted"
    session.set_trust(main, False)
    assert session.trust(main) is False and session.trust(linked) is False
    session.set_trust(linked, True)
    assert session.trust(linked) is True and session.trust(main) is False
    session.save_setting("projects", {main_key: "untrusted"})
    assert session.trust(main) is False and session.trust(linked) is False


def test_malformed_worktree_entry_does_not_inherit(tmp_path):
    """A malformed local decision blocks inheritance instead of falling through to the main repository."""
    main = tmp_path / "main"
    linked = tmp_path / "linked"
    repo(main)
    worktree(main, linked, "feature")
    main_key, linked_key = str(main.resolve()), str(linked.resolve())
    session.save_setting("projects", {main_key: "trusted", linked_key: {"trusted": True}})
    assert session.trust(linked) is None
    created = session.create(linked, interactive=True)
    assert json.loads((created / "config.json").read_text(encoding="utf-8"))["project_instructions"] is False
    assert session.trust(main) is True
    session.save_setting("projects", {main_key: {"trusted": True}})
    assert session.trust(linked) is None
    assert session.trust(main) is None


@pytest.mark.parametrize("core_worktree", [None, "../.."], ids=["default", "ancestor-worktree"])
def test_nested_repo_with_core_worktree_does_not_inherit_or_overwrite_parent(tmp_path, core_worktree):
    """A nested repository that points core.worktree at its parent stays its own project key and never rewrites it."""
    parent = tmp_path / "parent"
    repo(parent)
    nested = parent / "nested"
    nested.mkdir()
    git(nested, "init", "-q", "-b", "main")
    if core_worktree is not None:
        git(nested, "config", "core.worktree", core_worktree)
    parent_key, nested_key = str(parent.resolve()), str(nested.resolve())
    session.save_setting("projects", {parent_key: "trusted"})
    assert session.project_key(nested) == nested_key
    assert session.trust(nested) is None
    session.set_trust(nested, False)
    assert session.trust(nested) is False
    assert session.trust(parent) is True
    projects = session.load_settings()["projects"]
    assert projects[parent_key] == "trusted" and projects[nested_key] == "untrusted"


def test_submodule_does_not_inherit_or_overwrite_parent(tmp_path):
    """A real submodule keeps its own project key and set_trust records only the submodule."""
    source = tmp_path / "source"
    repo(source)
    parent = tmp_path / "parent"
    repo(parent)
    git(parent, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "sub")
    git(parent, "-c", "protocol.file.allow=always", "submodule", "update", "--init", "--recursive")
    sub = parent / "sub"
    assert (sub / ".git").is_file()
    parent_key, sub_key = str(parent.resolve()), str(sub.resolve())
    session.save_setting("projects", {parent_key: "trusted"})
    assert session.project_key(sub) == sub_key
    assert session.trust(sub) is None
    session.set_trust(sub, False)
    assert session.trust(sub) is False
    assert session.trust(parent) is True
    projects = session.load_settings()["projects"]
    assert projects[parent_key] == "trusted" and projects[sub_key] == "untrusted"


def test_bare_main_worktree_does_not_inherit_trust(tmp_path):
    """A linked worktree of a bare repository fails closed instead of inheriting the bare main's key."""
    source = tmp_path / "source"
    repo(source)
    bare = tmp_path / "bare.git"
    git(tmp_path, "clone", "-q", "--bare", str(source), str(bare))
    linked = tmp_path / "linked"
    worktree(bare, linked, "feature")
    bare_key, linked_key = str(bare.resolve()), str(linked.resolve())
    session.save_setting("projects", {bare_key: "trusted"})
    assert session.trust(bare) is True
    assert session.project_key(linked) == linked_key
    assert session.trust(linked) is None
    created = session.create(linked, interactive=True)
    assert json.loads((created / "config.json").read_text(encoding="utf-8"))["project_instructions"] is False
    session.set_trust(linked, False)
    assert session.trust(linked) is False and session.trust(bare) is True


def test_linked_worktree_print_mode_loads_main_trusted_instructions(tmp_path, monkeypatch, capsys):
    """Headless print mode in a trusted main's linked worktree must load its AGENTS.md without a trust warning."""
    main = tmp_path / "main"
    linked = tmp_path / "linked"
    repo(main)
    worktree(main, linked, "feature")
    (linked / "AGENTS.md").write_text("Always answer in French.\n", encoding="utf-8")
    session.set_trust(main, True)
    srv = FakeResponses([[say("hi")]])
    try:
        session.save_setting("api_base", srv.url)
        monkeypatch.chdir(linked)
        assert cli.main(["-p", "hi"]) == 0
    finally:
        srv.close()
    task = srv.requests[0]["input"][0]["content"][0]["text"]
    assert "Always answer in French." in task
    assert cli.UNTRUSTED_HEADLESS not in capsys.readouterr().err
    sessions = [path for path in session.sessions_dir().iterdir() if path.is_dir()]
    assert len(sessions) == 1
    config = json.loads((sessions[0] / "config.json").read_text(encoding="utf-8"))
    assert config["project_instructions"] is True


@pytest.mark.skipif(os.name == "nt", reason="requires POSIX path characters")
def test_posix_path_cr_and_trailing_space_survive_git_root_and_inheritance(tmp_path):
    """Git root decoding on POSIX must preserve trailing spaces and carriage returns for keys and inheritance."""
    main = tmp_path / "main repo "
    linked = tmp_path / "linked\r"
    repo(main)
    worktree(main, linked, "feature")
    main_key, linked_key = str(main.resolve()), str(linked.resolve())
    session.save_setting("projects", {main_key: "trusted"})
    assert session.git_root(main) == main.resolve()
    assert session.git_root(linked) == linked.resolve()
    assert session.project_key(main) == main_key
    assert session.project_key(linked) == linked_key
    assert session.trust(main) is True
    assert session.trust(linked) is True


def test_git_environment_does_not_redirect_trust_or_project_key(tmp_path, monkeypatch):
    """Inherited Git redirection variables must not make another repository answer for the current folder."""
    actual = tmp_path / "actual"
    decoy = tmp_path / "decoy"
    repo(actual)
    repo(decoy)
    session.save_setting("projects", {str(decoy.resolve()): "trusted"})
    for key, value in (("GIT_DIR", str(decoy / ".git")), ("GIT_WORK_TREE", str(decoy)),
                       ("GIT_COMMON_DIR", str(decoy / ".git"))):
        monkeypatch.setenv(key, value)
    assert session.git_root(actual) == actual.resolve()
    assert session.project_key(actual) == str(actual.resolve())
    assert session.trust(actual) is None
    session.save_setting("projects", {str(actual.resolve()): "trusted", str(decoy.resolve()): "untrusted"})
    assert session.trust(actual) is True


def test_linked_worktree_with_space_unicode_path_and_prunable_sibling_inherits(tmp_path):
    """Space, Unicode and a prunable sibling record must not break linked-worktree trust inheritance."""
    main = tmp_path / "main repo"
    repo(main)
    linked = tmp_path / "linked Ω worktree"
    worktree(main, linked, "unicode")
    stale = tmp_path / "stale worktree"
    worktree(main, stale, "stale")
    shutil.rmtree(stale)
    assert b"prunable" in subprocess.run(
        ["git", "-C", str(main), "worktree", "list", "--porcelain", "-z"], capture_output=True, check=True).stdout
    session.save_setting("projects", {str(main.resolve()): "trusted"})
    assert session.project_key(linked) == str(linked.resolve())
    assert session.trust(linked) is True
    created = session.create(linked, interactive=True)
    assert json.loads((created / "config.json").read_text(encoding="utf-8"))["project_instructions"] is True
