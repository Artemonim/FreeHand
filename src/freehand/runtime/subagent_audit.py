"""Workspace integrity audit primitives for the subagent tool. Standard library only, Python 3.12+.

The module owns snapshot state, bounded filesystem and Git scans, comparison and previews. It imports no
other Freehand module. The subagent facade supplies mutable limits, platform probes and process cleanup
callbacks in an explicit AuditRuntime so existing patch points stay effective.
"""
from __future__ import annotations

import ctypes
import hashlib
import math
import os
import re
import stat
import subprocess
import threading
import time
from contextlib import ExitStack
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable, Iterator

AUDIT_MAX_ENTRIES = 50_000
AUDIT_MAX_HASH_FILE_BYTES = 1024 * 1024
AUDIT_MAX_HASH_TOTAL_BYTES = 32 * 1024 * 1024
AUDIT_MAX_SECONDS = 30.0
_AUDIT_WORKERS = threading.BoundedSemaphore(4)
_AUDIT_POLL_SECONDS = 0.02
_AUDIT_TIMEOUT = "workspace audit exceeded its time budget"
_GIT_MAX_HASH_FILE_BYTES = 8 * 1024 * 1024
_GIT_CLEAN_MAX_PATHS = 512
_GIT_CLEAN_LIST_BYTES = 512 * 1024
_GIT_MAX_OUTPUT_BYTES = 16 * 1024 * 1024
_GIT_STDERR_LINE_BYTES = 8192
_GIT_EMPTY_TREE = {
    40: "4b825dc642cb6eb9a060e54bf8d69288fbee4904",
    64: "6ef19b41225c5369f1c104d45d8d85efa9b057b53b14b4b9b939dd74decc5321",
}
_CATALOG_NAME = "sessions.json"
_CATALOG_TEMP = re.compile(rf"\.{re.escape(_CATALOG_NAME)}\.[0-9a-f]{{32}}\.tmp")
_ATOMIC_TEMP = re.compile(r"\.[0-9a-f]{32}\.tmp")
_BULKY = {".venv", "node_modules", ".git", ".ci_cache", ".mypy_cache", ".pytest_cache", ".ruff_cache",
          "__pycache__", ".cache", "target", "dist", "build"}
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_DIRECTORY = getattr(stat, "FILE_ATTRIBUTE_DIRECTORY", 0x10)
# * A name surrogate can redirect a path to another filesystem object.
_NAME_SURROGATE = 0x20000000
# * Set on cloud placeholders. Opening the file recalls it, so the audit keeps directory metadata only.
_RECALL = (getattr(stat, "FILE_ATTRIBUTE_RECALL_ON_OPEN", 0x40000)
           | getattr(stat, "FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS", 0x400000))
_SYMLINK_TAG = 0xA000000C
_MOUNT_POINT_TAG = 0xA0000003
_LINK_REPARSE_TAGS = frozenset((_SYMLINK_TAG, _MOUNT_POINT_TAG))
AUDIT_LIMITATIONS = (
    "not an OS sandbox",
    "does not see writes outside the working directory",
    "does not see changes restored before the second snapshot",
    "does not follow symlinks or directory junctions",
    "records placeholder and other non-link reparse files by tag and ctime without opening them",
    "Git checks tracked and non-ignored files; ignored caches and artifacts are not scanned",
    "clean means no changes detected within the observed scope",
    "the filesystem fallback checks large files by metadata and only the identity of opaque directories "
    "(.git, caches, .venv, node_modules and build trees), not their contents",
    "Stop and time limits bound the turn's wait; a blocked OS filesystem operation can outlive the audit",
    "a blocked operation keeps its audit worker slot until it exits; audits are incomplete when all slots are busy",
)


class AuditRuntime:
    """Explicit hooks and limits captured by the subagent facade at each audit entry point."""

    __slots__ = ("hash_file", "entry_stat", "windows_reparse", "get_file_attributes",
                 "attach_live_job", "exit_check", "reap", "max_entries", "max_hash_file_bytes",
                 "max_hash_total_bytes", "git_max_hash_file_bytes", "workers")

    def __init__(self, *, hash_file: Callable[..., str] | None = None,
                 entry_stat: Callable[[os.DirEntry], os.stat_result] | None = None,
                 windows_reparse: Callable[[Path], tuple[int, ...] | None] | None = None,
                 get_file_attributes: Callable[..., Any] | None = None,
                 attach_live_job: Callable[[subprocess.Popen], Any] | None = None,
                 exit_check: Callable[[subprocess.Popen, Any], Callable[[], bool]] | None = None,
                 reap: Callable[[subprocess.Popen, Any, dict[str, Any]], str] | None = None,
                 max_entries: int | None = None, max_hash_file_bytes: int | None = None,
                 max_hash_total_bytes: int | None = None, git_max_hash_file_bytes: int | None = None,
                 workers: threading.BoundedSemaphore | None = None) -> None:
        self.hash_file = hash_file
        self.entry_stat = entry_stat
        self.windows_reparse = windows_reparse
        self.get_file_attributes = get_file_attributes
        self.attach_live_job = attach_live_job
        self.exit_check = exit_check
        self.reap = reap
        self.max_entries = max_entries
        self.max_hash_file_bytes = max_hash_file_bytes
        self.max_hash_total_bytes = max_hash_total_bytes
        self.git_max_hash_file_bytes = git_max_hash_file_bytes
        self.workers = workers


