"""Slash commands that are messages: the person's own (a Markdown file each), the skills by name, and two that come
with Freehand (/init, /review). Typed as `/name more words`, they send their text to the model, with the words put
in at `$ARGUMENTS` (or after it). They decide nothing for the model: they are what the person would type, kept.

Where they are looked for, a later one replacing an earlier one of the same name:
  ~/.freehand/commands/NAME.md                     the person's own
  <repository>/.freehand/commands/NAME.md          the project's, in a folder the person trusts (as its skills)
A file may open with `---` lines holding `description: ...`, shown in the `/` menu."""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from freehand import session
from freehand.runtime import auth, context_files

NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
SKILL_START = r"""(?:^|(?<=[\s([{'“‘«"]))/"""
SKILL_CALL_BODY = rf"(?P<call>(?ai:{NAME.pattern}))(?![\w/\\-]|\.[\w/\\-]|:[/\\])"
SKILL_CALL = re.compile(SKILL_START + SKILL_CALL_BODY)
SKILL_HEADER = re.compile(rf'<invoked_skill name="(?P<name>{NAME.pattern})" chars="(?P<chars>[0-9]{{1,10}})">\n'
                          r'(?=Path: )')
SKILL_END = "\n</invoked_skill>\n\n"
SKILL_FENCE = r"(?m:^ {0,3}(?P<fence>`{3,}|~{3,})(?P<info>.*)$)"
SKILL_TOKEN = re.compile("|".join((SKILL_HEADER.pattern, SKILL_CALL.pattern, SKILL_FENCE)))
# * A template can put an argument next to "=". Only validation of existing blocks accepts that boundary.
SKILL_TOKEN_LOOSE = re.compile("|".join((SKILL_HEADER.pattern, r"(?<![\w/\\.-])/" + SKILL_CALL_BODY, SKILL_FENCE)))
# * Preserve literal uses of built-in slash commands in scripts, even when a project defines a matching skill.
HEADLESS_RESERVED = ("diff", "undo", "copy", "fork", "context", "thinking", "export", "new", "resume", "rename",
                     "status", "quit", "model", "effort", "usage", "login", "logout", "mcp", "skills", "theme",
                     "vim", "mouse", "help")
BUILTIN = {
    "init": ("write an AGENTS.md for this repository",
             "Look through this repository and write an AGENTS.md at its root for coding agents that work here: "
             "how to set it up, build, lint and run the tests (the exact commands), how the code is laid out, and "
             "the conventions and rules that matter here. Keep it short and specific to this repository. If there "
             "is an AGENTS.md already, improve it rather than starting over.\n\n$ARGUMENTS"),
    "review": ("review the uncommitted changes",
               "Review my uncommitted changes (`git diff` and `git diff --staged`, and new files) as a careful "
               "reviewer would: bugs, missed cases, and anything that does not do what it seems to mean, most "
               "important first, each with the file and line. Do not change any file.\n\n$ARGUMENTS"),
}


def command_dirs(cwd: Path, project: bool = True) -> list[Path]:
    dirs = [auth.home() / "commands"]
    if project:
        cwd = cwd.resolve()
        for base in dict.fromkeys([session.git_root(cwd) or cwd, cwd]):
            dirs.append(base / ".freehand" / "commands")
    return dirs


def available(cwd: Path, project: bool = True, taken: Any = ()) -> list[dict[str, str]]:
    """Each command: name (without the /), description, kind ("builtin", "file" or "skill") and, for a file or a
    skill, its path. Names in *taken* (Freehand's own commands) are left out: those keep their meaning."""
    found: dict[str, dict[str, str]] = {}
    for name, (about, _) in BUILTIN.items():
        found[name] = {"name": name, "description": about, "kind": "builtin", "path": ""}
    for skill in session.skills(cwd, project):
        name = skill["name"].lower()
        if NAME.fullmatch(name):
            found[name] = {"name": name, "description": skill["description"][:200] or "a skill",
                           "kind": "skill", "path": skill["path"]}
    for root in command_dirs(cwd, project):
        for f in sorted(root.glob("*.md")) if root.is_dir() else []:
            name = f.stem.lower()
            if not NAME.fullmatch(name):
                continue
            try:
                text = f.read_text(encoding="utf-8", errors="replace")[:20000]
            except OSError:
                continue
            about = session.front_matter(text).get("description") or _first_line(text)
            found[name] = {"name": name, "description": " ".join(about.split())[:200], "kind": "file",
                           "path": str(f)}
    gone = {str(t).lstrip("/") for t in taken}
    return sorted((c for c in found.values() if c["name"] not in gone), key=lambda c: c["name"])


