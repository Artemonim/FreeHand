"""Project identity, trust and context-file discovery for sessions.

The freehand.session facade keeps the historical names as aliases and owns the environment block that
formats the current clock. This module owns Git-backed project keys, worktree trust inheritance and
AGENTS.md/SKILL.md discovery.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Iterator

from freehand.runtime import auth, shellenv
from freehand.sessions import settings as _settings

PROJECT_FILES = ("AGENTS.md", "CLAUDE.md")     # * per directory, the first that exists
# * Git run by Freehand itself in a folder nobody has looked at yet: a repository's own .git/config can name a command
# * (core.fsmonitor) that `git ls-files` or `git status` would run, so opening a folder would run code from it.
GIT = ("git", "-c", "core.fsmonitor=false")


def _project_git(cwd: Path, *args: str) -> bytes:
    # * An inherited GIT_DIR or GIT_WORK_TREE must not redirect a trust lookup to another repository.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    return subprocess.run(shellenv.git_command(*GIT[1:], *args), cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=5, check=True).stdout


def _decode_git_path(raw: bytes) -> str:
    return raw.decode("utf-8") if os.name == "nt" else os.fsdecode(raw)


def _rev_parse_path(cwd: Path, option: str) -> Path:
    # * A POSIX path can contain line breaks and end in a carriage return or spaces.
    raw = _project_git(cwd, "rev-parse", option)
    if not raw.endswith(b"\n") or b"\x00" in raw:
        raise ValueError("invalid rev-parse output")
    raw = raw[:-1]
    if os.name == "nt":
        raw = raw.removesuffix(b"\r")
    path = _decode_git_path(raw)
    if not path:
        raise ValueError("empty rev-parse path")
    return Path(path)


def git_root(cwd: Path) -> Path | None:
    try:
        return _rev_parse_path(cwd, "--show-toplevel")
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _validated_git_root(cwd: Path) -> Path | None:
    try:
        resolved_cwd = cwd.resolve(strict=True)
        root = _rev_parse_path(resolved_cwd, "--show-toplevel")
        if not root.is_absolute():
            return None
        resolved_root = root.resolve(strict=True)
        if not resolved_cwd.is_relative_to(resolved_root):
            return None
        if resolved_root != resolved_cwd:
            # * A nested repository can point core.worktree at an ancestor with a different Git directory.
            cwd_git_dir = (resolved_cwd / _rev_parse_path(resolved_cwd, "--git-dir")).resolve(strict=True)
            root_git_dir = (resolved_root / _rev_parse_path(resolved_root, "--git-dir")).resolve(strict=True)
            if cwd_git_dir != root_git_dir:
                return None
        return root
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return None


def project_key(cwd: Path) -> str:
    """What a trust decision is recorded for: the repository a folder is in, or the folder itself."""
    resolved = cwd.resolve()
    return str(_validated_git_root(resolved) or resolved)


def _worktree_identity(root: Path) -> tuple[Path, Path, Path]:
    top = _rev_parse_path(root, "--show-toplevel")
    private = _rev_parse_path(root, "--git-dir")
    common = _rev_parse_path(root, "--git-common-dir")
    if not top.is_absolute() or top.resolve(strict=True) != root:
        raise ValueError("inconsistent worktree root")
    return top, (root / private).resolve(strict=True), (root / common).resolve(strict=True)


def _main_project_key(root: Path) -> str | None:
    """Only a live linked worktree registered alongside its main worktree can inherit trust."""
    try:
        root = root.resolve(strict=True)
        _, private, common = _worktree_identity(root)
        if private == common:
            return None
        raw = _project_git(root, "worktree", "list", "--porcelain", "-z")
        if not raw.endswith(b"\0\0"):
            return None
        # * The first record identifies the main worktree. Never promote a later record if it is stale.
        records: dict[Path, bool] = {}
        for block in raw[:-2].split(b"\0\0"):
            fields = block.split(b"\0")
            if not fields[0].startswith(b"worktree "):
                return None
            keys = [field.partition(b" ")[0] for field in fields]
            path = Path(_decode_git_path(fields[0][len(b"worktree "):]))
            if (not path.is_absolute() or len(set(keys)) != len(keys)
                    or not (b"HEAD" in keys or b"bare" in keys)):
                return None
            registered = path.resolve()
            if registered in records:
                return None
            records[registered] = b"bare" not in keys and b"prunable" not in keys
        main = next(iter(records))
        if main == root or not records[main] or not records.get(root) or not main.is_dir():
            return None
        top, main_private, main_common = _worktree_identity(main)
        if main_private != common or main_common != common:
            return None
        # * Use the verified --show-toplevel spelling, as project_key does, without a second Git lookup.
        return str(top)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return None


def trust(cwd: Path) -> bool | None:
    """True or False once the person has said whether they trust this folder (`projects` in config.json), else None."""
    projects = _settings.load_settings().get("projects")
    if not isinstance(projects, dict) or not projects:
        return None
    cwd = cwd.resolve()
    root = _validated_git_root(cwd)
    key = str(root or cwd)
    if key not in projects:
        if root is None:
            return None
        key = _main_project_key(root)
        if key is None:
            return None
    # * A malformed local decision also blocks inheritance.
    level = projects.get(key)
    return {"trusted": True, "untrusted": False}.get(level) if isinstance(level, str) else None


def project_files(cwd: Path) -> list[Path]:
    """AGENTS.md (or CLAUDE.md) from the repository root down to cwd, outermost first."""
    cwd = cwd.resolve()
    root = git_root(cwd) or cwd
    dirs = [cwd] + [p for p in cwd.parents if root == p or root in p.parents]
    found = []
    for d in reversed(dirs):
        for name in PROJECT_FILES:
            if (d / name).is_file():
                found.append(d / name)
                break
    return found


def user_file() -> Path | None:
    """The person's own instructions for every session: AGENTS.md in $FREEHAND_HOME."""
    f = auth.home() / "AGENTS.md"
    return f if f.is_file() else None