def _reparse_tag(info: os.stat_result) -> int:
    return int(getattr(info, "st_reparse_tag", 0) or 0)


def _is_link(info: os.stat_result) -> bool:
    # * Name surrogates only. Cloud placeholders and compressed files also have the reparse attribute.
    return stat.S_ISLNK(info.st_mode) or _reparse_tag(info) in _LINK_REPARSE_TAGS


def _metadata_reparse(info: os.stat_result) -> bool:
    """A non-link reparse file. Opening it can hydrate a cloud placeholder."""
    if _is_link(info) or stat.S_ISDIR(info.st_mode):
        return False
    if _reparse_tag(info):
        return True
    attributes = int(getattr(info, "st_file_attributes", 0) or 0)
    return bool(attributes & (_REPARSE | _RECALL))


def _entry_stat(entry: os.DirEntry) -> os.stat_result:
    # * On Windows this is FindFirstFile data. lstat() would open a non-link reparse point and may hydrate it.
    return entry.stat(follow_symlinks=False)


def _entry_stat_hook(entry: os.DirEntry, snap: _Snapshot) -> os.stat_result:
    runtime = snap.runtime
    if runtime is not None and runtime.entry_stat is not None:
        return runtime.entry_stat(entry)
    return _entry_stat(entry)


def _fingerprint(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _matches_descriptor(fingerprint: tuple[int, ...], descriptor: int) -> bool:
    # * Windows can report different ctimes for the same file through lstat and fstat.
    opened = _fingerprint(os.fstat(descriptor))
    return opened[:-1] == fingerprint[:-1] if os.name == "nt" else opened == fingerprint


if os.name == "nt":
    class _FileAttributes(ctypes.Structure):
        _fields_ = [
            ("flags", wintypes.DWORD), ("created", wintypes.FILETIME), ("accessed", wintypes.FILETIME),
            ("written", wintypes.FILETIME), ("size_high", wintypes.DWORD), ("size_low", wintypes.DWORD),
        ]

    class _FindData(ctypes.Structure):
        _fields_ = [
            ("attrs", _FileAttributes), ("tag", wintypes.DWORD), ("reserved", wintypes.DWORD),
            ("name", wintypes.WCHAR * 260), ("alternate_name", wintypes.WCHAR * 14),
        ]

    _file_api = ctypes.WinDLL("kernel32", use_last_error=True)
    _get_file_attributes = _file_api.GetFileAttributesExW
    _get_file_attributes.argtypes = (wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(_FileAttributes))
    _get_file_attributes.restype = wintypes.BOOL
    _find_first_file = _file_api.FindFirstFileW
    _find_first_file.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(_FindData))
    _find_first_file.restype = wintypes.HANDLE
    _find_close = _file_api.FindClose
    _find_close.argtypes = (wintypes.HANDLE,)
    _find_close.restype = wintypes.BOOL
    _INVALID_FIND_HANDLE = ctypes.c_void_p(-1).value


def _windows_path(path: Path) -> str:
    name = str(path)
    if not name.startswith("\\\\?\\"):
        name = "\\\\?\\UNC\\" + name[2:] if name.startswith("\\\\") else "\\\\?\\" + name
    return name


def _windows_attributes(path: Path, runtime: AuditRuntime | None = None) -> _FileAttributes:
    # * A targeted attributes lookup avoids opening placeholders or enumerating ignored siblings.
    attrs = _FileAttributes()
    getter = runtime.get_file_attributes if runtime is not None and runtime.get_file_attributes else None
    if getter is None:
        getter = _get_file_attributes
    if not getter(_windows_path(path), 0, ctypes.byref(attrs)):
        error = ctypes.get_last_error()
        if error in (2, 3):
            raise FileNotFoundError(str(path))
        raise ctypes.WinError(error)
    return attrs


def _windows_reparse(path: Path, runtime: AuditRuntime | None = None) -> tuple[int, ...] | None:
    attrs = _windows_attributes(path, runtime)
    if attrs.flags & (_REPARSE | _RECALL):
        return (attrs.flags, attrs.size_high, attrs.size_low, attrs.created.dwHighDateTime,
                attrs.created.dwLowDateTime, attrs.written.dwHighDateTime, attrs.written.dwLowDateTime)
    return None


def _windows_reparse_hook(path: Path, runtime: AuditRuntime | None) -> tuple[int, ...] | None:
    if runtime is not None and runtime.windows_reparse is not None:
        return runtime.windows_reparse(path)
    return _windows_reparse(path, runtime)


