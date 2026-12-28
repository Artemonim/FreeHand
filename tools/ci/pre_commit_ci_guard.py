"""Require a successful local CI run covering both the worktree and commit index."""

from __future__ import annotations

import argparse
from collections.abc import Iterable
import configparser
import hashlib
import json
from pathlib import Path
import subprocess
import sys


NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
RUN_CI = r"Run .\ci.ps1 -Fast -SkipLaunch and retry."
GIT_ESCAPES = {code: f"\\{code:03o}" for code in (*range(32), 127)}
GIT_ESCAPES.update(
    str.maketrans(
        {
            "\\": r"\\",
            '"': r"\"",
            "\a": r"\a",
            "\b": r"\b",
            "\f": r"\f",
            "\n": r"\n",
            "\r": r"\r",
            "\t": r"\t",
            "\v": r"\v",
        }
    )
)


def git(
    repo_root: Path, *args: str, data: str = "", allow_missing: bool = False
) -> str:
    """Keep Git's index environment, including the temporary index of commit --only."""
    result = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-C",
            str(repo_root),
            "-c",
            "core.quotepath=false",
            *args,
        ],
        input=data.encode("utf-8", "surrogateescape"),
        capture_output=True,
        creationflags=NO_WINDOW,
    )
    if allow_missing and result.returncode == 1:
        return ""
    result.check_returncode()
    return result.stdout.decode("utf-8", "surrogateescape")


def submodules(repo_root: Path) -> set[Path]:
    """Read path entries only. A submodule's contents belong to a different repository."""
    modules = repo_root / ".gitmodules"
    if not modules.is_file():
        return set()
    parser = configparser.RawConfigParser(
        strict=False, inline_comment_prefixes=("#", ";")
    )
    parser.read_string(modules.read_text(encoding="utf-8-sig"))
    result = set()
    for section in parser.sections():
        value = parser.get(section, "path", fallback="")
        if value:
            result.add(Path(json.loads(value) if value.startswith('"') else value))
    return result


def exclusions(repo_root: Path) -> set[Path]:
    """Keep the CI inventory and both fingerprints on the same path scope."""
    return submodules(repo_root) | {
        Path(".ci_cache"),
        Path(".enforcer"),
        Path(".gitmodules"),
        Path(".ci.local.json"),
    }


def included(path: Path, excluded: set[Path]) -> bool:
    return path not in excluded and excluded.isdisjoint(path.parents)


def working_tree_files(repo_root: Path) -> list[str]:
    """Include untracked inputs and omit tracked deletions."""
    excluded = exclusions(repo_root)
    raw = git(repo_root, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
    paths = {Path(name) for name in raw.split("\0") if name}
    return sorted(
        path.as_posix()
        for path in paths
        if included(path, excluded) and (repo_root / path).is_file()
    )


def hash_entries(entries: Iterable[tuple[str, str]]) -> str:
    """Hash path-sorted Git blob identities independently of the enumeration order."""
    digest = hashlib.sha256()
    for path, oid in sorted(entries):
        digest.update(f"{oid}\t{path}\n".encode("utf-8", "surrogateescape"))
    return digest.hexdigest()


def quote_git_path(path: str) -> str:
    """Quote one Git input line without changing UTF-8 or surrogate-escaped bytes."""
    return f'"{path.translate(GIT_ESCAPES)}"'


def compute_working_tree_fingerprint(repo_root: Path) -> str:
    """Apply Git's clean filters so checkout line endings match the commit blobs."""
    paths = working_tree_files(repo_root)
    if not paths:
        return hash_entries([])
    data = "".join(quote_git_path(path) + "\n" for path in paths)
    oids = git(repo_root, "hash-object", "--stdin-paths", data=data).splitlines()
    return hash_entries(zip(paths, oids, strict=True))


def compute_index_fingerprint(repo_root: Path) -> str:
    """Reject unresolved stages and hash the exact blobs Git is about to commit."""
    excluded = exclusions(repo_root)
    # * Only intent-to-add paths appear as unstaged additions, even for empty blobs.
    additions = git(
        repo_root,
        "diff",
        "--ita-invisible-in-index",
        "--no-renames",
        "--name-only",
        "-z",
        "--diff-filter=A",
        "--",
    )
    intent_to_add = set(additions.split("\0"))
    entries = []
    for record in git(repo_root, "ls-files", "-z", "--stage").split("\0"):
        if not record:
            continue
        metadata, name = record.split("\t", 1)
        mode, oid, stage = metadata.split()
        if stage != "0":
            raise ValueError(
                f"Resolve the index conflict in {name!r} before committing."
            )
        if (
            name not in intent_to_add
            and mode != "160000"
            and included(Path(name), excluded)
        ):
            entries.append((name, oid))
    return hash_entries(entries)


def check_commit(repo_root: Path) -> None:
    """Allow the initial commit, then require a matching passing report."""
    head = git(
        repo_root, "rev-parse", "--verify", "--quiet", "HEAD", allow_missing=True
    )
    if not head:
        git(repo_root, "symbolic-ref", "HEAD")
        return

    records = git(repo_root, "ls-files", "--eol", "-z", "--", ".githooks", "*.sh")
    for record in records.split("\0"):
        if record.startswith(("i/crlf ", "i/mixed ")):
            name = record.split("\t", 1)[1]
            raise ValueError(f"Stage {name!r} with LF line endings before committing.")

    report = repo_root / ".ci_cache/report.json"
    try:
        payload = json.loads(report.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"Cannot read a valid .ci_cache/report.json. {RUN_CI}"
        ) from exc
    ci = payload.get("ci") if isinstance(payload, dict) else None
    if not isinstance(ci, dict):
        raise ValueError(f"Missing ci object in .ci_cache/report.json. {RUN_CI}")
    if ci.get("passed") is not True:
        raise ValueError(f"ci_failed: Local CI did not pass. {RUN_CI}")
    if ci.get("head") != head.strip():
        raise ValueError(f"stale_head: CI checked a different HEAD. {RUN_CI}")
    tested = ci.get("tested_content_fingerprint")
    if not isinstance(tested, str) or not tested.strip():
        raise ValueError(
            f"missing_fingerprint: CI did not record the tested files. {RUN_CI}"
        )
    if compute_working_tree_fingerprint(repo_root) != tested:
        raise ValueError(f"content_drift: Files changed since CI started. {RUN_CI}")
    if compute_index_fingerprint(repo_root) != tested:
        raise ValueError(
            "partial_staging: The index differs from the tested files. "
            "Review unstaged edits, deletions and untracked files before staging."
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo-root", type=Path, default=Path("."), help="Worktree root"
    )
    parser.add_argument(
        "--emit-fingerprint",
        action="store_true",
        help="Print the working-tree fingerprint and exit",
    )
    args = parser.parse_args()
    try:
        if args.emit_fingerprint:
            print(compute_working_tree_fingerprint(args.repo_root))
        else:
            check_commit(args.repo_root)
    except (
        OSError,
        ValueError,
        configparser.Error,
        subprocess.CalledProcessError,
    ) as exc:
        print(f"Commit blocked. {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