def front_matter(text: str | Iterator[str]) -> dict[str, str]:
    """The `key: value` lines between the two `---` lines that open a SKILL.md; a value may be quoted, or run over
    indented lines after `>` or `|`. Nothing else of YAML is read: a skill needs its name and description only."""
    lines = iter(text.splitlines()) if isinstance(text, str) else text
    if next(lines, "").strip() != "---":
        return {}
    out: dict[str, str] = {}
    key = None
    for line in lines:
        if line.rstrip() == "---":
            break
        if key and line[:1] in (" ", "\t"):
            out[key] = (out[key] + " " + line.strip()).strip()
            continue
        name, sep, value = line.partition(":")
        if not sep or not name.strip() or name.lstrip().startswith("#"):
            continue
        key, value = name.strip(), value.strip()
        if value in (">", "|", ">-", "|-"):
            value = ""
        elif len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
            value = value[1:-1]
        out[key] = value
    return out


def skill_dirs(cwd: Path, project: bool = True) -> list[Path]:
    """Where skills are looked for: the person's own, then (in a folder they trust) the repository's and cwd's."""
    dirs = [Path.home() / ".agents" / "skills", auth.home().absolute() / "skills"]
    if project:
        cwd = cwd.resolve()
        for base in dict.fromkeys([git_root(cwd) or cwd, cwd]):
            dirs += [base / ".agents" / "skills", base / ".freehand" / "skills"]
    return dirs


def skills(cwd: Path, project: bool = True) -> list[dict[str, str]]:
    """Skills as the Agent Skills format has them: a directory with a SKILL.md that opens with a name and a
    description. One entry per name; a later directory (the project's) replaces an earlier one (the person's)."""
    found: dict[str, dict[str, str]] = {}
    for root in skill_dirs(cwd, project):
        for f in sorted(root.glob("*/SKILL.md")) if root.is_dir() else []:
            try:
                with f.open(encoding="utf-8-sig", errors="replace") as source:
                    meta = front_matter(source)
            except OSError:
                continue
            name = meta.get("name") or f.parent.name
            found[name] = {"name": name, "description": " ".join((meta.get("description") or "").split())[:500],
                           "path": str(f), "model_invocation": _model_invocation(meta.get("disable-model-invocation"))}
    return list(found.values())


def _model_invocation(value: str | None) -> bool:
    """Whether a skill may be offered to the model. `disable-model-invocation: true` (or yes) in a SKILL.md's
    frontmatter keeps it out of the model's context while leaving it available to the person as a slash command."""
    return (value or "").strip().lower() not in ("true", "yes", "1")