def _hash_file(path: Path, info: os.stat_result, cooperate: Callable[[], None],
               runtime: AuditRuntime | None = None) -> str:
    # * Nonblocking open protects the scan when a regular file is replaced with a FIFO between stat and open.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fingerprint = _fingerprint(info)
    cooperate()
    if os.name == "nt" and _windows_reparse_hook(path, runtime) is not None:
        raise OSError("file became a reparse point before hashing")
    cooperate()
    descriptor = os.open(path, flags)
    try:
        cooperate()
        if not _matches_descriptor(fingerprint, descriptor):
            raise OSError("file changed before hashing")
        digest = hashlib.sha256()
        remaining = info.st_size
        while remaining:
            cooperate()
            chunk = os.read(descriptor, min(remaining, 1024 * 1024))
            cooperate()
            if not chunk:
                raise OSError("file shrank while hashing")
            digest.update(chunk)
            remaining -= len(chunk)
        cooperate()
        latest = path.lstat()
        cooperate()
        # * The fresh lstat carries reparse attributes, so one attribute probe replaces a second syscall.
        if (_is_link(latest) or _metadata_reparse(latest) or _fingerprint(latest) != fingerprint
                or not _matches_descriptor(fingerprint, descriptor)):
            raise OSError("file changed while hashing")
        cooperate()
        return digest.hexdigest()
    finally:
        os.close(descriptor)


class _AuditLimit(Exception):
    def __init__(self, message: str, kind: str = "error") -> None:
        super().__init__(message)
        self.kind = kind


class _Snapshot:
    def __init__(self, cooperate: Callable[[], None], deadline: float = math.inf,
                 runtime: AuditRuntime | None = None) -> None:
        self.cooperate = cooperate
        self.deadline = deadline
        self.runtime = runtime
        self.max_entries = (AUDIT_MAX_ENTRIES if runtime is None or runtime.max_entries is None
                            else runtime.max_entries)
        self.max_hash_file_bytes = (AUDIT_MAX_HASH_FILE_BYTES
                                    if runtime is None or runtime.max_hash_file_bytes is None
                                    else runtime.max_hash_file_bytes)
        self.max_hash_total_bytes = (AUDIT_MAX_HASH_TOTAL_BYTES
                                     if runtime is None or runtime.max_hash_total_bytes is None
                                     else runtime.max_hash_total_bytes)
        self.git_max_hash_file_bytes = (_GIT_MAX_HASH_FILE_BYTES
                                        if runtime is None or runtime.git_max_hash_file_bytes is None
                                        else runtime.git_max_hash_file_bytes)
        self.entries = self.hash_bytes = self.hashed = self.metadata = 0
        self.unreadable: set[str] = set()
        self.records: dict[str, tuple[Any, ...]] = {}
        self.strategy = "none"
        self.git: str | None = None
        self.head: str | None = None
        # * Keep changes invisible to porcelain together so overlapping jobs can filter new artifact paths.
        self.head_paths: dict[str, str] = {}
        self.clean_hashes: dict[bytes, str] = {}
        self.git_root: Path | None = None
        self.missing_root = False
        self.incomplete = False
        self.reason = ""
        self.reason_kind = ""

    def check(self) -> None:
        self.cooperate()
        if time.monotonic() >= self.deadline:
            raise _AuditLimit(_AUDIT_TIMEOUT, "timeout")

    def count(self) -> None:
        self.check()
        self.entries += 1
        if self.entries > self.max_entries:
            raise _AuditLimit("workspace audit exceeded its entry budget", "budget")

    def hash(self, path: Path, info: os.stat_result) -> str:
        runtime = self.runtime
        if runtime is not None and runtime.hash_file is not None:
            return runtime.hash_file(path, info, self.check)
        return _hash_file(path, info, self.check, runtime)

    def fingerprint(self, path: Path, info: os.stat_result, limit: int) -> tuple[Any, ...]:
        self.check()
        fingerprint = _fingerprint(info)
        if _is_link(info):
            target = os.readlink(path)
            self.check()
            if _fingerprint(path.lstat()) != fingerprint:
                raise OSError("link changed while reading")
            return ("link", target, *fingerprint)
        if stat.S_ISREG(info.st_mode) and not _metadata_reparse(info) and info.st_size <= limit:
            if self.strategy == "git" or self.hash_bytes + info.st_size <= self.max_hash_total_bytes:
                self.hash_bytes += info.st_size
                digest = self.hash(path, info)
                self.hashed += 1
                return ("file", fingerprint, digest)
        self.metadata += 1
        if stat.S_ISREG(info.st_mode) and not _metadata_reparse(info):
            return ("file", fingerprint, None)
        return ("meta", _reparse_tag(info), *fingerprint)


def _excluded(path: Path, exclude: set[Path]) -> bool:
    # * Only the parent session's own directories can contain its atomic replacement files.
    if path in exclude:
        return True
    name = path.name
    if not name.endswith(".tmp"):
        return False
    return (bool(_ATOMIC_TEMP.fullmatch(name) and any(path.parent == p.parent for p in exclude))
            or bool(_CATALOG_TEMP.fullmatch(name) and path.with_name(_CATALOG_NAME) in exclude))


