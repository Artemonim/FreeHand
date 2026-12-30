"""Bounded, read-only UTF-8 file tools for the local and standalone runtimes."""
from __future__ import annotations

import io
import os
import stat
from collections import Counter
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Callable, Iterator

if __package__:
    from . import filetools
else:
    import filetools


MAX_ENTRIES = 20_000
MAX_DEPTH = 64
MAX_FILES = 2_000
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_BYTES = 32 * 1024 * 1024
MAX_LINE_CHARS = 2_000
MAX_OUTPUT_CHARS = 16_000
SKIP_DIRS = {".git", ".hg", ".svn", ".ci_cache", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox",
             ".venv", "venv", "__pycache__", "node_modules"}


class _Limit(Exception):
    """Stop this traversal, preserving the rows already produced."""


def _matches(parts: tuple[str, ...], pattern: list[str]) -> bool:
    if len(pattern) == 1:
        return fnmatchcase(parts[-1], pattern[0])
    # * A leading ./ anchors even a single component to the search root.
    if pattern[0] == ".":
        pattern = pattern[1:]
    # * Each position is a possible next component. ** consumes zero or more without recursive backtracking.
    positions = {0}
    for segment in pattern:
        if segment == "**":
            positions = set(range(min(positions), len(parts) + 1))
        else:
            positions = {i + 1 for i in positions if i < len(parts) and fnmatchcase(parts[i], segment)}
        if not positions:
            return False
    return len(parts) in positions


