"""Subagent run-directory observation and ACP progress parsing. Standard library only, Python 3.12+.

The module owns bounded ownership checks for AgentRelay run directories and the RawProgress/AcpProgress
parsers. The subagent facade keeps the historical names as aliases and owns process lifecycle and reports.
"""
from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Generator

try:
    from . import job_tree, subagent_audit as _audit
except ImportError:
    import job_tree
    import subagent_audit as _audit

_RUN_SCAN_BATCH = 4096
_ACP_HEADER_BYTES = 512 * 1024
_ACP_READ_BYTES = 256 * 1024
_ACP_MAX_TOOLS = 8192
_OWNER_CLOCK_SLACK_NS = 2_000_000_000
_NESTED_PROGRESS = "freehand-progress"
_INHERITED_TEMP = "FREEHAND_INHERITED_RELAY_TEMP"
_MAX_SEQUENCE = 2**63 - 1
_WRITE_INTERVAL_S = 0.25


def _regular_file(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    # * A symlink or junction is a redirect. A cloud or compressed reparse point can still be a regular file.
    return stat.S_ISREG(info.st_mode) and not _audit._is_link(info)


def _direct_child(path: Path, root: Path) -> bool:
    """True when path's parent is root. Symlinks and junctions in the parent are not resolved."""
    parent = os.path.normcase(os.path.abspath(os.path.normpath(os.fspath(path.parent))))
    base = os.path.normcase(os.path.abspath(os.path.normpath(os.fspath(root))))
    return parent == base


def _pid_matches(path: Path, pid: bytes) -> bool:
    """True when the file's whole contents are exactly this pid. A longer file is not a prefix match."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    descriptor = os.open(path, flags)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or _audit._is_link(info):
            return False
        blob = os.read(descriptor, len(pid) + 8)
        rest = os.read(descriptor, 1)
    finally:
        os.close(descriptor)
    return not rest and blob.strip() == pid


def _run_dir(value: Any, root: Path) -> Path | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        path = Path(value)
        if not path.is_absolute() or path.name in ("", ".", "..") or not _direct_child(path, root):
            return None
        path = root / path.name
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode) and not _audit._is_link(info):
            return path
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def _owns_run(run: Path, attempt: dict[str, Any], ended_ns: int) -> bool:
    try:
        owner = run / "owner.pid"
        info = owner.lstat()
        low = attempt["started_ns"] - _OWNER_CLOCK_SLACK_NS
        return (stat.S_ISREG(info.st_mode) and not _audit._is_link(info)
                and low <= info.st_mtime_ns <= ended_ns + _OWNER_CLOCK_SLACK_NS
                and _pid_matches(owner, str(attempt["pid"]).encode("ascii")))
    except (KeyError, OSError):
        return False


def _scan_run_dirs(root: Path, attempt: dict[str, Any], *, batch: int = 0) -> Generator[Path | None, None, None]:
    # * Yield between live polls, but never bind a candidate until the entire scan proves it unique.
    if "pid" not in attempt or "started_ns" not in attempt or "ended_ns" not in attempt:
        return
    match = None
    with os.scandir(root) as entries:
        for index, entry in enumerate(entries):
            if batch and index and index % batch == 0:
                yield None
            if not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[a-f0-9]{8}", entry.name):
                continue
            run = _run_dir(entry.path, root)
            if run is not None and _owns_run(run, attempt, attempt["ended_ns"]):
                if match is not None:
                    return
                match = run
    if match is not None:
        yield match


def _owned_run_dir(root: Path, attempt: dict[str, Any]) -> Path | None:
    # * An interrupted relay may have written raw logs without finishing its report.
    return next(_scan_run_dirs(root, attempt), None)


def mark_shell_inheritance(env: dict[str, str]) -> None:
    """Shell descendants share scratch space, not ownership of the relay's progress files."""
    env.pop(_INHERITED_TEMP, None)
    directory = env.get("AGENTRELAY_TEMP")
    if directory and os.path.isabs(directory) and Path(directory) == Path(os.environ.get("AGENTRELAY_TEMP", "")):
        env[_INHERITED_TEMP] = directory


class ProgressPublisher:
    """Share one sequence and write budget across the delegated Freehand run's workers."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self.jobs = job_tree.Registry(path.with_name(job_tree.FILENAME), _WRITE_INTERVAL_S)
        self._lock = threading.Lock()
        self._sequence = 0
        self._next_write = -float("inf")

    @classmethod
    def from_relay(cls) -> ProgressPublisher | None:
        directory = Path(os.environ.get("AGENTRELAY_TEMP", ""))
        if not directory.is_absolute() or directory.name != "tmp":
            return None
        # * A new relay attempt can inherit the shell marker but gets its own directory.
        if directory == Path(os.environ.get(_INHERITED_TEMP, "")):
            return None
        try:
            # * An isolated runtime can inherit a different relay's temporary directory.
            if directory.is_dir() and directory.parent.parent.samefile(Path(tempfile.gettempdir()) / "agent-runs"):
                return cls(directory / _NESTED_PROGRESS)
        except (OSError, ValueError):
            pass
        return None

    def publish(self, now: float) -> None:
        # * Concurrent observations coalesce. No worker waits for another job's file I/O.
        if not self._lock.acquire(blocking=False):
            return
        try:
            if now < self._next_write or self._sequence >= _MAX_SEQUENCE:
                return
            self._next_write = now + _WRITE_INTERVAL_S
            self._sequence += 1
            # * A single binary write with a final newline lets readers reject partial records without
            # * staging files or retrying replacement against an open Windows reader.
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
            fd = os.open(self._path, flags, 0o600)
            try:
                os.write(fd, f"{self._sequence}\n".encode("ascii"))
            finally:
                os.close(fd)
        except (OSError, ValueError):
            # * A missing or busy relay directory must never affect the worker or its deadlines.
            pass
        finally:
            self._lock.release()


def _nested_sequence(run: Path) -> int:
    path = run / "tmp" / _NESTED_PROGRESS
    try:
        if _regular_file(path):
            with path.open("rb", buffering=0) as stream:
                raw = stream.read(64)
            if re.fullmatch(rb"[1-9][0-9]*\n", raw):
                sequence = int(raw)
                if sequence <= _MAX_SEQUENCE:
                    return sequence
    except (OSError, ValueError):
        pass
    return 0


class _RunProgress:
    """Bind observations to one live relay attempt, independently of its eventual report."""

    def __init__(self) -> None:
        self.run: Path | None = None
        self.tree: dict[str, Any] | None = None
        self._scan: Generator[Path | None, None, None] | None = None

    def close(self) -> None:
        if self._scan is not None:
            self._scan.close()
            self._scan = None

    def live_run(self, attempt: dict[str, Any]) -> Path | None:
        if "pid" not in attempt or "ended_ns" in attempt:
            return None
        root = (Path(tempfile.gettempdir()) / "agent-runs").resolve(strict=True)
        if self.run is None:
            if self._scan is None:
                self._scan = _scan_run_dirs(root, dict(attempt, ended_ns=time.time_ns()), batch=_RUN_SCAN_BATCH)
            try:
                self.run = next(self._scan)
            except StopIteration:
                self._scan = None
                return None
        run = self.run
        if run is None or _run_dir(str(run), root) != run:
            return None
        return run if _owns_run(run, attempt, time.time_ns()) else None


class RawProgress(_RunProgress):
    """Observe stream growth and, for Freehand only, measured progress of its descendants."""

    def __init__(self, *, freehand: bool = False) -> None:
        super().__init__()
        self.sizes: dict[str, int] = {}
        self._sequence = 0 if freehand else None

    def poll(self, attempt: dict[str, Any]) -> bool:
        try:
            run = self.live_run(attempt)
        except (OSError, RuntimeError, ValueError):
            run = None
        if run is None:
            self.tree = None
            return False
        advanced = False
        for name in ("stdout.txt", "stderr.txt"):
            try:
                path = run / name
                if not _regular_file(path):
                    continue
                # * Query an open handle. Windows directory metadata can lag an active writer.
                with path.open("rb") as stream:
                    size = os.fstat(stream.fileno()).st_size
            except OSError:
                continue
            if size > self.sizes.get(name, 0):
                self.sizes[name] = size
                advanced = True
        if self._sequence is not None:
            # * Consume both signals in the same poll even when a stream also grows.
            sequence = _nested_sequence(run)
            if sequence > self._sequence:
                self._sequence = sequence
                advanced = True
            # * A snapshot explains a wait, never advances it. Reuse this poll's verified attempt only.
            path = run / "tmp" / job_tree.FILENAME
            try:
                self.tree = job_tree.read(path) if _regular_file(path) else None
            except OSError:
                self.tree = None
        return advanced


class AcpProgress(_RunProgress):
    """Read a bounded slice of an owned relay stream, retaining only protocol identity and tool stages."""

    def __init__(self, session: str | None) -> None:
        super().__init__()
        self.session = session
        self.initialized = False
        self.identity: tuple[int, int] | None = None
        self.offset = 0
        self.partial = b""
        self.discard = False
        self.stages: dict[str, int] = {}

    def _advances(self, raw: bytes) -> bool:
        try:
            msg = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            return False
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return False
        if self.session is None:
            # * Session notifications cannot establish the identity of a newly created session.
            result = msg.get("result")
            if ("method" not in msg and "error" not in msg and type(msg.get("id")) is int
                    and isinstance(result, dict)):
                if msg["id"] == 1 and result.get("protocolVersion") == 1:
                    self.initialized = True
                elif self.initialized and msg["id"] == 2:
                    candidate = result.get("sessionId")
                    if isinstance(candidate, str) and candidate.strip() and len(candidate) <= 1024:
                        self.session = candidate
            return False
        params = msg.get("params")
        if ("id" in msg or msg.get("method") != "session/update" or not isinstance(params, dict)
                or params.get("sessionId") != self.session):
            return False
        update = params.get("update")
        if not isinstance(update, dict):
            return False
        kind = update.get("sessionUpdate")
        if kind in ("agent_message_chunk", "agent_thought_chunk"):
            content = update.get("content")
            return (isinstance(content, dict) and content.get("type") == "text"
                    and isinstance(content.get("text"), str) and bool(content["text"]))
        key, status = update.get("toolCallId"), update.get("status")
        if (kind not in ("tool_call", "tool_call_update") or not isinstance(key, str) or not key.strip()
                or len(key) > 1024 or (len(self.stages) >= _ACP_MAX_TOOLS and key not in self.stages)):
            return False
        if not status and kind == "tool_call":
            status = "pending"
        if not isinstance(status, str):
            return False
        rank = {"pending": 1, "in_progress": 2, "completed": 3, "failed": 3}.get(status, 0)
        if rank <= self.stages.get(key, 0):
            return False
        self.stages[key] = rank
        return True

    def _read(self, attempt: dict[str, Any]) -> bytes:
        run = self.live_run(attempt)
        if run is None:
            return b""
        path = run / "stdout.txt"
        if not _regular_file(path):
            return b""
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags)
        try:
            info = os.fstat(fd)
            identity = (info.st_dev, info.st_ino)
            if (not stat.S_ISREG(info.st_mode) or _audit._is_link(info) or not os.path.samestat(info, path.lstat())
                    or self.identity not in (None, identity) or info.st_size <= self.offset):
                return b""
            self.identity = identity
            os.lseek(fd, self.offset, os.SEEK_SET)
            return os.read(fd, _ACP_READ_BYTES)
        finally:
            os.close(fd)

    def poll(self, attempt: dict[str, Any]) -> bool:
        try:
            data = self._read(attempt)
        except (OSError, RuntimeError, ValueError):
            # * A missing or unreadable observation never aborts a real request or extends its idle window.
            return False
        if not data:
            return False
        self.offset += len(data)
        lines = (self.partial + data).split(b"\n")
        self.partial = lines.pop()
        advanced = False
        for raw in lines:
            if not self.discard and len(raw) <= _ACP_READ_BYTES:
                advanced |= self._advances(raw)
            self.discard = False
        if len(self.partial) > _ACP_READ_BYTES:
            self.partial, self.discard = b"", True
        return advanced


def _acp_progress(value: Any) -> dict[str, Any] | None:
    """Keep protocol coordinates only. Never expose provider content from the raw logs."""
    if not isinstance(value, dict) or value.get("phase") not in ("encode", "write", "await_response", "drain"):
        return None
    if value.get("method") not in ("initialize", "session/list", "session/new", "session/resume",
                                    "session/set_config_option", "session/set_mode", "session/prompt", "session/close"):
        return None
    if (type(value.get("request_id")) is not int or not 1 <= value["request_id"] <= 2**31 - 1
            or type(value.get("prompt_written")) is not bool):
        return None
    return {key: value[key] for key in ("phase", "method", "request_id", "prompt_written")}


def _acp_setup_session(path: Path) -> str | None:
    """Read only the bounded initialize/new exchange. A notification cannot establish session identity."""
    if not _regular_file(path):
        return None
    remaining = _ACP_HEADER_BYTES
    initialized = False
    with path.open("rb") as source:
        while remaining > 0:
            raw = source.readline(remaining)
            if not raw.endswith(b"\n"):
                break
            remaining -= len(raw)
            message = json.loads(raw.decode("utf-8"))
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                break
            if "method" in message:
                continue
            result = message.get("result")
            if "error" in message or not isinstance(result, dict) or type(message.get("id")) is not int:
                break
            if not initialized and message["id"] == 1 and result.get("protocolVersion") == 1:
                initialized = True
                continue
            if initialized and message["id"] == 2:
                session_id = result.get("sessionId")
                if isinstance(session_id, str) and re.fullmatch(r"[a-zA-Z0-9._-]{1,1024}", session_id):
                    return session_id
            break
    return None


def _read_acp_progress(run: Path) -> dict[str, Any] | None:
    try:
        snapshot = run / "acp-progress.json"
        if _regular_file(snapshot):
            with snapshot.open("rb") as source:
                raw = source.read(4097)
                if len(raw) <= 4096:
                    return _acp_progress(json.loads(raw))
    except (OSError, ValueError, RecursionError):
        pass
    return None