def _scan_metadata(root: Path, exclude: set[Path], snap: _Snapshot) -> None:
    stack = [root]
    check = snap.check
    count = snap.count
    fingerprint = snap.fingerprint
    max_hash = snap.max_hash_file_bytes
    while stack:
        check()
        directory = stack.pop()
        try:
            identity, directory_info = _directory_info(directory, snap)
            with os.scandir(directory) as iterator:
                check()
                for entry in iterator:
                    count()
                    path = Path(entry.path)
                    if _excluded(path, exclude):
                        continue
                    try:
                        listed = _entry_stat_hook(entry, snap)
                        check()
                        flags = getattr(listed, "st_file_attributes", 0)
                        directory_entry = stat.S_ISDIR(listed.st_mode) and not _is_link(listed)
                        if directory_entry and entry.name.lower() in _BULKY:
                            # * Windows directory listings can omit inode numbers. Avoid opening recall points.
                            info = listed if flags & (_REPARSE | _RECALL) else path.lstat()
                            check()
                            if _is_link(info) or not stat.S_ISDIR(info.st_mode):
                                raise OSError("directory changed during scan")
                            snap.records[str(path)] = ("dir-opaque", info.st_dev, info.st_ino, info.st_mode,
                                                       _reparse_tag(info))
                            snap.metadata += 1
                            continue
                        if directory_entry and flags & (_REPARSE | _RECALL):
                            snap.records[str(path)] = ("dir-reparse", _reparse_tag(listed), *_fingerprint(listed))
                            snap.metadata += 1
                            continue
                        info = listed if _metadata_reparse(listed) else path.lstat()
                        check()
                        if not _is_link(info) and stat.S_ISDIR(info.st_mode):
                            stack.append(path)
                            snap.records[str(path)] = ("dir", info.st_dev, info.st_ino, info.st_mode)
                        else:
                            snap.records[str(path)] = fingerprint(path, info, max_hash)
                    except OSError:
                        snap.unreadable.add(str(path))
            check()
            current, fingerprint_value = _directory_info(directory, snap)
            if current != identity or (fingerprint_value != directory_info
                                       and not any(p.parent == directory for p in exclude)):
                raise OSError("directory changed during scan")
            if directory == root:
                snap.records[str(root)] = identity
        except OSError:
            snap.unreadable.add(str(directory))


def _directory_info(path: Path, snap: _Snapshot) -> tuple[tuple[Any, ...], tuple[int, ...]]:
    snap.check()
    if os.name == "nt" and path.parent != path:
        attrs = _windows_attributes(path, snap.runtime)
        if attrs.flags & _RECALL:
            raise OSError("directory is an opaque recall placeholder")
        if attrs.flags & _REPARSE:
            # * FindFirstFileW reports the tag without opening the target. Drive and UNC anchors use lstat.
            snap.check()
            found = _FindData()
            handle = _find_first_file(_windows_path(path), ctypes.byref(found))
            if handle == _INVALID_FIND_HANDLE:
                error = ctypes.get_last_error()
                if error in (2, 3):
                    raise FileNotFoundError(str(path))
                raise ctypes.WinError(error)
            if not _find_close(handle):
                raise ctypes.WinError(ctypes.get_last_error())
            attrs = found.attrs
            if not attrs.flags & _DIRECTORY or attrs.flags & _RECALL:
                raise OSError("directory is unavailable without recall")
            if attrs.flags & _REPARSE:
                if not found.tag or found.tag & _NAME_SURROGATE:
                    raise OSError("directory is a link or has an unknown reparse tag")
                identity = (attrs.flags, found.tag, attrs.created.dwHighDateTime, attrs.created.dwLowDateTime)
                return ("dir-reparse", *identity), (*identity, attrs.written.dwHighDateTime,
                                                    attrs.written.dwLowDateTime)
    snap.check()
    info = path.lstat()
    if _is_link(info) or not stat.S_ISDIR(info.st_mode):
        raise OSError("audit path is a link or non-directory")
    return ("dir", info.st_dev, info.st_ino, info.st_mode), _fingerprint(info)


def _git_file(root: Path, path: Path, snap: _Snapshot) -> tuple[Any, ...] | None:
    try:
        parent = root
        for part in path.relative_to(root).parts[:-1]:
            parent /= part
            _directory_info(parent, snap)
        if os.name == "nt":
            snap.check()
            reparse = _windows_reparse_hook(path, snap.runtime)
            snap.check()
            if reparse is not None:
                snap.metadata += 1
                return ("reparse", *reparse)
        snap.check()
        return snap.fingerprint(path, path.lstat(), snap.git_max_hash_file_bytes)
    except FileNotFoundError:
        return None