class _Scan:
    """Share one budget across the whole tree, even for files without matches."""

    def __init__(self, check_cancel: Callable[[], None]) -> None:
        self.check_cancel = check_cancel
        self.entries = self.files = self.bytes = 0
        self.skipped: Counter[str] = Counter()
        self.incomplete: set[str] = set()

    def tree(self, directory: Path, depth: int = 0) -> Iterator[Path]:
        children = []
        with os.scandir(directory) as entries:
            for entry in entries:
                self.check_cancel()
                if self.entries >= MAX_ENTRIES:
                    # * A prefix of scandir order would be nondeterministic. Only visit fully listed directories.
                    raise _Limit(f"entry limit {MAX_ENTRIES}")
                self.entries += 1
                children.append(entry)
        for entry in sorted(children, key=lambda item: item.name):
            self.check_cancel()
            try:
                entry.name.encode("utf-8")
                path = Path(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    if entry.name.casefold() in SKIP_DIRS or (os.name == "nt" and path.is_junction()):
                        self.skipped["directories"] += 1
                    elif depth >= MAX_DEPTH:
                        self.incomplete.add(f"depth limit {MAX_DEPTH}")
                    else:
                        yield from self.tree(path, depth + 1)
                elif entry.is_file(follow_symlinks=False):
                    yield path
                else:
                    self.skipped["links or special files"] += 1
            except (OSError, UnicodeError):
                self.incomplete.add("unreadable entries")

    def text(self, path: Path) -> str:
        if self.files >= MAX_FILES:
            raise _Limit(f"file limit {MAX_FILES}")
        self.files += 1
        info = path.stat()
        if not stat.S_ISREG(info.st_mode):
            raise filetools.FileToolError("not_regular_file", f"{path} is not a regular file")
        if info.st_size > MAX_FILE_BYTES:
            raise filetools.FileToolError("too_large", f"{path} exceeds {MAX_FILE_BYTES} bytes")
        remaining = MAX_BYTES - self.bytes
        if info.st_size > remaining:
            raise _Limit(f"byte limit {MAX_BYTES}")
        # * Size metadata alone does not bound the read or prove that a UTF-8 prefix is a complete text file.
        with path.open("rb") as stream:
            data = stream.read(min(remaining, MAX_FILE_BYTES) + 1)
        self.bytes += len(data)
        if self.bytes > MAX_BYTES:
            raise _Limit(f"byte limit {MAX_BYTES}")
        if len(data) > MAX_FILE_BYTES:
            raise filetools.FileToolError("too_large", f"{path} exceeds {MAX_FILE_BYTES} bytes")
        if b"\0" in data:
            raise filetools.FileToolError("binary_nul", f"{path} contains NUL bytes")
        try:
            return data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise filetools.FileToolError("invalid_utf8", f"{path} is not valid UTF-8") from None

    def rows(self, name: str, args: dict[str, Any], workdir: Path) -> Iterator[str]:
        label = Path(args.get("path", "."))
        root = workdir / label
        tree = name != "read_file" and stat.S_ISDIR(root.stat().st_mode)
        pattern = args["pattern"] if name == "glob" else args.get("glob", "*")
        segments = pattern.replace("\\", "/").split("/")
        needle = args["pattern"] if name == "grep" else ""
        start, end = args.get("start_line", 1), args.get("end_line")
        paths = self.tree(root) if tree else (root,)
        for path in paths:
            self.check_cancel()
            relative = path.relative_to(root) if tree else Path(path.name)
            if name != "read_file" and not _matches(relative.parts, segments):
                continue
            try:
                text = self.text(path)
            except (OSError, filetools.FileToolError) as exc:
                if not tree:
                    raise
                kind = filetools.error_kind(exc)
                if kind in ("binary_nul", "invalid_utf8"):
                    self.skipped[kind] += 1
                else:
                    self.incomplete.add(kind)
                continue
            shown = (label / relative if tree else label).as_posix()
            if name == "glob":
                yield shown
                continue
            if needle not in text:
                continue
            prefix = f"{shown}:" if name == "grep" else ""
            with io.StringIO(text, newline=None) as lines:
                for number, line in enumerate(lines, 1):
                    if number % 1024 == 0:
                        self.check_cancel()
                    if end is not None and number > end:
                        break
                    if number < start or (at := line.find(needle)) < 0:
                        continue
                    line = line.removesuffix("\n")
                    if len(line) > MAX_LINE_CHARS:
                        self.incomplete.add(f"clipped lines at {MAX_LINE_CHARS} characters")
                        left = max(0, at - MAX_LINE_CHARS // 2)
                        right = left + MAX_LINE_CHARS
                        line = ("…" if left else "") + line[left:right] + ("…" if right < len(line) else "")
                    yield f"{prefix}{number}: {line}"


def run(name: str, args: dict[str, Any], workdir: Path, check_cancel: Callable[[], None], limit: int) -> str:
    """Return bounded rows and report exclusions separately from incomplete scans."""
    check_cancel()
    scan = _Scan(check_cancel)
    limit = min(limit, MAX_OUTPUT_CHARS) if limit > 0 else MAX_OUTPUT_CHARS
    rows = []
    size = 0
    try:
        for row in scan.rows(name, args, workdir):
            if len(rows) >= filetools.MAX_ROWS:
                raise _Limit(f"row limit {filetools.MAX_ROWS}")
            size += len(row) + bool(rows)
            if size > limit:
                if not rows:
                    rows.append(row[:limit])
                raise _Limit(f"output limit {limit}")
            rows.append(row)
    except _Limit as exc:
        scan.incomplete.add(str(exc))
    check_cancel()
    if not rows and not scan.incomplete:
        rows.append("[no lines in range]" if name == "read_file" else "[no matches]")
    if scan.skipped:
        rows.append("[skipped: " + ", ".join(f"{key}={n}" for key, n in sorted(scan.skipped.items())) + "]")
    text = "\n".join(rows)
    if len(text) > limit:
        scan.incomplete.add(f"output limit {limit}")
    if scan.incomplete:
        note = "[incomplete: " + ", ".join(sorted(scan.incomplete)) + "]"
        if len(note) > limit:
            return "…[incomplete]"[:limit]
        return (note + "\n" + text)[:limit].rstrip("\n")
    return text
