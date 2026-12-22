"""Trusted context discovery and digesting shared by initial prompts and later deliveries."""
from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

if __package__:
    from . import auth
else:
    import auth


PROJECT_FILES = ("AGENTS.md", "CLAUDE.md")
SKILLS_HEADER = "Available skills. Explicit invocations include the full instructions in the request."
CLOSING = re.compile(r"</(?=(?:context_update|context|skills|user_instructions|project_instructions|invoked_skill)\b)",
                     re.IGNORECASE)


def escape(text: str) -> str:
    """Keep a quoted example in a file from terminating the surrounding instructions."""
    return CLOSING.sub("&lt;/", text)


def digest(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def _root(cwd: Path) -> Path:
    if __package__ == "freehand.runtime":
        from freehand.sessions.context import git_root

        return git_root(cwd) or cwd
    return cwd


def _regular(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.stat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def project_files(cwd: Path, *, root: Path | None = None, checked: list[str] | None = None) -> list[Path]:
    """AGENTS.md (or CLAUDE.md) from the repository root down to cwd, outermost first."""
    cwd = cwd.resolve()
    root = root or _root(cwd)
    dirs = [cwd] + [p for p in cwd.parents if root == p or root in p.parents]
    found = []
    for d in reversed(dirs):
        for name in PROJECT_FILES:
            if checked is not None:
                checked.append(str(d / name))
            if _regular(d / name):
                found.append(d / name)
                break
    return found


def user_file() -> Path | None:
    """The person's own instructions for every session: AGENTS.md in $FREEHAND_HOME."""
    f = auth.home_path() / "AGENTS.md"
    return f if _regular(f) else None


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


def without_front_matter(text: str) -> str:
    lines = text.splitlines(keepends=True)
    if lines and lines[0].strip() == "---":
        for i, line in enumerate(lines[1:], 1):
            if line.rstrip() == "---":
                return "".join(lines[i + 1:])
    return text


def skill_instructions(markdown: str) -> str:
    """Explicit invocations and their later corrections share one model-visible projection."""
    description = front_matter(markdown).get("description", "")
    return f"Description: {description}\nInstructions:\n{without_front_matter(markdown)}"


def skill_digest(instructions: str) -> str:
    description, marker, body = instructions.partition("\nInstructions:\n")
    return digest(description + marker + body.strip())


def skill_dirs(cwd: Path, project: bool = True, *, root: Path | None = None) -> list[Path]:
    """Where skills are looked for: the person's own, then the trusted repository's and cwd's."""
    dirs = [Path.home() / ".agents" / "skills", auth.home_path().absolute() / "skills"]
    if project:
        cwd = cwd.resolve()
        for base in dict.fromkeys([root or _root(cwd), cwd]):
            dirs += [base / ".agents" / "skills", base / ".freehand" / "skills"]
    return dirs


def _model_invocation(value: str | None) -> bool:
    """Whether a skill may be offered to the model. `disable-model-invocation: true` (or yes) in a SKILL.md's
    frontmatter keeps it out of the model's context while leaving it available to the person as a slash command."""
    return (value or "").strip().lower() not in ("true", "yes", "1")


def _skill(path: Path, meta: dict[str, str]) -> dict[str, Any]:
    return {"name": meta.get("name") or path.parent.name,
            "description": " ".join((meta.get("description") or "").split())[:500],
            "path": str(path), "model_invocation": _model_invocation(meta.get("disable-model-invocation"))}


def _row(skill: dict[str, Any]) -> str:
    return f"- {skill['name']}: {skill['description']} ({skill['path']})"


def _register(files: dict[str, dict[str, str]], skill: dict[str, Any]) -> None:
    # * A hidden skill still shadows a lower-priority definition of the same name.
    path = skill["path"]
    files["names"][path] = digest(skill["name"])
    if skill["model_invocation"]:
        # * A Path key already compares the filename according to the host's case rules.
        files["catalog"][path] = digest(f"- {skill['name']}: {skill['description']}")
    else:
        files["catalog"].pop(path, None)


def after_write(files: dict[str, dict[str, str]], path: Path, markdown: str) -> dict[str, dict[str, str]]:
    """Overlay only bytes the tool committed. Directory trust and precedence are resolved at delivery."""
    if "names" not in files:
        return files
    result = {**files, "names": dict(files["names"]), "catalog": dict(files["catalog"])}
    recorded = next((Path(p) for p in files["names"] if Path(p) == path), path)
    _register(result, _skill(recorded, front_matter(markdown)))
    return result


def skills(cwd: Path, project: bool = True, *, root: Path | None = None, snapshot: Snapshot | None = None,
           watch: set[str] | None = None, strict: bool = False) -> list[dict[str, Any]]:
    """A later directory replaces an earlier name. Only read bodies for previously invoked or edited files."""
    found = {}
    directories = skill_dirs(cwd, project, root=root)
    if snapshot is not None:
        snapshot.directories = directories
    for directory in directories:
        try:
            paths = sorted(directory.iterdir())
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            if strict:
                raise
            continue
        for folder in paths:
            f = folder / "SKILL.md"
            try:
                if not _regular(f):
                    continue
                with f.open(encoding="utf-8-sig", errors="replace") as source:
                    if snapshot is not None and watch and (str(f) in watch or os.path.normcase(f) in watch):
                        snapshot.bodies[str(f)] = source.read()
                        meta = front_matter(snapshot.bodies[str(f)])
                    else:
                        meta = front_matter(source)
            except OSError:
                if strict:
                    raise
                continue
            skill = _skill(f, meta)
            found[skill["name"]] = skill
            if snapshot is not None:
                _register(snapshot.candidates, skill)
    return list(found.values())


@dataclass
class Snapshot:
    """One read supplies the actual prompt and the corresponding local digests."""

    instructions: dict[str, str] = field(default_factory=dict)
    catalog: dict[str, str] = field(default_factory=dict)
    candidates: dict[str, dict[str, str]] = field(default_factory=lambda: {"names": {}, "catalog": {}})
    directories: list[Path] = field(default_factory=list)
    bodies: dict[str, str] = field(default_factory=dict)
    checked: list[str] = field(default_factory=list)
    personal: str | None = None

    def baseline(self) -> dict[str, dict[str, str]]:
        return {"instructions": {p: digest(text) for p, text in self.instructions.items()}, **self.candidates}

    def expected_catalog(self, files: dict[str, dict[str, str]]) -> dict[Path, str]:
        """Apply the same directory and folder order to saved candidates, including the agent's own edits."""
        if "names" not in files:
            return {Path(p): value for p, value in files["catalog"].items()}
        order = {directory: i for i, directory in enumerate(self.directories)}
        ranked = []
        for p, name in files["names"].items():
            path = Path(p)
            if path.parent.parent in order and path == path.parent / "SKILL.md":
                ranked.append((order[path.parent.parent], path, name))
        ranked.sort()
        winners = {name: path for _, path, name in ranked}
        return {p: files["catalog"][str(p)] for p in winners.values() if str(p) in files["catalog"]}

    def listing(self) -> str:
        return "<skills>\n" + SKILLS_HEADER + "\n" + escape("\n".join(self.catalog.values())) + "\n</skills>"

    def render(self, environment: str, max_chars: int = 40000) -> str:
        parts = [f"<environment>\n{environment}\n</environment>"]
        for path, text in self.instructions.items():
            tag = "user_instructions" if path == self.personal else "project_instructions"
            if len(text) > max_chars:
                text = text[:max_chars] + f"\n…[truncated; full file: {path}]"
            parts.append(f'<{tag} path="{escape(path)}">\n{escape(text.strip())}\n</{tag}>')
        if self.catalog:
            parts.append(self.listing())
        return "<context>\n" + "\n".join(parts) + "\n</context>\n\n"


def read(cwd: Path, project: bool, *, watch: set[str] | None = None, strict: bool = True) -> Snapshot:
    """Discover files afresh. Persisted paths select bodies from trusted discovery, never arbitrary disk reads."""
    cwd = cwd.resolve()
    root = _root(cwd) if project else None
    mine = user_file()
    snapshot = Snapshot(personal=str(mine) if mine else None)
    snapshot.checked.append(str(auth.home_path() / "AGENTS.md"))
    paths = ([mine] if mine else []) + (project_files(cwd, root=root, checked=snapshot.checked) if project else [])
    snapshot.instructions = {str(p): p.read_text(encoding="utf-8", errors="replace") for p in paths}
    listed = skills(cwd, project, root=root, snapshot=snapshot, watch=watch, strict=strict)
    snapshot.catalog = {s["path"]: _row(s) for s in listed if s["model_invocation"]}
    return snapshot