def _git(root: Path, snap: _Snapshot, *args: str, sample: bool = False) -> tuple[int, bytes, bool]:
    snap.check()
    assert snap.git is not None
    runtime = snap.runtime
    if (runtime is None or runtime.exit_check is None or runtime.reap is None
            or (os.name == "nt" and runtime.attach_live_job is None)):
        raise OSError("workspace audit process hooks are unavailable")
    env = {key: val for key, val in os.environ.items() if key.upper() not in {
        "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_LITERAL_PATHSPECS",
        "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS",
    }}
    env["LC_ALL"] = "C"
    env["GIT_NO_LAZY_FETCH"] = "1"
    # * Older Git can attempt a fetch for missing objects even during a tree diff.
    env["GIT_ALLOW_PROTOCOL"] = ""
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    proc = subprocess.Popen(
        [snap.git, "-C", str(root), "--no-optional-locks", "--no-pager", "-c", "core.fsmonitor=false", *args],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, **options,
    )
    job = None
    limit = _GIT_CLEAN_LIST_BYTES if sample else _GIT_MAX_OUTPUT_BYTES
    output = b""
    read_errors: list[Exception] = []
    outside_worktree = unreadable = False

    def read_stdout() -> None:
        nonlocal output
        try:
            output = proc.stdout.read(limit + 1)
        except OSError as exc:
            read_errors.append(exc)

    def read_stderr() -> None:
        nonlocal outside_worktree, unreadable
        try:
            while True:
                snap.check()
                line = proc.stderr.readline(_GIT_STDERR_LINE_BYTES).lower()
                if not line:
                    return
                outside_worktree |= line.startswith((b"fatal: not a git repository",
                                                     b"fatal: this operation must be run in a work tree"))
                unreadable |= line.startswith((b"warning: could not open directory ", b"warning: unable to access ",
                                               b"warning: cannot access ", b"warning: could not read "))
                unreadable |= (line.startswith((b"warning: ", b"error: "))
                               and line.rstrip().endswith((b": permission denied", b": access is denied")))
        except (OSError, _AuditLimit) as exc:
            read_errors.append(exc)

    readers = [threading.Thread(target=read, daemon=True) for read in (read_stdout, read_stderr)]
    try:
        if os.name == "nt":
            job = runtime.attach_live_job(proc)
        snap.check()
        with ExitStack() as stack:
            exited = runtime.exit_check(proc, stack)
            for reader in readers:
                reader.start()
            while True:
                reading = any(reader.is_alive() for reader in readers)
                snap.check()
                if read_errors:
                    raise read_errors[0]
                if len(output) > limit:
                    if sample:
                        break
                    raise _AuditLimit("Git status exceeded the audit output budget", "budget")
                if not reading:
                    break
                for reader in readers:
                    reader.join(timeout=0.01)
            while len(output) <= limit and not exited():
                snap.check()
                time.sleep(0.01)
            snap.check()
    finally:
        problem = runtime.reap(proc, job, {})
        # * Keep the scan's slot until both pipe readers exit, even if process cleanup stalls.
        for reader in readers:
            if reader.ident is not None:
                reader.join()
        proc.stdout.close()
        proc.stderr.close()
        if problem:
            snap.reason = f"Git audit cleanup failed: {problem}"
            snap.reason_kind = "error"
    if snap.reason:
        raise OSError(snap.reason)
    if unreadable:
        raise OSError("Git could not access workspace paths during the audit")
    if sample and len(output) > limit:
        # * A large index only rules out the optional clean-file sample.
        return 0, b"", False
    return proc.returncode, output, outside_worktree


def _git_root(root: Path, snap: _Snapshot) -> Path | None:
    # * Windows executable lookup otherwise checks the process cwd before the configured PATH.
    executable = "git.exe" if os.name == "nt" else "git"
    for directory in os.get_exec_path():
        snap.check()
        candidate = Path(directory.strip('"')) / executable
        if candidate.is_absolute() and candidate.is_file():
            snap.check()
            if os.access(candidate, os.X_OK):
                snap.git = str(candidate)
                break
    if snap.git is None:
        return None
    rc, output, outside_worktree = _git(root, snap, "rev-parse", "--is-inside-work-tree", "--show-toplevel")
    if rc and outside_worktree:
        return None
    inside, _, top = output.removesuffix(b"\n").partition(b"\n")
    if os.name == "nt":
        top = top.removesuffix(b"\r")
    if rc or inside.rstrip(b"\r") != b"true" or not top:
        raise OSError("Git could not identify the workspace")
    snap.check()
    git_root = Path(os.fsdecode(top)).resolve(strict=True)
    if not root.is_relative_to(git_root):
        raise OSError("Git worktree does not contain the audited directory")
    return git_root


def _git_fields(output: bytes, snap: _Snapshot) -> Iterator[bytes]:
    start = 0
    while start < len(output):
        snap.count()
        end = output.find(b"\0", start)
        if end < 0:
            raise OSError("truncated Git audit output")
        yield output[start:end]
        start = end + 1


def _git_path(base: Path, root: Path, field: bytes, exclude: set[Path]) -> Path | None:
    path = base / os.fsdecode(field)
    if not field or ".." in path.parts or not path.is_relative_to(root):
        return None
    if _excluded(path, exclude) or any(p in exclude for p in path.parents):
        return None
    return path


def _clean_git_paths(root: Path, snap: _Snapshot, pathspec: list[str]) -> Iterator[bytes]:
    rc, output, _ = _git(root, snap, "ls-files", "-z", "--cached", "--stage", "--full-name", "--", *pathspec,
                         sample=True)
    if rc:
        raise OSError("Git could not list tracked files")
    if output.count(b"\0") > _GIT_CLEAN_MAX_PATHS:
        return
    for row in output.removesuffix(b"\0").split(b"\0"):
        snap.check()
        mode, _, filename = row.partition(b"\t")
        # * A Git symlink can appear as a regular file on Windows. Skip it, gitlinks and unmerged stages.
        if mode.startswith((b"100644 ", b"100755 ")) and mode.endswith(b" 0"):
            yield filename


