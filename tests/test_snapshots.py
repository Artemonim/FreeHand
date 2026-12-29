"""Per-turn snapshots and /undo."""
from __future__ import annotations


import json
import subprocess
import time
from contextlib import closing
from pathlib import Path

import pytest
from fakes import FakeResponses, call, developer_texts, say
from waiting import wait_until
from freehand import control, session
from freehand.snapshots import SnapshotConflict, SnapshotError, Snapshots, ignores_case


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


def test_ignores_case_matches_the_file_system(tmp_path):
    (tmp_path / "Foo.txt").write_text("x")
    assert ignores_case(tmp_path) == (tmp_path / "fOO.TXT").exists()
    (tmp_path / "Foo.txt").unlink()
    assert ignores_case(tmp_path) == (tmp_path.parent / tmp_path.name.swapcase()).exists()
    assert not ignores_case(tmp_path / "missing")


def test_undo_keeps_a_file_renamed_only_in_case_where_the_work_tree_ignores_case(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "Foo.txt").write_text("keep me")
    if not ignores_case(work):
        pytest.skip("needs a work tree that ignores case (a Windows drive in WSL, macOS)")
    (tmp_path / "session").mkdir()
    snaps = Snapshots(tmp_path / "session", work)
    assert snaps.checkpoint("rename")
    # The repository as it is under a case-sensitive FREEHAND_HOME (the WSL case); macOS's git init would say true.
    git(work, f"--git-dir={snaps.git_dir}", "config", "core.ignorecase", "false")
    (work / "Foo.txt").rename(work / "tmp.txt")
    (work / "tmp.txt").rename(work / "foo.txt")
    snaps.undo()
    assert [p.read_text() for p in work.iterdir()] == ["keep me"]


