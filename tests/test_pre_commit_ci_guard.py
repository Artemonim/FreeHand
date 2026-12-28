"""Pre-commit CI guard and hook contracts in isolated Git repositories."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
GIT = shutil.which("git")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
GUARD_REL = "tools/ci/pre_commit_ci_guard.py"
HOOK_REL = ".githooks/pre-commit"
STABLE_BLOCK_CODES = (
    "ci_failed",
    "stale_head",
    "missing_fingerprint",
    "content_drift",
    "partial_staging",
)
requires_git = pytest.mark.skipif(not GIT, reason="git is not available")


def _git_env(base_dir: Path, base: dict[str, str] | None = None) -> dict[str, str]:
    """Isolate Git from operator/system config and put the real Python first for hook fallback."""
    env = {
        key: value
        for key, value in (base if base is not None else os.environ).items()
        if not key.upper().startswith("GIT_")
    }
    home = base_dir / "isolated-git-home"
    home.mkdir(parents=True, exist_ok=True)
    global_config = home / "empty-gitconfig"
    if not global_config.exists():
        global_config.write_bytes(b"")
    path_key = next((key for key in env if key.upper() == "PATH"), "PATH")
    python_dir = str(Path(sys.executable).parent)
    env[path_key] = python_dir + os.pathsep + env.get(path_key, "")
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=str(global_config),
        GIT_TERMINAL_PROMPT="0",
        HOME=str(home),
        USERPROFILE=str(home),
        XDG_CONFIG_HOME=str(home),
        GIT_AUTHOR_NAME="Guard Test",
        GIT_AUTHOR_EMAIL="guard-test@example.invalid",
        GIT_COMMITTER_NAME="Guard Test",
        GIT_COMMITTER_EMAIL="guard-test@example.invalid",
    )
    return env


def _git(
    repo: Path,
    env: dict[str, str],
    *args: str,
    cwd: Path | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        [GIT or "git", "--no-optional-locks", *args],
        cwd=cwd or repo,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
        creationflags=NO_WINDOW,
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"git {args} exited {proc.returncode}: {proc.stderr}")
    return proc


def _new_repo(
    tmp_path: Path,
    name: str = "repo",
    *,
    hook_rel: str = HOOK_REL,
    hooks_path: str | None = ".githooks",
) -> tuple[Path, dict[str, str]]:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    env = _git_env(tmp_path)
    _git(repo, env, "init", "-q")
    _git(repo, env, "config", "user.name", "Guard Test")
    _git(repo, env, "config", "user.email", "guard-test@example.invalid")
    _git(repo, env, "config", "commit.gpgsign", "false")
    _git(repo, env, "config", "core.autocrlf", "false")
    if hooks_path is not None:
        _git(repo, env, "config", "core.hooksPath", hooks_path)
    guard_dest = repo / GUARD_REL
    guard_dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ROOT / GUARD_REL, guard_dest)
    if hook_rel:
        hook_dest = repo / hook_rel
        hook_dest.parent.mkdir(parents=True, exist_ok=True)
        hook_dest.write_bytes((ROOT / HOOK_REL).read_bytes())
        hook_dest.chmod(0o755)
    (repo / ".gitignore").write_bytes(b".ci_cache/\n.enforcer/\n")
    (repo / "tracked.txt").write_bytes(b"base content\n")
    return repo, env


def _commit(repo: Path, env: dict[str, str], *extra: str, message: str = "test commit"):
    return _git(repo, env, "commit", "-m", message, *extra, check=False)


def _head(repo: Path, env: dict[str, str]) -> str:
    return _git(repo, env, "rev-parse", "--verify", "HEAD").stdout.strip()


def _head_tree(repo: Path, env: dict[str, str]) -> str:
    return _git(repo, env, "rev-parse", "HEAD^{tree}").stdout.strip()


def _eol(repo: Path, env: dict[str, str], rel: str) -> str:
    return _git(repo, env, "ls-files", "--eol", "--", rel).stdout


def _assert_blocked(
    repo: Path,
    env: dict[str, str],
    proc: subprocess.CompletedProcess[str],
    head: str,
    code: str,
) -> None:
    assert proc.returncode != 0, proc.stderr
    assert code in proc.stderr, proc.stderr
    assert _head(repo, env) == head


def _fingerprint(repo: Path, env: dict[str, str]) -> str:
    proc = subprocess.run(
        [
            sys.executable,
            str(repo / GUARD_REL),
            "--repo-root",
            str(repo),
            "--emit-fingerprint",
        ],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
        creationflags=NO_WINDOW,
    )
    assert proc.returncode == 0, proc.stderr
    value = proc.stdout.strip()
    assert value
    return value


def _write_report(
    repo: Path,
    env: dict[str, str],
    *,
    passed: bool = True,
    head: str | None = None,
    fingerprint: str | None = None,
) -> Path:
    report = repo / ".ci_cache/report.json"
    report.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "ci": {
            "passed": passed,
            "head": head if head is not None else _head(repo, env),
            "tested_content_fingerprint": (
                fingerprint if fingerprint is not None else _fingerprint(repo, env)
            ),
        }
    }
    report.write_text(json.dumps(payload), encoding="utf-8")
    return report


@requires_git
def test_pre_commit_real_commit_unborn_clean_and_post_check_drift(tmp_path):
    repo, env = _new_repo(tmp_path, "work tree é space")
    # * Unborn HEAD needs no CI report yet; the real commit must create both HEAD and its tree.
    assert not (repo / ".ci_cache/report.json").exists()
    _git(repo, env, "add", "-A")
    initial = _commit(repo, env, message="unborn initial")
    assert initial.returncode == 0, initial.stderr
    head0 = _head(repo, env)
    tree0 = _head_tree(repo, env)
    assert len(head0) == 40 and tree0
    assert (
        "tracked.txt"
        in _git(repo, env, "ls-tree", "--name-only", "HEAD").stdout.splitlines()
    )
    assert _git(repo, env, "status", "--porcelain").stdout == ""

    # * A report verified at HEAD0 must not authorize any later worktree or index content change.
    _write_report(repo, env)
    empty_ok = _commit(repo, env, "--allow-empty", message="clean after report")
    assert empty_ok.returncode == 0, empty_ok.stderr
    head1 = _head(repo, env)
    tree1 = _head_tree(repo, env)
    assert head1 != head0 and tree1 == tree0
    _write_report(repo, env)

    (repo / "tracked.txt").write_bytes(b"unstaged after check\n")
    unstaged = _commit(repo, env, "--allow-empty")
    _assert_blocked(repo, env, unstaged, head1, "content_drift")
    assert _head_tree(repo, env) == tree1
    (repo / "tracked.txt").write_bytes(b"base content\n")

    extra = repo / "new-after-check.txt"
    extra.write_bytes(b"new untracked input\n")
    untracked = _commit(repo, env, "--allow-empty")
    _assert_blocked(repo, env, untracked, head1, "content_drift")
    assert _head_tree(repo, env) == tree1
    extra.unlink()

    (repo / "tracked.txt").write_bytes(b"staged after check\n")
    _git(repo, env, "add", "tracked.txt")
    staged_drift = _commit(repo, env)
    _assert_blocked(repo, env, staged_drift, head1, "content_drift")
    assert _head_tree(repo, env) == tree1
    _git(repo, env, "reset", "--hard", "HEAD")

    clean_again = _commit(repo, env, "--allow-empty", message="restored matches report")
    assert clean_again.returncode == 0, clean_again.stderr
    assert _head(repo, env) != head1


@requires_git
def test_pre_commit_rejects_invalid_report_matrix_with_valid_control(tmp_path):
    repo, env = _new_repo(tmp_path)
    _git(repo, env, "add", "-A")
    initial = _commit(repo, env, message="base")
    assert initial.returncode == 0, initial.stderr
    head0 = _head(repo, env)
    tree0 = _head_tree(repo, env)
    valid_report = _write_report(repo, env).read_text(encoding="utf-8")
    valid_payload = json.loads(valid_report)
    report_path = repo / ".ci_cache/report.json"

    def red_report() -> str:
        payload = json.loads(valid_report)
        payload["ci"]["passed"] = False
        return json.dumps(payload)

    def other_head_report() -> str:
        payload = json.loads(valid_report)
        payload["ci"]["head"] = "1" * 40
        return json.dumps(payload)

    def drop_key(key: str) -> str:
        payload = json.loads(valid_report)
        del payload["ci"][key]
        return json.dumps(payload)

    def set_fp(value: str) -> str:
        payload = json.loads(valid_report)
        payload["ci"]["tested_content_fingerprint"] = value
        return json.dumps(payload)

    missing_ci = dict(valid_payload)
    del missing_ci["ci"]
    variants = [
        ("missing", None),
        ("broken_json", "{not valid json"),
        ("no_ci_object", json.dumps(missing_ci)),
        ("ci_not_object", json.dumps({"ci": []})),
        ("ci_red", red_report()),
        ("other_head", other_head_report()),
        ("missing_fingerprint", drop_key("tested_content_fingerprint")),
        ("empty_fingerprint", set_fp("")),
        ("blank_fingerprint", set_fp("   ")),
    ]
    for label, content in variants:
        if content is None:
            report_path.unlink(missing_ok=True)
        else:
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(content, encoding="utf-8")
        blocked = _commit(repo, env, "--allow-empty", message=f"bad report {label}")
        assert blocked.returncode != 0, f"unexpected pass for {label}"
        assert _head(repo, env) == head0 and _head_tree(repo, env) == tree0, label

    # * Same repository and commit state pass once a valid report is restored.
    report_path.write_text(valid_report, encoding="utf-8")
    control = _commit(repo, env, "--allow-empty", message="valid control")
    assert control.returncode == 0, control.stderr
    assert _head(repo, env) != head0


@requires_git
def test_pre_commit_scope_excludes_ignored_cache_local_and_submodules(tmp_path):
    repo, env = _new_repo(tmp_path)
    (repo / ".gitignore").write_bytes(
        b".ci_cache/\n.enforcer/\nignored.log\nignored-dir/\n"
    )
    (repo / ".gitmodules").write_text(
        '[submodule "vendor"]\n\tpath = vendor/pkg\n\turl = https://example.invalid/vendor.git\n',
        encoding="utf-8",
        newline="\n",
    )
    ignored_file = repo / "ignored.log"
    ignored_nested = repo / "ignored-dir/nested.txt"
    submodule_file = repo / "vendor/pkg/inner.txt"
    cache_file = repo / ".ci_cache/cache-entry"
    enforcer_file = repo / ".enforcer/state"
    local_cfg = repo / ".ci.local.json"
    for path in (
        ignored_file,
        ignored_nested,
        submodule_file,
        cache_file,
        enforcer_file,
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"initial excluded bytes\n")
    local_cfg.write_text('{"schema_version": 1}', encoding="utf-8")

    _git(repo, env, "add", "-A")
    initial = _commit(repo, env, message="with excluded paths present")
    assert initial.returncode == 0, initial.stderr
    # * Excluded paths are present in the working tree but must not break clean-tree fingerprint parity.
    report = _write_report(repo, env)
    first = _commit(repo, env, "--allow-empty", message="excluded paths ignored")
    assert first.returncode == 0, first.stderr

    base_fp = _fingerprint(repo, env)
    for path in (
        ignored_file,
        ignored_nested,
        submodule_file,
        cache_file,
        enforcer_file,
    ):
        path.write_bytes(b"changed excluded bytes\n")
    local_cfg.write_text('{"schema_version": 1, "test_workers": 2}', encoding="utf-8")
    extra_cache = repo / ".ci_cache/another"
    extra_cache.write_bytes(b"new cache file\n")
    modules_text = (
        (repo / ".gitmodules")
        .read_text(encoding="utf-8")
        .replace("vendor.git", "vendor-renamed.git")
    )
    (repo / ".gitmodules").write_text(modules_text, encoding="utf-8", newline="\n")
    assert _fingerprint(repo, env) == base_fp

    # * Non-ignored untracked and tracked changes both alter the observable working-tree fingerprint.
    untracked = repo / "untracked-input.txt"
    untracked.write_bytes(b"untracked input\n")
    untracked_fp = _fingerprint(repo, env)
    assert untracked_fp != base_fp
    untracked.unlink()
    assert _fingerprint(repo, env) == base_fp

    (repo / "tracked.txt").write_bytes(b"tracked edit\n")
    assert _fingerprint(repo, env) != base_fp
    report.unlink(missing_ok=True)
    # * Deleted tracked file (not staged) changes the working-tree fingerprint away from HEAD.
    _git(repo, env, "reset", "--hard", "HEAD")
    clean_fp = _fingerprint(repo, env)
    (repo / "tracked.txt").unlink()
    deleted_fp = _fingerprint(repo, env)
    assert deleted_fp != clean_fp


@requires_git
def test_pre_commit_non_ascii_and_escaped_paths_roundtrip_and_drift(tmp_path):
    repo, env = _new_repo(tmp_path)
    unicode_file = repo / "файл é 🎉.txt"
    unicode_file.write_bytes(b"unicode one\n")
    special_names = ["файл é 🎉.txt"]
    if os.name != "nt":
        # * POSIX permits tabs, newlines, quotes, backslashes and control bytes inside a single path.
        special_rel = 'esc-\t-\n-\\-"-\x01-\x7f.txt'
        (repo / special_rel).write_bytes(b"special one\n")
        special_names.append(special_rel)

    originals = {rel: (repo / rel).read_bytes() for rel in special_names}
    _git(repo, env, "add", "-A")
    initial = _commit(repo, env, message="escaped names base")
    assert initial.returncode == 0, initial.stderr
    report_fp = _fingerprint(repo, env)
    _write_report(repo, env, fingerprint=report_fp)
    clean = _commit(repo, env, "--allow-empty", message="escaped names clean")
    assert clean.returncode == 0, clean.stderr

    # * The clean commit advanced HEAD, so rebind the report before isolating content_drift.
    _write_report(repo, env, fingerprint=report_fp)
    head_clean = _head(repo, env)
    for rel in special_names:
        path = repo / rel
        path.write_bytes(b"unicode and escape changed\n")
        assert _fingerprint(repo, env) != report_fp
        drift = _commit(repo, env, "--allow-empty", message="escaped unstaged drift")
        _assert_blocked(repo, env, drift, head_clean, "content_drift")
        path.write_bytes(originals[rel])
        assert _fingerprint(repo, env) == report_fp
    (repo / special_names[0]).write_bytes(b"committed second version\n")
    _git(repo, env, "add", "--", special_names[0])
    _write_report(repo, env)
    committed = _commit(repo, env, message="escaped change staged")
    assert committed.returncode == 0, committed.stderr
    blob = subprocess.run(
        [GIT or "git", "show", f"HEAD:{special_names[0]}"],
        cwd=repo,
        env=env,
        capture_output=True,
        timeout=60,
        check=False,
        creationflags=NO_WINDOW,
    )
    assert blob.returncode == 0 and blob.stdout == b"committed second version\n"


@requires_git
def test_pre_commit_blocks_partial_staging_forgotten_deletion_and_ita(tmp_path):
    repo, env = _new_repo(tmp_path)
    (repo / "a.txt").write_bytes(b"a0\n")
    (repo / "b.txt").write_bytes(b"b0\n")
    (repo / "gone.txt").write_bytes(b"remove-me\n")
    _git(repo, env, "add", "-A")
    initial = _commit(repo, env, message="index base")
    assert initial.returncode == 0, initial.stderr
    head0 = _head(repo, env)

    # * Unstaged second edit differs from the staged blob even when the report matches the working tree.
    (repo / "a.txt").write_bytes(b"a1 staged\n")
    _git(repo, env, "add", "a.txt")
    (repo / "a.txt").write_bytes(b"a2 unstaged\n")
    _write_report(repo, env)
    partial = _commit(repo, env, "--allow-empty")
    _assert_blocked(repo, env, partial, head0, "partial_staging")

    _git(repo, env, "reset", "--hard", "HEAD")
    (repo / "a.txt").write_bytes(b"a1 staged\n")
    _git(repo, env, "add", "a.txt")
    (repo / "b.txt").write_bytes(b"b1 unstaged\n")
    _write_report(repo, env)
    other_unstaged = _commit(repo, env, "--allow-empty")
    _assert_blocked(repo, env, other_unstaged, head0, "partial_staging")

    _git(repo, env, "reset", "--hard", "HEAD")
    (repo / "gone.txt").unlink()
    _write_report(repo, env)
    forgotten = _commit(repo, env, "--allow-empty")
    _assert_blocked(repo, env, forgotten, head0, "partial_staging")
    _git(repo, env, "reset", "--hard", "HEAD")
    assert _git(repo, env, "status", "--porcelain").stdout == ""

    # * Intent-to-add belongs to the worktree but is not staged content, even when empty.
    # * Test empty and non-empty ITA from clean states so neither masks the other.
    empty_ita = repo / "empty-ita.txt"
    empty_ita.write_bytes(b"")
    _git(repo, env, "add", "-N", "--", "empty-ita.txt")
    _write_report(repo, env)
    ita_empty = _commit(repo, env, "--allow-empty")
    _assert_blocked(repo, env, ita_empty, head0, "partial_staging")
    _git(repo, env, "reset", "--hard", "HEAD")
    assert not empty_ita.exists()
    assert _git(repo, env, "status", "--porcelain").stdout == ""

    nonempty_ita = repo / "nonempty-ita.txt"
    nonempty_ita.write_bytes(b"ita payload\n")
    _git(repo, env, "add", "-N", "--", "nonempty-ita.txt")
    _write_report(repo, env)
    ita_nonempty = _commit(repo, env, "--allow-empty")
    _assert_blocked(repo, env, ita_nonempty, head0, "partial_staging")

    # * Control: staging the ITA file for real with a fresh report makes it committable.
    _git(repo, env, "add", "--", "nonempty-ita.txt")
    _write_report(repo, env)
    staged_ok = _commit(repo, env, message="ita file fully staged")
    assert staged_ok.returncode == 0, staged_ok.stderr
    assert _head(repo, env) != head0


@requires_git
def test_pre_commit_commit_only_temp_index_and_staged_delete_rename(tmp_path):
    repo, env = _new_repo(tmp_path)
    (repo / "only-a.txt").write_bytes(b"oa0\n")
    (repo / "other-b.txt").write_bytes(b"ob0\n")
    (repo / "del-me.txt").write_bytes(b"delete me\n")
    (repo / "rename-old.txt").write_bytes(b"rename me\n")
    _git(repo, env, "add", "-A")
    initial = _commit(repo, env, message="temp index base")
    assert initial.returncode == 0, initial.stderr
    head0 = _head(repo, env)

    # * git commit --only hashes its temporary index (GIT_INDEX_FILE), not the unmodified main index.
    (repo / "only-a.txt").write_bytes(b"oa1\n")
    _write_report(repo, env)
    only_ok = _git(
        repo, env, "commit", "--only", "-m", "only a", "--", "only-a.txt", check=False
    )
    assert only_ok.returncode == 0, only_ok.stderr
    head1 = _head(repo, env)
    assert head1 != head0
    assert _git(repo, env, "show", "HEAD:only-a.txt").stdout == "oa1\n"
    assert _git(repo, env, "show", "HEAD:other-b.txt").stdout == "ob0\n"
    assert _git(repo, env, "status", "--porcelain").stdout == ""

    # * When another tracked file also changed in the worktree, the --only temp index differs from worktree.
    (repo / "only-a.txt").write_bytes(b"oa2\n")
    (repo / "other-b.txt").write_bytes(b"ob dirty\n")
    _write_report(repo, env)
    only_bad = _git(
        repo,
        env,
        "commit",
        "--only",
        "-m",
        "only a partial",
        "--",
        "only-a.txt",
        check=False,
    )
    assert only_bad.returncode != 0
    assert _head(repo, env) == head1
    _git(repo, env, "reset", "--hard", "HEAD")

    _git(repo, env, "rm", "-q", "del-me.txt")
    _git(repo, env, "mv", "rename-old.txt", "rename-new.txt")
    _write_report(repo, env)
    renamed = _commit(repo, env, message="staged deletion and rename")
    assert renamed.returncode == 0, renamed.stderr
    names = _git(repo, env, "ls-tree", "-r", "--name-only", "HEAD").stdout.splitlines()
    assert "rename-new.txt" in names
    assert "rename-old.txt" not in names and "del-me.txt" not in names


@requires_git
def test_pre_commit_lf_enforcement_scoped_and_not_masked_by_drift(tmp_path):
    repo, env = _new_repo(tmp_path)
    # * -text keeps staged bytes verbatim so index eol deterministically reflects the bytes we write.
    (repo / ".gitattributes").write_bytes(
        b"*.sh -text\n.githooks/* -text\n*.py -text\n"
    )
    _git(repo, env, "add", "-A")
    initial = _commit(repo, env, message="eol base")
    assert initial.returncode == 0, initial.stderr
    assert _eol(repo, env, HOOK_REL).startswith("i/lf ")

    # * Control: a non-script file with CRLF in the index is allowed with a matching report.
    plain_py = repo / "plain.py"
    plain_py.write_bytes(b"x = 1\r\ny = 2\r\n")
    _git(repo, env, "add", "plain.py")
    assert _eol(repo, env, "plain.py").startswith("i/crlf ")
    _write_report(repo, env)
    py_ok = _commit(repo, env, message="crlf non-script allowed")
    assert py_ok.returncode == 0, py_ok.stderr
    head_after_py = _head(repo, env)
    tree_after_py = _head_tree(repo, env)

    # * CRLF inside *.sh must fail even though report, HEAD and both fingerprints match.
    script = repo / "run.sh"
    script.write_bytes(b"#!/bin/sh\r\necho crlf\r\n")
    _git(repo, env, "add", "run.sh")
    assert _eol(repo, env, "run.sh").startswith("i/crlf ")
    _write_report(repo, env)
    crlf_sh = _commit(repo, env)
    assert crlf_sh.returncode != 0
    assert "run.sh" in crlf_sh.stderr, crlf_sh.stderr
    assert not any(code in crlf_sh.stderr for code in STABLE_BLOCK_CODES), (
        crlf_sh.stderr
    )
    assert _head(repo, env) == head_after_py and _head_tree(repo, env) == tree_after_py

    # * Mixed endings are not LF-only either.
    script.write_bytes(b"#!/bin/sh\necho mixed\r\n")
    _git(repo, env, "add", "run.sh")
    assert _eol(repo, env, "run.sh").startswith("i/mixed ")
    _write_report(repo, env)
    mixed_sh = _commit(repo, env)
    assert mixed_sh.returncode != 0
    assert "run.sh" in mixed_sh.stderr, mixed_sh.stderr
    assert not any(code in mixed_sh.stderr for code in STABLE_BLOCK_CODES), (
        mixed_sh.stderr
    )
    assert _head(repo, env) == head_after_py

    # * Reset run.sh to LF and keep the executable hook LF so only the non-executed probe has CRLF.
    script.write_bytes(b"#!/bin/sh\necho clean\n")
    _git(repo, env, "add", "run.sh")
    assert _eol(repo, env, "run.sh").startswith("i/lf ")
    assert _eol(repo, env, HOOK_REL).startswith("i/lf ")

    probe_rel = ".githooks/some-probe"
    (repo / probe_rel).write_bytes(b"probe with crlf\r\n")
    _git(repo, env, "add", "--", probe_rel)
    assert _eol(repo, env, probe_rel).startswith("i/crlf ")
    _write_report(repo, env)
    hook_crlf = _commit(repo, env)
    assert hook_crlf.returncode != 0
    assert probe_rel in hook_crlf.stderr, hook_crlf.stderr
    assert not any(code in hook_crlf.stderr for code in STABLE_BLOCK_CODES), (
        hook_crlf.stderr
    )
    assert _head(repo, env) == head_after_py and _head_tree(repo, env) == tree_after_py

    _git(repo, env, "rm", "-q", "-f", "--", probe_rel)
    script.write_bytes(b"#!/bin/sh\necho lf\n")
    _git(repo, env, "add", "run.sh")
    assert _eol(repo, env, HOOK_REL).startswith("i/lf ")
    assert _eol(repo, env, "run.sh").startswith("i/lf ")
    _write_report(repo, env)
    lf_ok = _commit(repo, env, message="lf scripts commit")
    assert lf_ok.returncode == 0, lf_ok.stderr
    assert _head(repo, env) != head_after_py


@requires_git
def test_pre_commit_subdirectory_and_shared_hooks_path_resolve_repo_root(tmp_path):
    # * Hook lives in a shared directory outside the repository; guard and report belong to the worktree.
    repo, env = _new_repo(tmp_path, "repo dir", hook_rel="", hooks_path=None)
    subdir = repo / "subdir"
    subdir.mkdir()
    (subdir / "tracked-sub.txt").write_bytes(b"sub\n")
    shared_hooks = tmp_path / "shared hooks dir"
    shared_hooks.mkdir()
    shared_hook = shared_hooks / "pre-commit"
    shared_hook.write_bytes((ROOT / HOOK_REL).read_bytes())
    shared_hook.chmod(0o755)
    _git(repo, env, "config", "core.hooksPath", shared_hooks.as_posix())

    _git(repo, env, "add", "-A")
    initial = _commit(repo, env, message="initial via shared hooks path")
    assert initial.returncode == 0, initial.stderr
    _write_report(repo, env)

    decoy = subdir / ".ci_cache/report.json"
    decoy.parent.mkdir(parents=True)
    decoy.write_text('{"ci": {"passed": false}}', encoding="utf-8")

    head_before = _head(repo, env)
    from_sub = _git(
        repo,
        env,
        "commit",
        "--allow-empty",
        "-m",
        "from subdir",
        cwd=subdir,
        check=False,
    )
    assert from_sub.returncode == 0, from_sub.stderr
    assert _head(repo, env) != head_before
    assert decoy.is_file()

    _write_report(repo, env)
    second_sub = _git(
        repo,
        env,
        "commit",
        "--allow-empty",
        "-m",
        "second from subdir",
        cwd=subdir,
        check=False,
    )
    assert second_sub.returncode == 0, second_sub.stderr

    _write_report(repo, env)
    head_mid = _head(repo, env)
    (repo / "tracked.txt").write_bytes(b"top-level drift\n")
    from_sub_drift = _git(
        repo,
        env,
        "commit",
        "--allow-empty",
        "-m",
        "subdir sees top drift",
        cwd=subdir,
        check=False,
    )
    assert from_sub_drift.returncode != 0
    assert _head(repo, env) == head_mid


@requires_git
def test_pre_commit_hook_python_fallback_uses_real_interpreter_without_venv_stub(
    tmp_path,
):
    # * Default .git/hooks/pre-commit discovery, no core.hooksPath and no venv interpreter inside the repo.
    repo, env = _new_repo(
        tmp_path, "fallback repo é", hook_rel=".git/hooks/pre-commit", hooks_path=None
    )
    assert not (repo / ".ci_cache/venv313").exists() and not (repo / ".venv").exists()
    if os.name == "nt":
        found_python = shutil.which("python", path=env["PATH"])
        assert (
            found_python
            and Path(found_python).resolve().parent
            == Path(sys.executable).resolve().parent
        )
    else:
        # * POSIX systems may ship only `python3`; the hook must fall back without `python` on PATH.
        python3_only = tmp_path / "python3-only-bin"
        python3_only.mkdir()
        (python3_only / "python3").symlink_to(Path(sys.executable).resolve())
        (python3_only / "git").symlink_to(Path(GIT or "git").resolve())
        dirname_bin = shutil.which("dirname")
        assert dirname_bin is not None
        (python3_only / "dirname").symlink_to(Path(dirname_bin).resolve())
        kept_dirs = [
            entry
            for entry in env.get("PATH", "").split(os.pathsep)
            if entry and not (Path(entry) / "python").exists()
        ]
        env["PATH"] = os.pathsep.join([str(python3_only), *kept_dirs])
        assert shutil.which("python", path=env["PATH"]) is None
        found_python3 = shutil.which("python3", path=env["PATH"])
        assert (
            found_python3
            and Path(found_python3).resolve() == Path(sys.executable).resolve()
        )

    _git(repo, env, "add", "-A")
    initial = _commit(repo, env, message="fallback base")
    assert initial.returncode == 0, initial.stderr
    head0 = _head(repo, env)

    # * A broken/stub fallback that returns 0 without running the guard would wrongly pass this commit.
    _write_report(repo, env, passed=False)
    blocked = _commit(repo, env, "--allow-empty", message="red report via fallback")
    assert blocked.returncode != 0
    assert _head(repo, env) == head0

    _write_report(repo, env, passed=True)
    allowed = _commit(repo, env, "--allow-empty", message="valid report via fallback")
    assert allowed.returncode == 0, allowed.stderr
    assert _head(repo, env) != head0


@requires_git
def test_pre_commit_clean_filter_normalization_no_false_drift(tmp_path):
    repo, env = _new_repo(tmp_path)
    (repo / ".gitattributes").write_bytes(b"*.cfg text eol=lf\n")
    cfg = repo / "settings.cfg"
    cfg.write_bytes(b"key = value\n")
    _git(repo, env, "add", "-A")
    initial = _commit(repo, env, message="clean filter base")
    assert initial.returncode == 0, initial.stderr

    # * Working file has CRLF while the index blob is LF; clean normalization must keep fingerprints equal.
    cfg.write_bytes(b"key = value\r\n")
    eol = _git(repo, env, "ls-files", "--eol", "--", "settings.cfg").stdout
    assert eol.startswith("i/lf ") and "w/crlf" in eol
    _write_report(repo, env)
    clean = _commit(repo, env, "--allow-empty", message="crlf worktree normalized")
    assert clean.returncode == 0, clean.stderr