def _clean_file_info(root: Path, path: Path, snap: _Snapshot,
                     directories: dict[Path, bool] | None = None) -> os.stat_result | None:
    # * Attribute probes avoid opening offline files or following junctions through a tracked path.
    opaque = _REPARSE | _RECALL | stat.FILE_ATTRIBUTE_OFFLINE
    parent = root
    for part in path.relative_to(root).parts:
        snap.check()
        valid = directories.get(parent) if directories is not None else None
        if valid is None:
            flags = _windows_attributes(parent, snap.runtime).flags
            valid = not (flags & opaque or not flags & _DIRECTORY)
            if directories is not None:
                directories[parent] = valid
        if not valid:
            return None
        parent /= part
    snap.check()
    if _windows_attributes(path, snap.runtime).flags & (opaque | _DIRECTORY):
        return None
    snap.check()
    info = path.lstat()
    if stat.S_ISREG(info.st_mode) and not info.st_file_attributes & opaque:
        return info
    return None


def _sample_clean_git(root: Path, top: Path, exclude: set[Path], snap: _Snapshot, before: _Snapshot | None,
                      rows: dict[Path, bytes], pathspec: list[str]) -> None:
    # * Git for Windows can miss same-size edits with restored mtime. Compare only paired content digests.
    if root.drive.startswith("\\\\") or (before and (top != before.git_root or snap.head != before.head)):
        return
    candidates = iter(before.clean_hashes) if before else _clean_git_paths(root, snap, pathspec)
    remaining = snap.max_hash_total_bytes
    directories: dict[Path, bool] = {}
    for filename in candidates:
        snap.check()
        path = _git_path(top, root, filename, exclude)
        if path is None or path in rows:
            continue
        try:
            info = _clean_file_info(root, path, snap, directories)
            if info is None or info.st_size > min(remaining, snap.max_hash_file_bytes):
                continue
            remaining -= info.st_size
            digest = snap.hash(path, info)
            snap.hashed += 1
            if before is None:
                snap.clean_hashes[filename] = digest
            elif before.clean_hashes[filename] != digest:
                snap.head_paths[str(path)] = "modified"
        except OSError:
            # * An unavailable sample is not evidence of an edit. Dirty files retain their mandatory audit.
            continue


def _scan_git(root: Path, top: Path, exclude: set[Path], snap: _Snapshot, before: _Snapshot | None) -> None:
    previous_head = before.head if before is not None and before.git_root == top else None
    rc, head, _ = _git(root, snap, "rev-parse", "--verify", "--quiet", "HEAD")
    if rc == 1 and not head:
        snap.head = ""
    elif rc == 0 and re.fullmatch(rb"[0-9a-f]{40}|[0-9a-f]{64}", head.strip()):
        snap.head = head.strip().decode("ascii")
    else:
        raise OSError("Git could not read HEAD")
    pathspec = [".", *(f":(exclude,literal){p.relative_to(root).as_posix()}"
                       for p in sorted(exclude) if p.is_relative_to(root))]
    rc, output, _ = _git(root, snap, "status", "--porcelain=v1", "-z", "-uall", "--", *pathspec)
    if rc:
        raise OSError("Git status failed")
    rows: dict[Path, bytes] = {}
    fields = _git_fields(output, snap)
    staged = False
    for field in fields:
        if len(field) < 4 or field[2:3] != b" ":
            raise OSError("invalid Git status output")
        xy = field[:2]
        path = _git_path(top, root, field[3:], exclude)
        staged |= xy[:1] not in (b" ", b"?")
        if b"R" in xy or b"C" in xy:
            filename = next(fields, b"")
            if not filename:
                raise OSError("truncated Git rename")
            source = _git_path(top, root, filename, exclude)
            if source is not None and b"R" in xy:
                rows.setdefault(source, b" D")
        if path is not None:
            rows[path] = xy
    index: dict[Path, bytes] = {}
    if staged:
        # * XY alone does not change when a child stages new contents for an already staged file.
        rc, cached, _ = _git(root, snap, "diff", "--cached", "--raw", "-z", "--no-renames", "--no-abbrev",
                             "--no-ext-diff", "--no-relative", "--", *pathspec)
        if rc:
            raise OSError("Git could not read staged changes")
        fields = _git_fields(cached, snap)
        for field in fields:
            filename = next(fields, b"")
            if not field.startswith(b":") or not filename:
                raise OSError("invalid Git index diff")
            path = _git_path(top, root, filename, exclude)
            if path is not None:
                index[path] = field
    for path, xy in rows.items():
        snap.check()
        try:
            fingerprint = _git_file(root, path, snap)
            if fingerprint is None and b"D" not in xy:
                raise OSError("dirty file disappeared during the audit")
            snap.records[str(path)] = (xy, fingerprint, index.get(path))
        except OSError:
            snap.unreadable.add(str(path))
    if previous_head is not None and snap.head != previous_head:
        # * Git recognizes its empty tree without storing an object. This also covers multiple new commits.
        empty_tree = _GIT_EMPTY_TREE[len(previous_head or snap.head)]
        rc, committed, _ = _git(root, snap, "diff", "--name-status", "-z", "--no-renames", "--no-ext-diff",
                                "--no-relative", previous_head or empty_tree, snap.head or empty_tree, "--", *pathspec)
        if rc:
            raise OSError("Git could not compare the previous and current HEAD")
        fields = _git_fields(committed, snap)
        for code in fields:
            filename = next(fields, b"")
            if not filename:
                raise OSError("truncated Git HEAD diff")
            path = _git_path(top, root, filename, exclude)
            if path is not None:
                snap.head_paths[str(path)] = {b"A": "created", b"D": "deleted"}.get(code, "modified")
    if os.name == "nt":
        _sample_clean_git(root, top, exclude, snap, before, rows, pathspec)