def test_undo_restores_modified_deleted_and_removes_added_files(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("a1")
    (work / "b.txt").write_text("b1")
    snaps = Snapshots(tmp_path / "session", work)
    (tmp_path / "session").mkdir()
    assert snaps.checkpoint("edit things")
    (work / "a.txt").write_text("a2")
    (work / "b.txt").unlink()
    (work / "new" / "deep").mkdir(parents=True)
    (work / "new" / "deep" / "c.txt").write_text("c")
    assert sorted(snaps.changes_since(snaps.entries()[-1]["commit"])) == [
        ("A", "new/deep/c.txt"), ("D", "b.txt"), ("M", "a.txt")]
    last, done = snaps.undo()
    assert last["label"] == "edit things" and len(done) == 3
    assert (work / "a.txt").read_text() == "a1" and (work / "b.txt").read_text() == "b1"
    assert not (work / "new").exists() and snaps.entries() == []


def test_a_diff_names_a_file_with_chinese_in_its_name_as_it_is(tmp_path):
    work = tmp_path / "work"
    (work / "docs").mkdir(parents=True)
    (tmp_path / "session").mkdir()
    snaps = Snapshots(tmp_path / "session", work)
    assert snaps.checkpoint("write docs")
    (work / "docs" / "说明.md").write_text("这个文件\n")
    d = snaps.diff(snaps.entries()[-1]["commit"])
    assert [f["path"] for f in d["files"]] == ["docs/说明.md"]
    assert "b/docs/说明.md" in d["patch"] and "\\350" not in d["patch"]      # git quotes it as "\350\257…" else


def test_git_restore_plans_treat_bracketed_paths_literally(tmp_path):
    """Restoring [ab].txt must not mistake the bracket glob for a.txt and overwrite the person's file."""
    work = tmp_path / "work"
    work.mkdir()
    (work / "[ab].txt").write_text("bracket0\n")
    (work / "a.txt").write_text("manual0\n")
    snaps = Snapshots(tmp_path / "session", work)
    commit = snaps.checkpoint("edit bracket")
    (work / "[ab].txt").write_text("bracket1\n")
    snaps.finish(commit, snaps.diff(commit, max_chars=0)["to"])
    (work / "a.txt").write_text("manual1\n")

    assert [row["path"] for row in snaps.preview_restore_to(commit)] == ["[ab].txt"]
    narrowed = snaps.diff(commit, path="[ab].txt")
    assert [row["path"] for row in narrowed["files"]] == ["[ab].txt"]
    assert "a.txt" not in narrowed["patch"] and "manual1" not in narrowed["patch"]
    restored = snaps.restore_to(commit, require_end=True)
    assert restored == [("M", "[ab].txt")]
    assert (work / "[ab].txt").read_text() == "bracket0\n"
    assert (work / "a.txt").read_text() == "manual1\n"


def test_snapshots_never_touch_the_projects_own_repository(tmp_path):
    work = tmp_path / "repo"
    work.mkdir()
    git(work, "init", "-q")
    (work / ".gitignore").write_text("build/\n")
    (work / "a.txt").write_text("a1")
    git(work, "add", "-A")
    git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    (work / "staged.txt").write_text("s")
    git(work, "add", "staged.txt")
    head, status = git(work, "rev-parse", "HEAD"), git(work, "status", "--porcelain")
    (tmp_path / "session").mkdir()
    snaps = Snapshots(tmp_path / "session", work)
    snaps.checkpoint("turn 1")
    (work / "build").mkdir()
    (work / "build" / "out.bin").write_text("ignored output")
    (work / "a.txt").write_text("a2")
    snaps.undo()
    assert (work / "a.txt").read_text() == "a1"
    assert (work / "build" / "out.bin").read_text() == "ignored output"        # ignored: not snapshotted, not undone
    assert git(work, "rev-parse", "HEAD") == head and git(work, "status", "--porcelain") == status


def test_two_undos_go_back_two_turns(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (tmp_path / "session").mkdir()
    snaps = Snapshots(tmp_path / "session", work)
    (work / "f.txt").write_text("v1")
    snaps.checkpoint("one")
    (work / "f.txt").write_text("v2")
    snaps.checkpoint("two")
    (work / "f.txt").write_text("v3")
    snaps.undo()
    assert (work / "f.txt").read_text() == "v2"
    snaps.undo()
    assert (work / "f.txt").read_text() == "v1"
    assert snaps.undo() is None


def test_undo_is_off_in_the_home_directory(tmp_path):
    snaps = Snapshots(tmp_path, Path.home())
    assert snaps.disabled and snaps.checkpoint("x") is None


def test_diff_shows_file_changes_since_the_last_message(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "main.py").write_text("print('hi')\nprint('bye')\n")
    (work / "old.txt").write_text("old\n")
    script = [[call("bash", 1, command="printf \"print('hello')\\nprint('bye')\\n\" > main.py; "
                                       "echo notes > notes.md; rm old.txt")], [say("Changed.")]]
    with closing(FakeResponses(script)) as srv:
        session.save_setting("api_base", srv.url)
        with closing(control.Controller(session.create(work, interactive=True), work)) as c:
            assert not c.changes()["files"]
            c.send("change the greeting")
            wait_until(lambda: not c.busy, what="the greeting edit")
            changes = c.changes()
    assert changes["label"] == "change the greeting"
    assert [(f["status"], f["path"], f["added"], f["deleted"]) for f in changes["files"]] == [
        ("M", "main.py", 1, 1), ("A", "notes.md", 1, 0), ("D", "old.txt", 0, 1)]
    assert "@@ -1,2 +1,2 @@\n-print('hi')\n+print('hello')\n print('bye')" in changes["patch"]
    assert "+notes" in changes["patch"] and "-old" in changes["patch"]
    assert (work / "main.py").read_text() == "print('hello')\nprint('bye')\n"


def test_undo_restores_files_and_tells_the_model(tmp_path):
    work = tmp_path / "project"
    work.mkdir()
    (work / "keep.txt").write_text("original")
    srv = FakeResponses([[call("bash", 1, command="echo changed > keep.txt && echo new > added.txt")], [say("Done.")],
                         [say("Understood.")]])
    try:
        session.save_setting("api_base", srv.url)
        d = session.create(work, interactive=True)
        with closing(control.Controller(d, work)) as controller:
            controller.send("change the files")
            wait_until(lambda: not controller.busy, what="the file changes")
            assert (work / "keep.txt").read_text() == "changed\n"
            restored = controller.undo()
            controller.send("what now?")
            wait_until(lambda: not controller.busy, what="the reply after undo")
    finally:
        srv.close()
    assert (work / "keep.txt").read_text() == "original" and not (work / "added.txt").exists()
    assert {(f["status"], f["path"]) for f in restored["files"]} == {("A", "added.txt"), ("M", "keep.txt")}
    notes = developer_texts(srv.requests[2]["input"])
    assert any("the user undid the file changes" in t and "keep.txt" in t for t in notes)


def test_conflicting_edit_requires_forced_restore_and_can_be_put_back(tmp_path):
    work = tmp_path / "project"
    work.mkdir()
    (work / "keep.txt").write_text("original\n")
    srv = FakeResponses([[call("bash", 1, command="echo changed > keep.txt")], [say("Done.")], [say("Understood.")]])
    try:
        session.save_setting("api_base", srv.url)
        d = session.create(work, interactive=True)
        with closing(control.Controller(d, work)) as controller:
            controller.send("change the file")
            wait_until(lambda: not controller.busy, what="the file change")
            (work / "keep.txt").write_text("mine\n")
            with pytest.raises(control.ControlError, match="keep.txt"):
                controller.undo()
            assert controller.rewind(0, "code", force=True)["overwritten"] == ["keep.txt"]
            assert (work / "keep.txt").read_text() == "original\n"
            assert [f["path"] for f in controller.put_back()["files"]] == ["keep.txt"]
            controller.send("what now?")
            wait_until(lambda: not controller.busy, what="the reply after restoring the user's edit")
    finally:
        srv.close()
    assert (work / "keep.txt").read_text() == "mine\n"
    notes = developer_texts(srv.requests[2]["input"])
    assert any("put back their own changes to these files: keep.txt" in t for t in notes)


def test_large_files_and_what_can_be_made_again_are_left_out_and_stay_out(tmp_path, monkeypatch):
    from freehand import snapshots
    monkeypatch.setattr(snapshots, "MAX_FILE_BYTES", 1000)
    work = tmp_path / "work"
    (work / "node_modules" / "x").mkdir(parents=True)
    (work / "node_modules" / "x" / "index.js").write_text("module")
    (work / "data [1].bin").write_bytes(b"x" * 5000)                    # a name with glob characters in it
    (work / "code.py").write_text("print(1)")
    (tmp_path / "session").mkdir()
    snaps = Snapshots(tmp_path / "session", work)
    commit = snaps.checkpoint("first")
    tracked = subprocess.run(["git", f"--git-dir={snaps.git_dir}", "ls-tree", "-r",
                              "--name-only", commit], capture_output=True, text=True).stdout.split()
    assert tracked == ["code.py"]
    (work / "data [1].bin").write_bytes(b"small now")                    # shrunk: still not a "new" file to undo
    (work / "code.py").write_text("print(2)")
    assert snaps.changes_since(commit) == [("M", "code.py")]
    snaps.undo()
    assert (work / "data [1].bin").read_bytes() == b"small now" and (work / "code.py").read_text() == "print(1)"


def test_a_nested_repository_with_no_commit_yet_is_left_out_and_undo_stays_on(tmp_path):
    work = tmp_path / "work"
    (work / "docs").mkdir(parents=True)
    git(work / "docs", "init", "-q")                                   # no commit yet: `git add -A` fails on it
    (work / "docs" / "notes.md").write_text("draft")
    (work / "lib").mkdir()
    git(work / "lib", "init", "-q")
    (work / "lib" / "a.txt").write_text("a")
    git(work / "lib", "add", "a.txt")
    git(work / "lib", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "one")
    (work / "code.py").write_text("print(1)")
    (tmp_path / "session").mkdir()
    snaps = Snapshots(tmp_path / "session", work)
    commit = snaps.checkpoint("first")
    assert commit and snaps.disabled is None
    tracked = subprocess.run(["git", f"--git-dir={snaps.git_dir}", "ls-tree", "-r", "--name-only", commit],
                             capture_output=True, text=True).stdout.split()
    assert tracked == ["code.py", "lib"]                               # one with commits stays a gitlink
    (work / "code.py").write_text("print(2)")
    (work / "docs" / "notes.md").write_text("edited")
    (work / "fresh").mkdir()                                           # made during the turn: undo leaves it be
    git(work / "fresh", "init", "-q")
    (work / "fresh" / "f.txt").write_text("f")
    assert snaps.changes_since(commit) == [("M", "code.py")]
    assert snaps.checkpoint("second") and snaps.disabled is None
    snaps.undo()
    snaps.undo()
    assert (work / "code.py").read_text() == "print(1)"
    assert (work / "docs" / "notes.md").read_text() == "edited" and (work / "lib" / "a.txt").read_text() == "a"
    assert (work / "fresh" / "f.txt").read_text() == "f"


def test_the_first_model_call_does_not_wait_for_the_snapshot_but_commands_do(tmp_path, monkeypatch):
    from freehand import snapshots
    real = snapshots.Snapshots.checkpoint
    taken = {}

    def slow(self, label):
        time.sleep(1.0)
        commit = real(self, label)
        taken["at"] = time.time()
        return commit
    monkeypatch.setattr(snapshots.Snapshots, "checkpoint", slow)
    srv = FakeResponses([[call("bash", 1, command="echo new > made.txt")], [say("made")]])
    asked = []
    work = tmp_path / "project"
    work.mkdir()
    try:
        session.save_setting("api_base", srv.url)
        d = session.create(work, interactive=True)
        with closing(control.Controller(d, work)) as c:
            c.listeners.append(lambda e: asked.append(time.time()) if e["type"] == "model_call" else None)
            c.send("make a file")
            wait_until(lambda: not c.busy, what="the turn")
            assert asked[0] < taken["at"]
            assert (work / "made.txt").exists()
            assert c.undo()["files"] == [{"status": "A", "path": "made.txt"}]
            assert not (work / "made.txt").exists()
    finally:
        srv.close()


def objects_in(git_dir: Path) -> int:
    return sum(1 for p in (git_dir / "objects").rglob("*") if p.is_file() and len(p.parent.name) == 2)


def test_sessions_in_one_folder_share_one_store_and_a_repository_lends_its_objects(tmp_path):
    work = tmp_path / "repo"
    work.mkdir()
    git(work, "init", "-q")
    for k in range(20):
        (work / f"f{k}.py").write_text(f"print({k})\n" * 50)
    git(work, "add", "-A")
    git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
    project_objects = objects_in(work / ".git")
    (work / "f0.py").write_text("changed\n")                            # not committed: this one is stored
    status = git(work, "status", "--porcelain")
    one, two = tmp_path / "s1", tmp_path / "s2"
    one.mkdir(), two.mkdir()
    a, b = Snapshots(one, work), Snapshots(two, work)
    assert a.git_dir == b.git_dir and not (one / "snapshots.git").exists()
    assert a.checkpoint("first")
    assert (a.git_dir / "objects" / "info" / "alternates").read_text().strip() == str((work / ".git" / "objects").resolve())
    stored = objects_in(a.git_dir)
    assert stored <= 4                                                  # the changed file, a tree, a commit: no copies
    assert b.checkpoint("second session")
    assert objects_in(a.git_dir) <= stored + 1                           # only its commit
    assert objects_in(work / ".git") == project_objects                  # nothing written to the project
    (work / "f1.py").write_text("broken\n")
    b.undo()
    assert git(work, "status", "--porcelain") == status                  # the project's index is untouched
    assert (work / "f1.py").read_text() == "print(1)\n" * 50 and (work / "f0.py").read_text() == "changed\n"
    assert [e["label"] for e in a.entries()] == ["first"]                # each session keeps its own checkpoints


def test_a_session_from_before_the_shared_store_keeps_its_own(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("a1")
    old = tmp_path / "old"
    (old / "snapshots.git").mkdir(parents=True)
    git(tmp_path, f"--git-dir={old / 'snapshots.git'}", "init", "-q")
    snaps = Snapshots(old, work)
    assert snaps.git_dir == old / "snapshots.git"
    assert snaps.checkpoint("old style")
    (work / "a.txt").write_text("a2")
    snaps.undo()
    assert (work / "a.txt").read_text() == "a1"


def turns(tmp_path, files):
    """A folder with *files*, and snapshots whose turns are run by turn(label, {path: text or None})."""
    work, sess = tmp_path / "work", tmp_path / "home" / "sessions" / "s1"
    work.mkdir()
    sess.mkdir(parents=True)
    for path, text in files.items():
        (work / path).write_text(text)
    snaps = Snapshots(sess, work)

    def turn(label, edits):
        commit = snaps.checkpoint(label)
        for path, text in edits.items():
            (work / path).unlink() if text is None else (work / path).write_text(text)
        snaps.finish(commit, snaps.diff(commit, max_chars=0)["to"])
        return commit
    return work, snaps, turn


LINES = "".join(f"line {i}\n" for i in range(1, 9))


def test_rewind_takes_back_only_the_turns_lines_and_keeps_edits_made_between_them(tmp_path):
    work, snaps, turn = turns(tmp_path, {"a.txt": LINES, "b.txt": "b0\n"})
    c1 = turn("turn 1", {"a.txt": LINES.replace("line 1\n", "agent 1\n")})
    (work / "a.txt").write_text((work / "a.txt").read_text().replace("line 8\n", "mine 8\n"))
    turn("turn 2", {"b.txt": "b1\n"})
    (work / "a.txt").write_text((work / "a.txt").read_text().replace("line 5\n", "mine 5\n"))

    preview = {f["path"]: f for f in snaps.preview_restore_to(c1)}
    assert preview["a.txt"]["kept"] and not preview["a.txt"]["conflict"]
    assert (preview["a.txt"]["added"], preview["a.txt"]["deleted"]) == (1, 1)
    assert not preview["b.txt"]["kept"]
    snaps.restore_to(c1, require_end=True)
    assert (work / "a.txt").read_text() == LINES.replace("line 8", "mine 8").replace("line 5", "mine 5")
    assert (work / "b.txt").read_text() == "b0\n"
    assert snaps.entries() == [] and snaps.overwritten is None


def test_the_same_lines_changed_between_turns_stop_the_rewind_until_forced_and_can_be_put_back(tmp_path):
    work, snaps, turn = turns(tmp_path, {"a.txt": "a0\n", "b.txt": "b0\n", "notes.txt": "n0\n"})
    c1 = turn("turn 1", {"a.txt": "a1-agent\n"})
    (work / "a.txt").write_text("a1-human\n")
    (work / "notes.txt").write_text("n1-human\n")
    turn("turn 2", {"b.txt": "b1-agent\n"})

    assert {f["path"]: f["conflict"] for f in snaps.preview_restore_to(c1)} == {"a.txt": True, "b.txt": False}
    with pytest.raises(SnapshotConflict, match=r"a\.txt changed after the agent edited it") as stopped:
        snaps.restore_to(c1, require_end=True)
    assert stopped.value.paths == ["a.txt"]
    assert (work / "a.txt").read_text() == "a1-human\n" and (work / "b.txt").read_text() == "b1-agent\n"
    assert len(snaps.entries()) == 2

    snaps.restore_to(c1, require_end=True, force=True)
    assert [(work / p).read_text() for p in ("a.txt", "b.txt", "notes.txt")] == ["a0\n", "b0\n", "n1-human\n"]
    before, paths = snaps.overwritten
    assert paths == ["a.txt"]
    snaps.restore_paths(before, paths)
    assert (work / "a.txt").read_text() == "a1-human\n" and (work / "b.txt").read_text() == "b0\n"


def test_undo_keeps_a_later_edit_elsewhere_in_the_file(tmp_path):
    work, snaps, turn = turns(tmp_path, {"a.txt": LINES})
    turn("turn 1", {"a.txt": LINES.replace("line 2\n", "agent 2\n")})
    (work / "a.txt").write_text((work / "a.txt").read_text().replace("line 7\n", "mine 7\n"))
    snaps.undo(require_end=True)
    assert (work / "a.txt").read_text() == LINES.replace("line 7", "mine 7")


def test_files_whose_lines_cannot_be_merged_are_conflicts(tmp_path):
    work, snaps, turn = turns(tmp_path, {"pic.bin": "\0one", "keep.txt": "k\n"})
    c1 = turn("turn 1", {"pic.bin": "\0two", "new.txt": "agent\n"})
    (work / "pic.bin").write_text("\0three")
    (work / "new.txt").write_text("agent\nmine\n")
    with pytest.raises(SnapshotConflict) as stopped:
        snaps.restore_to(c1, require_end=True)
    assert stopped.value.paths == ["new.txt", "pic.bin"]
    snaps.restore_to(c1, require_end=True, force=True)
    assert (work / "pic.bin").read_text() == "\0one" and not (work / "new.txt").exists()


def test_a_file_the_person_already_put_back_is_left_alone(tmp_path):
    work, snaps, turn = turns(tmp_path, {"a.txt": "a0\n"})
    c1 = turn("turn 1", {"a.txt": "a1\n"})
    (work / "a.txt").write_text("a0\n")
    assert snaps.preview_restore_to(c1) == []
    assert snaps.restore_to(c1, require_end=True) == []



def _turn_end(snaps: Snapshots, commit: str) -> None:
    found = snaps.diff(commit, max_chars=0)
    snaps.finish(commit, found["to"])


def _store_entries(snaps: Snapshots, entries: list[dict]) -> None:
    snaps.index.write_text(json.dumps(entries), encoding="utf-8")


@pytest.mark.parametrize("mode", ["undo", "rewind", "partial", "force"])
def test_env_and_cache_unignored_inside_turn_survive_all_restore_modes(tmp_path, mode):
    work = tmp_path / "repo"
    work.mkdir()
    git(work, "init", "-q")
    rules = ".env\ncache/\n"
    (work / ".gitignore").write_text(rules)
    (work / ".env").write_text("ENV=initial\n")
    (work / "cache" / "sub").mkdir(parents=True)
    (work / "cache" / "sub" / "data.bin").write_bytes(b"cached-bytes")
    (work / "node_modules" / "pkg").mkdir(parents=True)
    (work / "node_modules" / "pkg" / "index.js").write_text("module\n")
    (work / "code.txt").write_text("base\n")
    sess = tmp_path / "session"
    sess.mkdir()
    snaps = Snapshots(sess, work)

    commit = snaps.checkpoint("edit ignores")
    assert commit
    entry = snaps.entries()[-1]
    assert ".env" in entry["ignored"] and "cache/" in entry["ignored"]
    assert "node_modules/" in entry["ignored"]
    assert not any(p.startswith("node_modules/") and p != "node_modules/" for p in entry["ignored"])
    stored = git(work, f"--git-dir={snaps.git_dir}", "ls-tree", "-r", "--name-only", commit).splitlines()
    assert "code.txt" in stored
    assert not {".env", "cache/sub/data.bin", "node_modules/pkg/index.js"} & set(stored)

    # * The turn drops the ignore rules and creates ordinary neighbours beside the formerly ignored paths.
    (work / ".gitignore").write_text("")
    (work / "code.txt").write_text("turn\n")
    (work / ".env2").write_text("ordinary env2\n")
    (work / "cache2").mkdir()
    (work / "cache2" / "new.txt").write_text("ordinary cache2\n")
    _turn_end(snaps, commit)

    if mode == "undo":
        snaps.undo(require_end=True)
    elif mode == "force":
        snaps.undo(require_end=True, force=True)
    elif mode == "rewind":
        snaps.restore_to(commit, require_end=True)
    else:
        snaps.restore_paths(commit, [".env", "cache/sub/data.bin", ".gitignore", "code.txt",
                                     ".env2", "cache2/new.txt"])
        assert len(snaps.entries()) == 1

    assert (work / ".env").read_text() == "ENV=initial\n"
    assert (work / "cache" / "sub" / "data.bin").read_bytes() == b"cached-bytes"
    assert (work / "node_modules" / "pkg" / "index.js").read_text() == "module\n"
    assert not (work / ".env2").exists() and not (work / "cache2").exists()
    assert (work / "code.txt").read_text() == "base\n"
    assert (work / ".gitignore").read_text() == rules
    if mode != "partial":
        assert snaps.entries() == []


def test_ignored_boundaries_and_common_parent_do_not_protect_other_files(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / ".gitignore").write_text("secret.env\nout/*.dat\n")
    (work / "secret.env").write_text("token=initial\n")
    (work / "out").mkdir()
    (work / "out" / "first.dat").write_text("one\n")
    (work / "out" / "second.dat").write_text("two\n")
    (work / "out" / "readme.md").write_text("readme\n")
    sess = tmp_path / "session"
    sess.mkdir()
    snaps = Snapshots(sess, work)
    commit = snaps.checkpoint("turn")

    (work / ".gitignore").write_text("")
    (work / "secret.env2").write_text("not ignored before\n")
    (work / "secret.env.bak").write_text("sibling prefix\n")
    (work / "out" / "new.txt").write_text("ordinary child of shared parent\n")
    _turn_end(snaps, commit)
    snaps.undo(require_end=True)

    assert (work / "secret.env").read_text() == "token=initial\n"
    assert (work / "out" / "first.dat").read_text() == "one\n"
    assert (work / "out" / "second.dat").read_text() == "two\n"
    assert (work / "out" / "readme.md").read_text() == "readme\n"
    assert not (work / "secret.env2").exists() and not (work / "secret.env.bak").exists()
    assert not (work / "out" / "new.txt").exists()


@pytest.mark.parametrize("fault", ["stderr-warning", "exit-failure", "unterminated", "invalid-utf8"])
def test_inventory_git_fault_disables_checkpoint_without_saving_then_recovers(tmp_path, monkeypatch, fault):
    work = tmp_path / "work"
    work.mkdir()
    (work / ".env").write_text("ENV=1\n")
    (work / "a.txt").write_text("a0\n")
    sess = tmp_path / "session"
    sess.mkdir()
    snaps = Snapshots(sess, work)
    good = snaps.checkpoint("good-before")
    assert good and snaps.disabled is None
    before_bytes = snaps.index.read_bytes()

    real_run = subprocess.run
    inject = {"on": True}

    def fake_run(command, *args, **kwargs):
        if (inject["on"] and isinstance(command, (list, tuple))
                and "ls-files" in command and "--ignored" in command):
            if fault == "stderr-warning":
                return subprocess.CompletedProcess(command, 0, stdout=b".env\0", stderr=b"warning: unreadable dir\n")
            if fault == "exit-failure":
                return subprocess.CompletedProcess(command, 128, stdout=b".env\0", stderr=b"")
            if fault == "unterminated":
                return subprocess.CompletedProcess(command, 0, stdout=b".env", stderr=b"")
            return subprocess.CompletedProcess(command, 0, stdout=b"\xff\0", stderr=b"")
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert snaps.checkpoint("faulty") is None
    assert snaps.disabled
    assert snaps.index.read_bytes() == before_bytes
    assert [e["label"] for e in snaps.entries()] == ["good-before"]

    inject["on"] = False
    recovered = snaps.checkpoint("good-after")
    assert recovered and snaps.disabled is None
    assert [e["label"] for e in snaps.entries()] == ["good-before", "good-after"]
    (work / "a.txt").write_text("a1\n")
    _turn_end(snaps, recovered)
    snaps.undo(require_end=True)
    assert (work / "a.txt").read_text() == "a0\n"


@pytest.mark.parametrize("bad_ignored", ["not-a-list", ["ok", ""]], ids=["string", "empty-item"])
def test_malformed_ignored_record_aborts_restore_before_any_mutation(tmp_path, bad_ignored):
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("a0\n")
    (work / ".env").write_text("ENV=1\n")
    sess = tmp_path / "session"
    sess.mkdir()
    snaps = Snapshots(sess, work)
    commit = snaps.checkpoint("turn")
    (work / "a.txt").write_text("a1\n")
    (work / "new.txt").write_text("new\n")
    _turn_end(snaps, commit)

    entries = snaps.entries()
    entries[-1]["ignored"] = bad_ignored
    _store_entries(snaps, entries)
    saved_bytes = snaps.index.read_bytes()
    called = []

    def hook():
        called.append(True)

    for operation in (
        lambda: snaps.undo(require_end=True, before_apply=hook),
        lambda: snaps.restore_to(commit, require_end=True, force=True, before_apply=hook),
        lambda: snaps.restore_paths(commit, ["a.txt"], before_apply=hook),
    ):
        with pytest.raises(SnapshotError):
            operation()

    assert called == []
    assert (work / "a.txt").read_text() == "a1\n" and (work / "new.txt").read_text() == "new\n"
    assert (work / ".env").read_text() == "ENV=1\n"
    assert snaps.index.read_bytes() == saved_bytes


def test_external_unignore_between_turns_keeps_later_visible_edits_in_preview_and_rewind(tmp_path):
    work = tmp_path / "repo"
    work.mkdir()
    git(work, "init", "-q")
    exclude = work / ".git" / "info" / "exclude"
    original_exclude = exclude.read_text()
    exclude.write_text(original_exclude + "\nlocal.log\n")
    (work / "local.log").write_text("local-v1\n")
    (work / "other.txt").write_text("o1\n")
    sess = tmp_path / "session"
    sess.mkdir()
    snaps = Snapshots(sess, work)

    first = snaps.checkpoint("turn 1")
    assert "local.log" in snaps.entries()[-1]["ignored"]
    (work / "other.txt").write_text("o2\n")
    _turn_end(snaps, first)

    # * External exclusion changes in .git/info/exclude between turns, without touching any tracked ignore file.
    exclude.write_text(original_exclude)
    second = snaps.checkpoint("turn 2")
    assert "local.log" not in snaps.entries()[-1]["ignored"]
    (work / "local.log").write_text("local-v2-agent\n")
    (work / "second_only.txt").write_text("created in turn 2\n")
    _turn_end(snaps, second)

    preview = {row["path"]: row["status"] for row in snaps.preview_restore_to(first)}
    assert preview.get("local.log") == "M" and "second_only.txt" in preview
    assert ("M", "local.log") in snaps.restore_changes(first)

    snaps.restore_to(first, require_end=True)
    assert (work / "local.log").read_text() == "local-v1\n"
    assert (work / "other.txt").read_text() == "o1\n"
    assert not (work / "second_only.txt").exists()


def test_file_becoming_ignored_in_turn_does_not_create_blocking_false_deletion(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "local.log").write_text("log-body\n")
    (work / "keep.txt").write_text("k0\n")
    sess = tmp_path / "session"
    sess.mkdir()
    snaps = Snapshots(sess, work)
    commit = snaps.checkpoint("turn")
    (work / ".gitignore").write_text("local.log\n")
    (work / "keep.txt").write_text("k-agent\n")
    (work / "added.txt").write_text("added\n")
    _turn_end(snaps, commit)
    assert "local.log" in snaps.entries()[-1].get("end_ignored", [])

    snaps.undo(require_end=True)
    assert (work / "local.log").read_text() == "log-body\n"
    assert (work / "keep.txt").read_text() == "k0\n"
    assert not (work / "added.txt").exists() and not (work / ".gitignore").exists()


@pytest.mark.parametrize("replacement", ["file", "dir"])
def test_late_ignored_replacement_of_deleted_path_blocks_force_and_partial_before_mutation(tmp_path, replacement):
    work = tmp_path / "repo"
    work.mkdir()
    git(work, "init", "-q")
    exclude = work / ".git" / "info" / "exclude"
    original_exclude = exclude.read_text()
    (work / "victim").write_text("v0\n")
    (work / "del.txt").write_text("del0\n")
    (work / "keep.txt").write_text("keep0\n")
    sess = tmp_path / "session"
    sess.mkdir()
    snaps = Snapshots(sess, work)

    commit = snaps.checkpoint("turn")
    (work / "victim").unlink()
    (work / "del.txt").unlink()
    (work / "keep.txt").write_text("keep-agent\n")
    (work / "added.txt").write_text("added\n")
    _turn_end(snaps, commit)
    assert not snaps.entries()[-1].get("end_ignored")

    # * Only after the turn ends does the person ignore and manually recreate the deleted path.
    exclude.write_text(original_exclude + "\nvictim\n")
    if replacement == "file":
        (work / "victim").write_text("manual-file\n")
    else:
        (work / "victim").mkdir()
        (work / "victim" / "inner.txt").write_text("manual-inner\n")

    called = []

    def hook():
        called.append(True)

    for operation in (
        lambda: snaps.undo(require_end=True, force=True, before_apply=hook),
        lambda: snaps.restore_to(commit, require_end=True, force=True, before_apply=hook),
        lambda: snaps.restore_paths(commit, ["victim", "keep.txt"], before_apply=hook),
    ):
        with pytest.raises(SnapshotError):
            operation()

        assert called == []
        assert (work / "keep.txt").read_text() == "keep-agent\n"
        assert not (work / "del.txt").exists() and (work / "added.txt").read_text() == "added\n"
        assert len(snaps.entries()) == 1
    if replacement == "file":
        assert (work / "victim").read_text() == "manual-file\n"
    else:
        assert (work / "victim" / "inner.txt").read_text() == "manual-inner\n"

    # * Partial restore of an unaffected neighbour succeeds without touching the manual replacement.
    snaps.restore_paths(commit, ["keep.txt"])
    assert (work / "keep.txt").read_text() == "keep0\n"
    assert (work / "victim").exists()

    # * With the obstruction removed, the turn's real deletions and additions are still restored by Undo.
    if replacement == "file":
        (work / "victim").unlink()
    else:
        (work / "victim" / "inner.txt").unlink()
        (work / "victim").rmdir()
    exclude.write_text(original_exclude)
    snaps.undo(require_end=True)
    assert (work / "victim").read_text() == "v0\n" and (work / "del.txt").read_text() == "del0\n"
    assert not (work / "added.txt").exists() and snaps.entries() == []


def test_force_rewind_and_put_back_keep_ignored_file_untouched(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / ".gitignore").write_text(".env\n")
    (work / ".env").write_text("ENV=keep\n")
    (work / "keep.txt").write_text("base\n")
    sess = tmp_path / "session"
    sess.mkdir()
    snaps = Snapshots(sess, work)
    commit = snaps.checkpoint("turn")
    (work / "keep.txt").write_text("agent\n")
    _turn_end(snaps, commit)
    (work / "keep.txt").write_text("human\n")

    snaps.restore_to(commit, require_end=True, force=True)
    assert (work / "keep.txt").read_text() == "base\n"
    assert (work / ".env").read_text() == "ENV=keep\n"
    assert snaps.overwritten is not None

    (work / ".env").write_text("ENV=human-later\n")
    before, paths = snaps.overwritten
    assert paths == ["keep.txt"]
    done = snaps.restore_paths(before, paths)
    assert done == [("M", "keep.txt")]
    assert (work / "keep.txt").read_text() == "human\n"
    assert (work / ".env").read_text() == "ENV=human-later\n"


def test_legacy_checkpoint_with_end_without_ignored_keeps_planned_undo_and_resume(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("a0\n")
    (work / "gone.txt").write_text("g0\n")
    sess = tmp_path / "session"
    sess.mkdir()
    snaps = Snapshots(sess, work)
    commit = snaps.checkpoint("legacy")
    (work / "a.txt").write_text("a1\n")
    (work / "gone.txt").unlink()
    (work / "added.txt").write_text("added\n")
    _turn_end(snaps, commit)

    entries = snaps.entries()
    del entries[-1]["ignored"]
    _store_entries(snaps, entries)

    preview = {row["path"]: row["status"] for row in snaps.preview_restore_to(commit)}
    assert preview == {"a.txt": "M", "added.txt": "A", "gone.txt": "D"}
    snaps.undo(require_end=True)
    assert (work / "a.txt").read_text() == "a0\n" and (work / "gone.txt").read_text() == "g0\n"
    assert not (work / "added.txt").exists() and snaps.entries() == []

    # * A continuation of a legacy record without an inventory key still keeps its two intervals for Undo.
    legacy = snaps.checkpoint("legacy continuation")
    assert legacy
    (work / "a.txt").write_text("legacy-1\n")
    _turn_end(snaps, legacy)
    entries = snaps.entries()
    del entries[-1]["ignored"]
    _store_entries(snaps, entries)
    resumed = snaps.resume(legacy)
    (work / "b.txt").write_text("from continuation\n")
    _turn_end(snaps, resumed)
    snaps.undo(require_end=True)
    assert (work / "a.txt").read_text() == "a0\n" and not (work / "b.txt").exists()


def test_legacy_checkpoint_without_end_keeps_end_guard_and_legacy_fallback(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("a0\n")
    sess = tmp_path / "session"
    sess.mkdir()
    snaps = Snapshots(sess, work)
    commit = snaps.checkpoint("no end")
    entries = snaps.entries()
    del entries[-1]["ignored"]
    _store_entries(snaps, entries)
    (work / "a.txt").write_text("a1\n")
    (work / "added.txt").write_text("added\n")

    with pytest.raises(SnapshotError):
        snaps.undo(require_end=True)
    with pytest.raises(SnapshotError):
        snaps.restore_to(commit, require_end=True)
    assert (work / "a.txt").read_text() == "a1\n" and (work / "added.txt").exists()
    assert len(snaps.entries()) == 1

    # * Explicit non-require_end Undo retains the pre-plan restore behaviour for old checkpoints.
    snaps.undo(require_end=False)
    assert (work / "a.txt").read_text() == "a0\n" and not (work / "added.txt").exists()
    assert snaps.entries() == []


def test_controller_retry_after_ignore_rule_tool_and_manual_delete_undo_restores_turns_not_log(tmp_path):
    work = tmp_path / "project"
    work.mkdir()
    (work / "local.log").write_text("keep-log\n")
    (work / "a.txt").write_text("base-a\n")
    failure = ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}})
    srv = FakeResponses([
        [call("bash", 1, command="printf 'local.log\\n' >> .gitignore && printf 'a1\\n' > a.txt")],
        failure,
        [call("bash", 2, command="printf 'a2\\n' > a.txt && printf 'b\\n' > b.txt")],
        [say("done")],
    ])
    try:
        session.save_setting("api_base", srv.url)
        d = session.create(work, interactive=True)
        with closing(control.Controller(d, work)) as controller:
            controller.send("ignore local log and edit files")
            wait_until(lambda: not controller.busy and bool(controller.state().get("retry_id")),
                       what="the failed first attempt")
            retry_id = controller.state()["retry_id"]
            assert (work / "local.log").read_text() == "keep-log\n"
            assert "local.log" in controller.snaps.entries()[-1].get("end_ignored", [])

            # * The person removes the now-ignored file between the failed attempt and its continuation.
            (work / "local.log").unlink()
            assert controller.retry_model(retry_id) == "started"
            wait_until(lambda: not controller.busy and len(srv.requests) == 4, what="the retried turn")
            assert (work / "b.txt").exists() and (work / "a.txt").read_text() == "a2\n"

            undone = controller.undo()
            paths = {row["path"] for row in undone["files"]}
            assert {"a.txt", "b.txt"} <= paths and "local.log" not in paths
            assert not (work / "local.log").exists()
            assert (work / "a.txt").read_text() == "base-a\n"
            assert not (work / "b.txt").exists() and not (work / ".gitignore").exists()
    finally:
        srv.close()