def _skill_end(text: str, header: re.Match[str]) -> int:
    # * Markdown can itself contain example closing tags and slash commands.
    at = header.end() + int(header["chars"])
    return at + len(SKILL_END) if text.startswith(SKILL_END, at) else 0


def _skill_prefix(text: str, start: int = 0) -> list[tuple[str, int]]:
    blocks = []
    while match := SKILL_HEADER.match(text, start):
        end = _skill_end(text, match)
        if not end:
            break
        blocks.append((match["name"], end))
        start = end
    return blocks


def skill_prefix_end(text: str) -> int:
    """Protect complete leading instructions even when a command template transforms the request."""
    blocks = _skill_prefix(text)
    return blocks[-1][1] if blocks else 0


def skill_request_start(text: str, start: int = 0, *, mentions: str | None = None) -> int:
    """Match the longest leading sequence of blocks to distinct calls in request order."""
    blocks = _skill_prefix(text, start)
    if not blocks:
        return 0
    # * A pasted example can follow generated blocks but precede their calls in the request.
    calls = (_skill_names(text, blocks[-1][1], loose=True) if mentions is None
             else iter(dict.fromkeys(_skill_names(mentions))))
    offset = 0
    for name, end in blocks:
        if name not in calls:
            break
        offset = end
    return offset


def _skill_names(source: str, start: int = 0, *, loose: bool = False) -> Iterator[str]:
    """Skip fenced text, pasted instructions and one matching call per pasted block."""
    pending: Counter[str] = Counter()
    fence = ""
    tokens = SKILL_TOKEN_LOOSE if loose else SKILL_TOKEN
    # * Scan in source order so pasted instructions and fenced attachments cannot affect each other's boundaries.
    while token := tokens.search(source, start):
        start = token.end()
        if marker := token["fence"]:
            if not fence:
                fence = marker
            elif marker.startswith(fence) and not token["info"].strip():
                fence = ""
            continue
        if fence:
            continue
        if token["name"]:
            if end := _skill_end(source, token):
                start = end
                pending[token["name"]] += 1
            continue
        key = token["call"].lower()
        if pending[key]:
            pending[key] -= 1
        else:
            yield key


def expand(cwd: Path, text: str, project: bool = True, taken: Any = (), mentions: str | None = None, *,
           preamble: dict[str, Any] | None = None) -> str | None:
    """Expand a leading command and prepend skills mentioned by the user, excluding attached text."""
    if "/" not in text:
        return None
    parts = text.split(maxsplit=1)
    name = parts[0][1:].lower() if parts[0].startswith("/") else ""
    commands = {c["name"]: c for c in available(cwd, project, taken)}
    command = commands.get(name)
    result = None
    if command and command["kind"] != "skill":
        args = parts[1].strip() if len(parts) > 1 else ""
        if command["kind"] == "builtin":
            body = BUILTIN[name][1]
        else:
            try:
                source = Path(command["path"]).read_text(encoding="utf-8", errors="replace")
            except OSError:
                return None
            body = _without_front_matter(source)
        if "$ARGUMENTS" in body:
            body = body.replace("$ARGUMENTS", args)
        elif args:
            body = body.rstrip() + "\n\n" + args
        result = body.strip()

    source = mentions if mentions is not None else text
    blocks = []
    invoked = {}
    for key in dict.fromkeys(_skill_names(source)):
        skill = commands.get(key)
        if not skill or skill["kind"] != "skill":
            continue
        try:
            markdown = Path(skill["path"]).read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        instructions = context_files.skill_instructions(markdown)
        content = f'Path: {skill["path"]}\n{instructions}'
        blocks.append(f'<invoked_skill name="{key}" chars="{len(content)}">\n{content}\n</invoked_skill>')
        invoked[skill["path"]] = context_files.skill_digest(instructions)
    if not blocks:
        return result
    prefix = "\n\n".join(blocks) + "\n\n"
    if preamble is not None:
        preamble.update(skills=prefix, invoked=invoked)
    return prefix + (result if result is not None else text.strip())


def expand_headless(cwd: Path, text: str, trusted: bool, *, preamble: dict[str, Any] | None = None) -> str:
    """Apply the same command and skill rules on the first task and subsequent messages."""
    return expand(cwd, text, project=trusted, taken=HEADLESS_RESERVED, preamble=preamble) or text


_without_front_matter = context_files.without_front_matter


def _first_line(text: str) -> str:
    for line in _without_front_matter(text).splitlines():
        if line.strip():
            return line.strip().lstrip("#").strip()
    return ""