def _scan(root: Path, exclude: set[Path], mode: str, restricted: bool, cooperate: Callable[[], None],
          before: _Snapshot | None, *, deadline: float, runtime: AuditRuntime | None = None) -> _Snapshot:
    snap = _Snapshot(cooperate, deadline, runtime)
    try:
        snap.check()
        try:
            _directory_info(root, snap)
        except FileNotFoundError:
            snap.missing_root = True
            snap.strategy = before.strategy if before else "metadata"
            return snap
        snap.check()
        if before is None or before.strategy == "git":
            snap.strategy = "git"
            top = _git_root(root, snap)
            if top is not None:
                snap.git_root = top
                _scan_git(root, top, exclude, snap, before)
                snap.check()
                return snap
            if before is not None:
                raise OSError("the Git worktree became unavailable")
        if mode == "auto" and restricted:
            snap.strategy = "metadata"
            _scan_metadata(root, exclude, snap)
        else:
            snap.strategy = "none"
            snap.reason = "no available Git worktree"
        snap.check()
    except (OSError, RuntimeError, ValueError, _AuditLimit) as exc:
        snap.incomplete = True
        if snap.strategy == "none":
            snap.strategy = before.strategy if before else "git"
        if not snap.reason:
            snap.reason = str(exc)
        if not snap.reason_kind:
            snap.reason_kind = exc.kind if isinstance(exc, _AuditLimit) else "read_error"
    return snap


def _supervised_scan(root: Path, exclude: set[Path], mode: str, restricted: bool, cooperate: Callable[[], None],
                     before: _Snapshot | None = None, *, limit: float = math.inf,
                     timeout_s: float | None = None, runtime: AuditRuntime | None = None) -> _Snapshot:
    """Keep the turn responsive while a read-only OS operation is in flight."""
    timeout = AUDIT_MAX_SECONDS if timeout_s is None else timeout_s
    deadline = min(limit, time.monotonic() + timeout)
    workers = runtime.workers if runtime is not None and runtime.workers is not None else _AUDIT_WORKERS
    stop = threading.Event()
    done = threading.Event()
    result = None

    def check_stop() -> None:
        if stop.is_set():
            raise _AuditLimit("workspace audit stopped", "stopped")

    def incomplete(reason: str, kind: str) -> _Snapshot:
        snap = _Snapshot(check_stop, deadline, runtime)
        snap.strategy = before.strategy if before is not None else "none"
        snap.incomplete, snap.reason, snap.reason_kind = True, reason, kind
        return snap

    def collect() -> None:
        nonlocal result
        try:
            # * A stuck scan retains a slot, so repeated turns cannot accumulate blocked filesystem readers.
            if not workers.acquire(blocking=False):
                result = incomplete("all workspace audit workers are busy", "busy")
                return
            try:
                result = _scan(root, exclude, mode, restricted, check_stop, before, deadline=deadline,
                               runtime=runtime)
            finally:
                workers.release()
        except Exception as exc:
            result = incomplete(f"workspace audit worker failed: {exc}", "error")
        finally:
            done.set()

    cooperate()
    try:
        try:
            threading.Thread(target=collect, name="freehand-workspace-audit", daemon=True).start()
        except RuntimeError as exc:
            return incomplete(f"workspace audit worker could not start: {exc}", "error")
        while True:
            cooperate()
            finished = done.is_set()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return incomplete(_AUDIT_TIMEOUT, "timeout")
            if finished:
                return result if result is not None else incomplete(
                    "workspace audit stopped without a snapshot", "stopped")
            done.wait(min(remaining, _AUDIT_POLL_SECONDS))
    finally:
        # * Only the turn copies completed evidence into the shared audit group.
        stop.set()


def _visible(path: str, opaque: set[str]) -> bool:
    if not opaque:
        return True
    return path not in opaque and all(str(parent) not in opaque for parent in Path(path).parents)


def _record_changed(left: tuple[Any, ...] | None, right: tuple[Any, ...] | None) -> bool:
    if left and right and left[0] == right[0] == "file":
        return left[1] != right[1] or bool(left[2] and right[2] and left[2] != right[2])
    return left != right


def _git_change(left: tuple[Any, ...] | None, right: tuple[Any, ...] | None) -> str | None:
    if left is None:
        xy, fingerprint, _ = right
        if fingerprint is None and b"D" in xy:
            return "deleted"
        return "created" if xy in (b"??", b" R") or xy[:1] in (b"A", b"R", b"C") else "modified"
    if right is None:
        return "deleted" if left[0] == b"??" else "modified"
    old_xy, old_file, old_index = left
    new_xy, new_file, new_index = right
    if new_file is None and old_file is not None and b"D" in new_xy:
        return "deleted"
    if old_xy != new_xy or old_index != new_index or _record_changed(old_file, new_file):
        return "modified"
    return None


