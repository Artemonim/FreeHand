"""Optional UTF-8 file operations for the local and standalone runtimes."""
from __future__ import annotations

import codecs
import difflib
import re
import stat
from bisect import bisect_left
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Iterator

if __package__:
    from . import atomicfile, context_files
else:
    import atomicfile
    import context_files


DEFAULTS = {"enabled": True, "read_tools": True}
# * Display and export use NAMES to identify edits with a diff, not arbitrary file calls.
NAMES = ("write_file", "edit_file")
READ_NAMES = ("read_file", "grep", "glob")
ALL_NAMES = (*NAMES, *READ_NAMES)
MAX_PATTERN = 512
MAX_ROWS = 200
PROMPT_NOTE = ("\nPrefer write_file to create, overwrite or append to UTF-8 files instead of using shell scripts.\n"
               "Use edit_file for precise text replacements, with enough context to match uniquely.\n")


class FileToolError(ValueError):
    """A file operation rejection with a stable category independent of paths and message text."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def error_kind(exc: Exception) -> str:
    if isinstance(exc, FileToolError):
        return exc.kind
    if isinstance(exc, FileNotFoundError):
        return "not_found"
    if isinstance(exc, IsADirectoryError):
        return "not_regular_file"
    if isinstance(exc, InterruptedError):
        return "interrupted"
    if isinstance(exc, OSError):
        return "io_error"
    return "unknown"


def payload_sizes(name: str, args: Any) -> dict[str, int]:
    """Count supplied text even when only part of the proposed operation validates."""
    fields = args if isinstance(args, dict) else {}
    if name == "write_file":
        content = fields.get("content")
        return {"content_chars": len(content) if isinstance(content, str) else 0}
    edits = fields.get("edits")
    if not isinstance(edits, list):
        return {"edit_count": 0, "edits_chars": 0}
    chars = sum(len(edit[key]) for edit in edits if isinstance(edit, dict)
                for key in ("old_text", "new_text") if isinstance(edit.get(key), str))
    return {"edit_count": len(edits), "edits_chars": chars}


def settings(raw: Any) -> dict[str, bool]:
    if not isinstance(raw, dict) or type(raw.get("enabled", DEFAULTS["enabled"])) is not bool:
        raise ValueError("file_tools must be an object with a boolean enabled setting")
    if type(raw.get("read_tools", DEFAULTS["read_tools"])) is not bool:
        raise ValueError("file_tools.read_tools must be boolean")
    return {key: raw.get(key, default) for key, default in DEFAULTS.items()}


def tool_specs() -> list[dict[str, Any]]:
    description = {"type": "string", "description": "Brief active title in the user's language. Do not copy file text."}
    common = {"description": description, "path": {"type": "string"}}
    search = {"description": description, "path": {"type": "string", "description": "File or tree. Defaults to ."}}
    pattern = {"type": "string", "minLength": 1, "maxLength": MAX_PATTERN}
    glob = {**pattern, "description": "Case-sensitive basename (*.py) or relative path (src/**/*.py)."}
    line = {"type": "integer", "minimum": 1}
    edit = {"type": "object", "required": ["old_text", "new_text"], "additionalProperties": False,
            "properties": {"old_text": {"type": "string"}, "new_text": {"type": "string"},
                           "replace_all": {"type": "boolean"}}}
    return [
        {"type": "function", "name": "write_file",
         "description": "Write UTF-8 text, creating parent directories. Defaults to overwrite.",
         "parameters": {"type": "object", "required": [*common, "content"], "additionalProperties": False,
                        "properties": {**common, "content": {"type": "string"},
                                       "mode": {"type": "string", "enum": ["overwrite", "append"]}}}},
        {"type": "function", "name": "edit_file",
         "description": "Apply exact UTF-8 replacements in order, atomically. Each nonempty old_text must match "
                        "once unless replace_all is true (default false).",
         "parameters": {"type": "object", "required": [*common, "edits"], "additionalProperties": False,
                        "properties": {**common, "edits": {"type": "array", "minItems": 1, "items": edit}}}},
        {"type": "function", "name": "read_file",
         "description": "Read numbered UTF-8 lines (1-based, inclusive). Starts at line 1 by default. "
                        f"Up to {MAX_ROWS} lines; continue with start_line if truncated.",
         "parameters": {"type": "object", "required": [*common], "additionalProperties": False,
                        "properties": {**common, "start_line": line, "end_line": line}}},
        {"type": "function", "name": "grep",
         "description": "Search UTF-8 files recursively for a case-sensitive literal pattern, not a regex. Up to "
                        f"{MAX_ROWS} matching lines with paths and line numbers. Narrow path or glob if incomplete.",
         "parameters": {"type": "object", "required": ["description", "pattern"], "additionalProperties": False,
                        "properties": {**search, "pattern": pattern, "glob": glob}}},
        {"type": "function", "name": "glob",
         "description": f"List up to {MAX_ROWS} matching UTF-8 file paths recursively. Narrow path if incomplete.",
         "parameters": {"type": "object", "required": ["description", "pattern"], "additionalProperties": False,
                        "properties": {**search, "pattern": glob}}},
    ]


def display_args(name: str, args: Any) -> dict[str, str]:
    """Keep streamed file bodies out of the journal and display events, even on validation errors."""
    if not isinstance(args, dict):
        return {}
    keys = ("description", "path", "mode") if name == "write_file" else ("description", "path")
    return {k: args[k].encode("utf-8", "replace").decode("utf-8") for k in keys if isinstance(args.get(k), str)}


def validate_arguments(name: str, args: dict[str, Any]) -> None:
    for key in ("description", "path"):
        if key == "path" and key not in args and name in ("grep", "glob"):
            continue
        value = args.get(key)
        if not isinstance(value, str) or not value.strip() or "\0" in value:
            raise ValueError(f"{key} must be nonempty and contain no NUL")
        value.encode("utf-8")
    if name == "read_file":
        if args.keys() - {"description", "path", "start_line", "end_line"}:
            raise ValueError("unexpected read_file argument")
        start = args.get("start_line", 1)
        end = args.get("end_line", start)
        if type(start) is not int or type(end) is not int or not 1 <= start <= end:
            raise ValueError("start_line and end_line must be positive integers with start_line <= end_line")
        return
    if name in ("grep", "glob"):
        patterns = ("pattern", "glob") if name == "grep" else ("pattern",)
        if args.keys() - {"description", "path", *patterns}:
            raise ValueError(f"unexpected {name} argument")
        for key in patterns:
            value = args.get(key, "*" if key == "glob" else "")
            if (not isinstance(value, str) or not 1 <= len(value) <= MAX_PATTERN
                    or any(c in value for c in "\0\r\n")):
                raise ValueError(f"{key} must be 1–{MAX_PATTERN} characters without NUL or line breaks")
            value.encode("utf-8")
        return
    if name == "write_file":
        if args.keys() - {"description", "path", "mode", "content"}:
            raise ValueError("unexpected write_file argument")
        if args.get("mode", "overwrite") not in ("overwrite", "append"):
            raise ValueError("mode must be overwrite or append")
        args["content"].encode("utf-8")
        return
    if args.keys() - {"description", "path", "edits"}:
        raise ValueError("unexpected edit_file argument")
    if not isinstance(args.get("edits"), list) or not args["edits"]:
        raise ValueError("edits must be a nonempty array")
    for i, edit in enumerate(args["edits"]):
        if not isinstance(edit, dict) or edit.keys() - {"old_text", "new_text", "replace_all"}:
            raise ValueError(f"edits[{i}] must be an object with old_text, new_text and optional replace_all")
        for key in ("old_text", "new_text"):
            value = edit.get(key)
            if not isinstance(value, str) or "\0" in value or (key == "old_text" and not value):
                raise ValueError(f"edits[{i}].{key} must be text without NUL (old_text cannot be empty)")
            try:
                value.encode("utf-8")
            except UnicodeError:
                raise ValueError(f"edits[{i}].{key} must be valid UTF-8") from None
        if type(edit.get("replace_all", False)) is not bool:
            raise ValueError(f"edits[{i}].replace_all must be boolean")


def _replace(text: str, edit: dict[str, Any], index: int, eol: str) -> str:
    # * Match on LF, then splice the original spans so untouched mixed line endings survive.
    normalized = text.replace("\r\n", "\n")
    old = edit["old_text"].replace("\r\n", "\n")
    new = edit["new_text"].replace("\r\n", "\n").replace("\n", eol)
    start = normalized.find(old)
    if start < 0:
        raise FileToolError("no_match", f"edits[{index}]: 0 matches")
    if not edit.get("replace_all") and normalized.find(old, start + 1) >= 0:
        count, lines, previous, line = 0, [], 0, 1
        while start >= 0:
            count += 1
            if count <= 10:
                line += normalized.count("\n", previous, start)
                lines.append(str(line))
                previous = start
            start = normalized.find(old, start + 1)
        where = ", ".join(lines) + (", ..." if count > len(lines) else "")
        raise FileToolError("ambiguous_match", f"edits[{index}]: {count} matches found at lines {where}; "
                            "pass more context or replace_all=true")
    if "\r\n" not in text:
        return text.replace(old, new)
    # * Each CRLF before an LF-based offset contributes one extra character in the original.
    crlf = [match.start() - i for i, match in enumerate(re.finditer("\r\n", text))]
    parts = []
    original = 0
    while start >= 0:
        end = start + len(old)
        parts.extend((text[original:start + bisect_left(crlf, start)], new))
        original = end + bisect_left(crlf, end)
        start = normalized.find(old, end)
    return "".join(parts) + text[original:]


def _diff_windows(old: list[str], new: list[str]) -> Iterator[tuple[int, list[str], list[str]]]:
    # * At 200 lines difflib can discard repeated context as matching anchors. Keep three lines
    # * around each change without disabling autojunk on large, repetitive inputs.
    if len(new) < 200:
        yield 0, old, new
    elif len(old) == len(new):
        start = end = 0
        for i, (left, right) in enumerate(zip(old, new)):
            if left == right:
                continue
            if i - 3 > end:
                if end:
                    yield start, old[start:end], new[start:end]
                start = i - 3
            end = i + 4
        if end:
            yield start, old[start:end], new[start:end]
    else:
        prefix = suffix = 0
        limit = min(len(old), len(new))
        while prefix < limit and old[prefix] == new[prefix]:
            prefix += 1
        while suffix < limit - prefix and old[-1 - suffix] == new[-1 - suffix]:
            suffix += 1
        start, trim = max(0, prefix - 3), max(0, suffix - 3)
        yield start, old[start:len(old) - trim], new[start:len(new) - trim]


def _anchor_repeats(old: list[str], new: list[str]) -> None:
    # * A line insertion can shift a whole block of repeated context between two edits.
    # * Number equally frequent occurrences so difflib retains them as distinct anchors.
    counts = Counter(old)
    popular = {line for line, n in Counter(new).items() if n > len(new) // 100 + 1 and counts[line] == n}
    if popular:
        for block in (old, new):
            seen: Counter[str] = Counter()
            for i, line in enumerate(block):
                if line in popular:
                    seen[line] += 1
                    block[i] = f"{line}\0{seen[line]}"


def _diff(path: str, before: str, after: str) -> tuple[int, int, str]:
    def lines(text: str) -> list[str]:
        return re.findall(r"[^\n]*\n|[^\n]+$", text.replace("\r\n", "\n"))

    added = removed = 0
    output = []
    for offset, old, new in _diff_windows(lines(before), lines(after)):
        if len(new) >= 200:
            _anchor_repeats(old, new)
        for i, line in enumerate(difflib.unified_diff(old, new, fromfile=path, tofile=path)):
            if i < 2:
                if not added and not removed:
                    output.append(line)
                continue
            if offset and line.startswith("@@ "):
                line = re.sub(r"(?<=[+-])\d+", lambda m: str(int(m[0]) + offset), line)
            # * Both file contents and edit arguments exclude NUL, so only internal labels are removed.
            line = line.partition("\0")[0]
            added += line.startswith("+")
            removed += line.startswith("-")
            output.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return added, removed, "".join(output)


def run(name: str, args: dict[str, Any], workdir: Path, check_cancel: Callable[[], None], *,
        written: Callable[[Path, bytes], None] | None = None) -> dict[str, Any]:
    """Execute a validated write or edit after the snapshot gate opens."""
    if name not in NAMES:
        raise ValueError(f"{name} is not a file mutation")
    label = args["path"]
    path = workdir / label
    if path.is_symlink():
        path = path.resolve()
    try:
        info = path.stat()
    except FileNotFoundError:
        if name == "edit_file":
            raise
        info = None
    if info is not None and not stat.S_ISREG(info.st_mode):
        raise FileToolError("not_regular_file", f"{label} is not a regular file")
    if not any(path.name.casefold() == n.casefold() for n in (*context_files.PROJECT_FILES, "SKILL.md")):
        written = None
    if name == "write_file":
        mode = args.get("mode", "overwrite")
        raw = args["content"].encode("utf-8")
        lines = raw.count(b"\n") + int(bool(raw) and not raw.endswith(b"\n"))
        check_cancel()
        path.parent.mkdir(parents=True, exist_ok=True)
        prefix = b""
        if mode == "append":
            if written and info is not None:
                try:
                    prefix = path.read_bytes()
                except OSError:
                    # * Append permission alone cannot prove the resulting contents.
                    written = None
            with path.open("ab") as stream:
                stream.write(raw)
        else:
            atomicfile.write_bytes(path, raw, preserve_mode=True)
        if written and (mode != "append" or raw):
            written(path, prefix + raw)
        action = "created" if info is None else "appended" if mode == "append" else "overwritten"
        summary = f"{label}: {action} ({mode}), {len(raw)} bytes, {lines} lines"
        return dict(path=label, mode=mode, created=info is None, bytes=len(raw), lines=lines, summary=summary,
                    added=lines, removed=0, diff="", status="ok")

    raw = path.read_bytes()
    if b"\0" in raw:
        raise FileToolError("binary_nul", f"{label} contains NUL bytes and cannot be edited as text")
    try:
        before = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise FileToolError("invalid_utf8", f"{label} is not valid UTF-8") from None
    eol = "\r\n" if before.count("\r\n") * 2 > before.count("\n") else "\n"
    after = before
    for i, edit in enumerate(args["edits"]):
        check_cancel()
        after = _replace(after, edit, i, eol)
    added, removed, diff = _diff(label, before, after)
    count = len(args["edits"])
    summary = f"{label}: {count} edits, +{added}/-{removed} lines"
    if after != before:
        encoded = after.encode("utf-8-sig" if raw.startswith(codecs.BOM_UTF8) else "utf-8")
        check_cancel()
        atomicfile.write_bytes(path, encoded, preserve_mode=True)
        if written:
            written(path, encoded)
    return dict(path=label, edit_count=count, summary=summary, added=added, removed=removed, diff=diff, status="ok")