def _skipped_reason_kind(reason: str) -> str:
    if reason == "workspace audit is disabled":
        return "disabled"
    if reason == "no available Git worktree":
        return "unavailable"
    return ""


def _primary_reason_kind(kinds: list[str]) -> str:
    for kind in ("timeout", "busy", "read_error", "budget", "stopped", "error"):
        if kind in kinds:
            return kind
    return ""


def _diff(before: _Snapshot | None, after: _Snapshot | None, cleanup_error: str, audit_error: str) -> dict[str, Any]:
    changes: dict[str, Any] = dict(created=[], modified=[], deleted=[], unreadable=[])
    strategy = before.strategy if before else "none"
    if strategy == "none" and not audit_error and not (before and before.incomplete):
        reason = before.reason if before else ""
        return dict(changes, strategy=strategy, status="skipped", incomplete=False, reason=reason,
                    reason_kind=_skipped_reason_kind(reason))
    snapshots = [snap for snap in (before, after) if snap is not None]
    opaque = set().union(*(snap.unreadable for snap in snapshots))
    changes["unreadable"] = sorted(opaque)
    reasons = dict.fromkeys(filter(None, (audit_error, cleanup_error, *(snap.reason for snap in snapshots))))
    incomplete = bool(reasons or opaque or after is None or any(snap.incomplete for snap in snapshots))
    kinds: list[str] = []
    for snap in snapshots:
        if snap.reason_kind:
            kinds.append(snap.reason_kind)
        elif snap.incomplete and snap.reason:
            kinds.append("error")
    if opaque:
        kinds.append("read_error")
    if cleanup_error:
        kinds.append("error")
    if audit_error:
        kinds.append("stopped" if "interrupted" in audit_error else "error")
    if after is None and incomplete and not kinds:
        kinds.append("error")
    head_changed = False
    root_changed = False
    if before is not None and after is not None:
        left, right = before.records, after.records
        root_changed = after.missing_root and not before.missing_root
        if strategy == "git" and before.git_root is not None and after.git_root is not None:
            root_changed |= before.git_root != after.git_root
            head_changed = before.head is not None and after.head is not None and before.head != after.head
        for path in sorted(left.keys() | right.keys() | after.head_paths.keys()):
            if path in after.head_paths:
                changes[after.head_paths[path]].append(path)
                continue
            if not _visible(path, opaque):
                continue
            if (path not in left and before.reason) or (path not in right and after.reason):
                continue
            if root_changed and after.missing_root:
                kind = "deleted"
            elif strategy == "git":
                kind = _git_change(left.get(path), right.get(path))
            elif path not in left:
                kind = "created"
            elif path not in right:
                kind = "deleted"
            else:
                kind = "modified" if _record_changed(left[path], right[path]) else None
            if kind:
                changes[kind].append(path)
    # * Git accepts filenames with arbitrary bytes on POSIX. Reports still need to be valid UTF-8.
    for key, paths in changes.items():
        changes[key] = [path.encode("utf-8", errors="backslashreplace").decode("utf-8") for path in paths]
    changed = head_changed or root_changed or any(changes[key] for key in ("created", "modified", "deleted"))
    # * An incomplete cause outranks confirmed changes so the machine-readable cause stays visible.
    reason_kind = _primary_reason_kind(kinds) or ("changed" if changed else "")
    return dict(changes, strategy=strategy, status="changed" if changed else "incomplete" if incomplete else "clean",
                reason=", ".join(reasons) or ("workspace paths could not be read" if opaque else ""),
                reason_kind=reason_kind,
                incomplete=incomplete, hashed=sum(snap.hashed for snap in snapshots),
                metadata=sum(snap.metadata for snap in snapshots), head_changed=head_changed, root_changed=root_changed)


def _preview_integrity(full: dict[str, Any]) -> dict[str, Any]:
    counts = {key: len(full.get(key, [])) for key in ("created", "modified", "deleted", "unreadable")}
    shown = {key: full[key][:20] for key, count in counts.items() if count}
    details = {key: full[key] for key in ("strategy", "reason", "head_changed", "root_changed",
                                         "concurrent_read_write_in_same_cwd",
                                         "concurrent_parent_activity_in_same_cwd") if full.get(key)}
    return dict(shown, **details, status=full["status"], counts=counts, incomplete=full["incomplete"],
                reason_kind=full.get("reason_kind", ""),
                truncated=any(count > 20 for count in counts.values()))


class _AuditGroup:
    """Shared before/after snapshot state for calls in one workspace group."""

    def __init__(self, state: Any) -> None:
        self.root = Path(state.cwd)
        self.states: list[Any] = []
        self.before: _Snapshot | None = None
        self.after: _Snapshot | None = None
        self.error = ""
        self.timeout_s: float | None = getattr(state, "audit_timeout_s", None)
        self.concurrent_writer = False
        self.concurrent_parent = False
        self.artifacts: set[Path] = set()

    @property
    def mixed(self) -> bool:
        return any(s.mode in ("read_only", "no_tools") for s in self.states) and any(
            s.mode == "read_write" for s in self.states)
