#!/usr/bin/env python3
"""Opt-in profiler for Freehand workspace audit phases on isolated fixtures.

This tool is a maintained benchmark, not production telemetry. It imports the real production audit
functions from ``freehand.runtime.subagent_audit`` through the ``freehand.runtime.subagent`` facade, builds
temporary Git and non-Git fixtures, and wraps real production functions in-process only while measuring.
Wrappers and any deadline override are restored after measurement; no production file is modified and no
model or network call is made.

Reproducible command from the repository root on Windows (isolated state, no live ``~/.freehand``):

    $env:UV_PROJECT_ENVIRONMENT = Join-Path $PWD ".ci_cache\\venv313"
    $env:FREEHAND_CHROME = Join-Path $env:LOCALAPPDATA "ms-playwright\\chromium-1243\\chrome-win64\\chrome.exe"
    $env:FREEHAND_HOME = Join-Path $env:AGENTRELAY_TEMP ("fh_" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Force -Path $env:FREEHAND_HOME | Out-Null
    & uv run --no-sync python tools/subagent_audit_profile.py `
        --workdir "$env:AGENTRELAY_TEMP\\audit_profile_<unique>" --keep --runs 3

When ``AGENTRELAY_TEMP`` is set this tool requires ``--keep`` and keeps all created fixture files under a
unique directory in that folder because nothing inside ``AGENTRELAY_TEMP`` may be deleted. Outside
AgentRelay, ``--workdir DIR`` uses an empty or new directory and the tool deletes only fixture files it
created on exit unless ``--keep`` is passed. Default runs use an original single-user threat model and
the current production ``AUDIT_MAX_SECONDS`` deadline and ``subagent.audit_timeout_s`` default (30 s) with
the production four-slot supervision.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import stat
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from freehand.runtime import subagent, subagent_audit

# * User-customizable defaults live here. Keep default fixtures bounded (~50 MiB Git, ~30 MiB non-Git).
FIXTURE_DEFAULTS: dict[str, Any] = {
    "runs": 3,
    "git_clean_files": 480,
    "git_clean_file_kib": 64,
    "git_clean_big_files": 2,
    "git_clean_big_kib": 1024,
    "git_clean_over_files": 1,
    "git_clean_over_kib": 1040,
    "git_dirty_files": 4,
    "git_dirty_kib": 16,
    "git_dirty_large_files": 1,
    "git_dirty_large_kib": 8192,
    "git_dirty_over_files": 1,
    "git_dirty_over_kib": 8200,
    "git_staged_files": 2,
    "git_staged_kib": 8,
    "git_staged_new_files": 1,
    "git_staged_new_kib": 4,
    "git_untracked_files": 6,
    "git_untracked_kib": 4,
    "git_transition_files": 24,
    "git_transition_file_kib": 4,
    "non_git_small_files": 2000,
    "non_git_file_kib": 4,
    "non_git_medium_files": 8,
    "non_git_medium_kib": 1280,
    "opaque_files_per_dir": 20,
}

AUDIT_THREAD_NAME = "freehand-workspace-audit"

# * Phases marked "inclusive" contain nested phases; leaf phases never double-count their children.
PHASE_NOTES: dict[str, str] = {
    "supervised_scan": "inclusive: production supervisor around one snapshot",
    "scan": "inclusive: one _scan snapshot inside the audit worker",
    "scan_git": "inclusive: Git strategy checks, dirty hashing and Windows clean sampling",
    "scan_metadata": "inclusive: non-Git metadata/hash tree scan",
    "git_root": "inclusive: PATH lookup plus rev-parse workspace check",
    "git_rev_parse_root": "leaf: Git subprocess rev-parse --is-inside-work-tree --show-toplevel",
    "git_head": "leaf: Git subprocess rev-parse --verify --quiet HEAD",
    "git_status": "leaf: Git subprocess status --porcelain=v1 -z -uall",
    "git_ls_files": "leaf: Git subprocess ls-files --cached --stage for clean sampling",
    "git_index_diff": "leaf: Git subprocess diff --cached --raw for staged changes",
    "git_head_diff": "leaf: Git subprocess diff --name-status between HEADs",
    "dirty_hash": "inclusive: dirty/untracked file probes and dirty hashing",
    "hash_file.dirty": "leaf: SHA-256 hashing inside dirty_hash",
    "sample_clean": "inclusive: Windows clean tracked sample (listing, probes, hashing)",
    "sample_clean.probe": "leaf: Windows attribute probes and lstat for one clean candidate",
    "hash_file.sample_clean": "leaf: SHA-256 hashing inside sample_clean",
    "hash_file.metadata": "leaf: SHA-256 hashing inside scan_metadata",
    "hash_file.other": "leaf: SHA-256 hashing outside tracked contexts",
    "integrity": "inclusive: _integrity applies overlap flags and calls _diff",
    "diff": "inclusive: _diff compares before/after snapshots and builds the integrity report",
}

PHASE_DISPLAY_ORDER = [
    "supervised_scan",
    "scan",
    "scan_git",
    "git_root",
    "git_rev_parse_root",
    "git_head",
    "git_status",
    "git_head_diff",
    "git_index_diff",
    "dirty_hash",
    "hash_file.dirty",
    "sample_clean",
    "git_ls_files",
    "sample_clean.probe",
    "hash_file.sample_clean",
    "scan_metadata",
    "hash_file.metadata",
    "integrity",
    "diff",
    "hash_file.other",
]

GIT_ENV_STRIP = {
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_PREFIX",
    "GIT_LITERAL_PATHSPECS",
    "GIT_GLOB_PATHSPECS",
    "GIT_NOGLOB_PATHSPECS",
    "GIT_ICASE_PATHSPECS",
}

GIT_LOCAL_CONFIG = (
    ("user.name", "Audit Profile"),
    ("user.email", "audit-profile@example.invalid"),
    ("core.autocrlf", "false"),
    ("core.safecrlf", "false"),
    ("core.fsmonitor", "false"),
    ("commit.gpgsign", "false"),
    ("gc.auto", "0"),
)

OPAQUE_DIR_NAMES = (
    ".venv",
    "node_modules",
    ".ci_cache",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "__pycache__",
    ".cache",
    "target",
    "dist",
    "build",
)


class Recorder:
    """Thread-safe phase timing accumulator active only for one measured run."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._samples: dict[str, list[float]] = {}
        self._errors: dict[str, int] = {}
        self.open = True

    def record(self, phase: str, seconds: float, error: bool = False) -> None:
        if not self.open:
            return
        with self._lock:
            self._samples.setdefault(phase, []).append(seconds)
            if error:
                self._errors[phase] = self._errors.get(phase, 0) + 1

    def close(self) -> None:
        self.open = False

    def snapshot(self) -> tuple[dict[str, list[float]], dict[str, int]]:
        with self._lock:
            return ({key: list(values) for key, values in self._samples.items()}, dict(self._errors))


_ACTIVE_RECORDER: Recorder | None = None
_CONTEXT = threading.local()


def _span(phase: str, func: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    recorder = _ACTIVE_RECORDER
    started = time.perf_counter()
    failed = False
    try:
        return func(*args, **kwargs)
    except BaseException:
        failed = True
        raise
    finally:
        if recorder is not None:
            recorder.record(phase, time.perf_counter() - started, failed)


def _span_context(phase: str, context: str, func: Callable[..., Any], args: tuple[Any, ...],
                  kwargs: dict[str, Any]) -> Any:
    recorder = _ACTIVE_RECORDER
    stack = getattr(_CONTEXT, "stack", None)
    if stack is None:
        stack = []
        _CONTEXT.stack = stack
    stack.append(context)
    started = time.perf_counter()
    failed = False
    try:
        return func(*args, **kwargs)
    except BaseException:
        failed = True
        raise
    finally:
        stack.pop()
        if recorder is not None:
            recorder.record(phase, time.perf_counter() - started, failed)


def _git_phase(args: tuple[Any, ...]) -> str:
    words = [item for item in args[2:] if isinstance(item, str)]
    if not words:
        return "git_other"
    if words[0] == "rev-parse":
        return "git_head" if "--verify" in words else "git_rev_parse_root"
    if words[0] == "status":
        return "git_status"
    if words[0] == "ls-files":
        return "git_ls_files"
    if words[0] == "diff":
        if words[1:2] == ["--cached"]:
            return "git_index_diff"
        if words[1:2] == ["--name-status"]:
            return "git_head_diff"
        return "git_diff_other"
    return "git_other"


def _wrap_git(original: Callable[..., Any]) -> Callable[..., Any]:
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        return _span(_git_phase(args), original, args, kwargs)
    return wrapper


def _wrap_hash_file(original: Callable[..., Any]) -> Callable[..., Any]:
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        stack = getattr(_CONTEXT, "stack", None)
        context = stack[-1] if stack else "other"
        return _span(f"hash_file.{context}", original, args, kwargs)
    return wrapper


def _span_factory(phase: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def factory(original: Callable[..., Any]) -> Callable[..., Any]:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            return _span(phase, original, args, kwargs)
        return wrapper
    return factory


def _context_factory(phase: str, context: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def factory(original: Callable[..., Any]) -> Callable[..., Any]:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            return _span_context(phase, context, original, args, kwargs)
        return wrapper
    return factory


def _wrapper_specs() -> dict[tuple[Any, str], Callable[[Callable[..., Any]], Callable[..., Any]]]:
    return {
        (subagent_audit, "_git"): _wrap_git,
        (subagent_audit, "_git_root"): _span_factory("git_root"),
        (subagent_audit, "_git_file"): _context_factory("dirty_hash", "dirty"),
        (subagent_audit, "_clean_file_info"): _span_factory("sample_clean.probe"),
        (subagent_audit, "_sample_clean_git"): _context_factory("sample_clean", "sample_clean"),
        (subagent_audit, "_scan_metadata"): _context_factory("scan_metadata", "metadata"),
        (subagent_audit, "_hash_file"): _wrap_hash_file,
        (subagent_audit, "_scan_git"): _span_factory("scan_git"),
        (subagent_audit, "_scan"): _span_factory("scan"),
        (subagent_audit, "_supervised_scan"): _span_factory("supervised_scan"),
        (subagent_audit, "_diff"): _span_factory("diff"),
        (subagent, "_integrity"): _span_factory("integrity"),
    }


def install_wrappers() -> dict[tuple[Any, str], Any]:
    originals: dict[tuple[Any, str], Any] = {}
    for (module, name), factory in _wrapper_specs().items():
        original = getattr(module, name)
        originals[(module, name)] = original
        setattr(module, name, factory(original))
    return originals


def restore_wrappers(originals: dict[tuple[Any, str], Any]) -> None:
    for (module, name), original in originals.items():
        setattr(module, name, original)


def _git_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key.upper() not in GIT_ENV_STRIP}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    return env


def _run_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    proc = subprocess.run(
        ["git", "-C", str(repo), "--no-optional-locks", "--no-pager", "-c", "commit.gpgsign=false", *args],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_git_env(), check=False,
    )
    if check and proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"git {' '.join(args)} failed with code {proc.returncode}: {detail}")
    return proc


def _git_version() -> str:
    try:
        proc = subprocess.run(["git", "--version"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return "unavailable"
    if proc.returncode != 0:
        return "unavailable"
    text = proc.stdout.decode("utf-8", "replace").strip()
    prefix = "git version "
    if text.lower().startswith(prefix):
        text = text[len(prefix):]
    return text or "unavailable"


def _init_git_repo(path: Path) -> None:
    _run_git(path, "init", "-q", "-b", "main")
    for key, value in GIT_LOCAL_CONFIG:
        _run_git(path, "config", key, value)


def write_pattern(path: Path, size: int, seed: str) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    block = hashlib.sha256(seed.encode("utf-8")).digest() * 2048
    remaining = size
    with path.open("wb") as handle:
        while remaining > 0:
            piece = block if remaining >= len(block) else block[:remaining]
            handle.write(piece)
            remaining -= len(piece)
    return size


def build_git_fixture(path: Path, args: argparse.Namespace) -> dict[str, Any]:
    if shutil.which("git") is None:
        raise RuntimeError("git executable not found on PATH; the Git fixture requires git")
    path.mkdir(parents=True, exist_ok=False)
    created_files = 0
    cumulative_bytes = 0

    def add_file(relative: str, size: int, seed: str) -> None:
        nonlocal created_files, cumulative_bytes
        cumulative_bytes += write_pattern(path / relative, size, seed)
        created_files += 1

    def rewrite(relative: str, size: int, seed: str) -> None:
        nonlocal cumulative_bytes
        cumulative_bytes += write_pattern(path / relative, size, seed)

    clean_small = args.git_clean_files
    for index in range(clean_small):
        if index == 0:
            relative = "clean/special dir/file with space (v1).txt"
        else:
            relative = f"clean/d{index % 16:02d}/small_{index:04d}.bin"
        add_file(relative, args.git_clean_file_kib * 1024, f"clean-small-{index}")
    for index in range(args.git_clean_big_files):
        add_file(f"clean/big_{index}.bin", args.git_clean_big_kib * 1024, f"clean-big-{index}")
    for index in range(args.git_clean_over_files):
        add_file(f"clean/over_{index}.bin", args.git_clean_over_kib * 1024, f"clean-over-{index}")

    dirty_small = [f"src/small_{index}.txt" for index in range(args.git_dirty_files)]
    dirty_small_kib = args.git_dirty_kib
    for relative in dirty_small:
        add_file(relative, dirty_small_kib * 1024, f"dirty-small-base-{relative}")

    dirty_large = [f"src/large_{index}.bin" for index in range(args.git_dirty_large_files)]
    large_bytes = args.git_dirty_large_kib * 1024
    large_base = large_bytes - 1024 if large_bytes > 1024 else large_bytes + 1024
    for relative in dirty_large:
        add_file(relative, large_base, f"dirty-large-base-{relative}")

    dirty_over = [f"src/over_{index}.bin" for index in range(args.git_dirty_over_files)]
    over_bytes = args.git_dirty_over_kib * 1024
    over_base = over_bytes - 4096 if over_bytes > 4096 else over_bytes + 4096
    for relative in dirty_over:
        add_file(relative, over_base, f"dirty-over-base-{relative}")

    staged_mod = [f"staged/mod_{index}.txt" for index in range(args.git_staged_files)]
    for relative in staged_mod:
        add_file(relative, args.git_staged_kib * 1024, f"staged-mod-base-{relative}")

    _init_git_repo(path)
    _run_git(path, "add", "-A")
    _run_git(path, "commit", "-q", "-m", "profile fixture initial")

    for relative in dirty_small:
        rewrite(relative, dirty_small_kib * 2048, f"dirty-small-new-{relative}")
    for relative in dirty_large:
        rewrite(relative, large_bytes, f"dirty-large-new-{relative}")
    for relative in dirty_over:
        rewrite(relative, over_bytes, f"dirty-over-new-{relative}")
    for relative in staged_mod:
        rewrite(relative, args.git_staged_kib * 2048, f"staged-mod-new-{relative}")
        _run_git(path, "add", "--", relative)

    staged_new = [f"staged/new_{index}.txt" for index in range(args.git_staged_new_files)]
    for relative in staged_new:
        add_file(relative, args.git_staged_new_kib * 1024, f"staged-new-{relative}")
        _run_git(path, "add", "--", relative)

    untracked = []
    for index in range(args.git_untracked_files):
        if index == 0:
            relative = "notes/sub dir/untracked with space (v1).txt"
        elif index == 1:
            relative = "notes/\u0437\u0430\u043c\u0435\u0442\u043a\u0430 with space.txt"
        else:
            relative = f"notes/untracked_{index}.txt"
        untracked.append(relative)
        add_file(relative, args.git_untracked_kib * 1024, f"untracked-{index}")

    tracked_listing = _run_git(path, "ls-files", "-z")
    tracked_entries = tracked_listing.stdout.count(b"\0")
    clean_hashed_bytes = (
        args.git_clean_files * args.git_clean_file_kib * 1024
        + args.git_clean_big_files * args.git_clean_big_kib * 1024
    )
    params = {
        "clean_files": args.git_clean_files,
        "clean_file_kib": args.git_clean_file_kib,
        "clean_big_files": args.git_clean_big_files,
        "clean_big_kib": args.git_clean_big_kib,
        "clean_over_files": args.git_clean_over_files,
        "clean_over_kib": args.git_clean_over_kib,
        "dirty_files": args.git_dirty_files,
        "dirty_kib": args.git_dirty_kib,
        "dirty_large_files": args.git_dirty_large_files,
        "dirty_large_kib": args.git_dirty_large_kib,
        "dirty_over_files": args.git_dirty_over_files,
        "dirty_over_kib": args.git_dirty_over_kib,
        "staged_files": args.git_staged_files,
        "staged_kib": args.git_staged_kib,
        "staged_new_files": args.git_staged_new_files,
        "staged_new_kib": args.git_staged_new_kib,
        "untracked_files": args.git_untracked_files,
        "untracked_kib": args.git_untracked_kib,
    }
    return {
        "path": str(path),
        "params": params,
        "files_created": created_files,
        "bytes_written": cumulative_bytes,
        "tracked_entries": tracked_entries,
        "clean_sample_entry_limit": subagent._GIT_CLEAN_MAX_PATHS,
        "tracked_entries_within_clean_sample_limit": tracked_entries <= subagent._GIT_CLEAN_MAX_PATHS,
        "estimated_clean_hashed_bytes": min(clean_hashed_bytes, subagent.AUDIT_MAX_HASH_TOTAL_BYTES),
        "status_rows_expected": len(dirty_small) + len(dirty_large) + len(dirty_over) + len(staged_mod)
        + len(staged_new) + len(untracked),
    }


def build_git_transition_fixture(path: Path, args: argparse.Namespace) -> dict[str, Any]:
    if shutil.which("git") is None:
        raise RuntimeError("git executable not found on PATH; the Git fixture requires git")
    path.mkdir(parents=True, exist_ok=False)
    count = max(1, args.git_transition_files)
    file_bytes = args.git_transition_file_kib * 1024
    files = [f"trans/d{index % 4:02d}/file_{index:03d}.bin" for index in range(count)]
    created_files = 0
    bytes_written = 0
    for index, relative in enumerate(files):
        bytes_written += write_pattern(path / relative, file_bytes, f"trans-base-{index}")
        created_files += 1
    _init_git_repo(path)
    _run_git(path, "add", "-A")
    _run_git(path, "commit", "-q", "-m", "transition base")
    head_before = _run_git(path, "rev-parse", "HEAD").stdout.decode("ascii").strip()
    modified = files[: min(3, count)]
    for index, relative in enumerate(modified):
        bytes_written += write_pattern(path / relative, file_bytes + 1024, f"trans-modified-{index}")
    added = [f"trans/added_{index}.txt" for index in range(2)]
    for index, relative in enumerate(added):
        bytes_written += write_pattern(path / relative, 2048, f"trans-added-{index}")
        created_files += 1
    deleted = files[-1] if count > len(modified) else None
    if deleted is not None:
        (path / deleted).unlink()
    _run_git(path, "add", "-A")
    _run_git(path, "commit", "-q", "-m", "transition next")
    head_after = _run_git(path, "rev-parse", "HEAD").stdout.decode("ascii").strip()
    params = {
        "files": count,
        "file_kib": args.git_transition_file_kib,
        "modified": len(modified),
        "created": len(added),
        "deleted": 1 if deleted is not None else 0,
    }
    return {
        "path": str(path),
        "params": params,
        "head_before": head_before,
        "head_after": head_after,
        "files_created": created_files,
        "bytes_written": bytes_written,
        "checkouts_outside_timing": True,
    }


def build_non_git_fixture(path: Path, args: argparse.Namespace) -> dict[str, Any]:
    path.mkdir(parents=True, exist_ok=False)
    if shutil.which("git") is not None:
        probe = _run_git(path, "rev-parse", "--is-inside-work-tree", check=False)
        if probe.returncode == 0 and probe.stdout.strip() == b"true":
            raise RuntimeError("non-Git fixture is inside a Git worktree; pass --workdir outside Git")
    created_files = 0
    bytes_written = 0

    def add_file(relative: str, size: int, seed: str) -> None:
        nonlocal created_files, bytes_written
        bytes_written += write_pattern(path / relative, size, seed)
        created_files += 1

    total_small = args.non_git_small_files
    buckets = 200
    for index in range(total_small):
        if index == 0:
            relative = "loose/\u0444\u0430\u0439\u043b with space (v1).bin"
        else:
            bucket = index % buckets
            top = bucket // 5
            sub = bucket % 5
            relative = f"d{top:02d}/s{sub}/f_{index:05d}.bin"
        add_file(relative, args.non_git_file_kib * 1024, f"non-git-small-{index}")
    add_file("loose/empty.txt", 0, "non-git-empty")
    add_file("loose/.hidden-note.txt", 128, "non-git-hidden")
    limit = subagent.AUDIT_MAX_HASH_FILE_BYTES
    add_file("boundary/exact-1mib.bin", limit, "non-git-exact-limit")
    add_file("boundary/above-1mib.bin", limit + 1, "non-git-above-limit")
    for index in range(args.non_git_medium_files):
        add_file(f"assets/medium_{index}.bin", args.non_git_medium_kib * 1024, f"non-git-medium-{index}")
    for name in OPAQUE_DIR_NAMES:
        for index in range(args.opaque_files_per_dir):
            add_file(f"{name}/payload/file_{index:03d}.bin", 1024, f"opaque-{name}-{index}")
    params = {
        "small_files": args.non_git_small_files,
        "file_kib": args.non_git_file_kib,
        "medium_files": args.non_git_medium_files,
        "medium_kib": args.non_git_medium_kib,
        "opaque_dirs": list(OPAQUE_DIR_NAMES),
        "opaque_files_per_dir": args.opaque_files_per_dir,
        "boundary_files": {"at_limit_bytes": limit, "above_limit_bytes": limit + 1},
        "special_entries": ["loose/empty.txt", "loose/.hidden-note.txt",
                            "loose/\u0444\u0430\u0439\u043b with space (v1).bin"],
    }
    return {
        "path": str(path),
        "params": params,
        "files_created": created_files,
        "bytes_written": bytes_written,
        "inside_git_worktree": False,
    }


class _ProfileAgent:
    def _check_cancel(self) -> None:
        return None


def _join_audit_workers(timeout_s: float = 5.0) -> int:
    current = threading.current_thread()
    deadline = time.monotonic() + timeout_s
    pending = [thread for thread in threading.enumerate()
               if thread.name == AUDIT_THREAD_NAME and thread is not current]
    for thread in pending:
        thread.join(max(0.0, deadline - time.monotonic()))
    return sum(1 for thread in pending if thread.is_alive())


def _snapshot_summary(snapshot: Any) -> dict[str, Any]:
    if snapshot is None:
        return {"present": False}
    return {
        "present": True,
        "strategy": snapshot.strategy,
        "incomplete": bool(snapshot.incomplete),
        "reason": snapshot.reason,
        "entries": snapshot.entries,
        "hashed": snapshot.hashed,
        "metadata": snapshot.metadata,
        "hash_bytes": snapshot.hash_bytes,
        "unreadable_count": len(snapshot.unreadable),
        "record_count": len(snapshot.records),
        "clean_hash_count": len(snapshot.clean_hashes),
        "head_path_count": len(snapshot.head_paths),
        "head": snapshot.head,
        "missing_root": bool(snapshot.missing_root),
    }


def _phase_summary(samples: dict[str, list[float]], errors: dict[str, int]) -> dict[str, dict[str, Any]]:
    summary: dict[str, dict[str, Any]] = {}
    for phase in sorted(samples):
        values = [value * 1000.0 for value in samples[phase]]
        summary[phase] = {
            "calls": len(values),
            "total_ms": round(sum(values), 3),
            "max_ms": round(max(values), 3),
            "p50_ms": round(statistics.median(values), 3),
            "mean_ms": round(statistics.fmean(values), 3),
            "errors": errors.get(phase, 0),
        }
    return summary


def _run_audit_once(root: Path, fixture: str, run_index: int, between: Callable[[], None] | None = None,
                    ) -> tuple[dict[str, Any], dict[str, list[float]], dict[str, int]]:
    global _ACTIVE_RECORDER
    recorder = Recorder()
    _ACTIVE_RECORDER = recorder
    state = subagent._Call()
    state.cwd = str(root)
    state.mode = "read_only"
    state.audit_mode = "auto"
    state.attempts = [{"released": True}]
    state.job_id = "job_audit_profile"
    group = subagent._AuditGroup(state)
    state.audit = group
    group.states.append(state)
    agent = _ProfileAgent()
    exclude: set[Path] = set()
    try:
        before_started = time.perf_counter()
        subagent.audit_before(agent, [state], exclude)
        before_wall = time.perf_counter() - before_started
        before_join_started = time.perf_counter()
        before_stray = _join_audit_workers()
        before_join = time.perf_counter() - before_join_started
        before_summary = _snapshot_summary(group.before)
        if between is not None:
            between()
        after_started = time.perf_counter()
        subagent.audit_after(agent, [state], exclude)
        after_wall = time.perf_counter() - after_started
        after_join_started = time.perf_counter()
        after_stray = _join_audit_workers()
        after_join = time.perf_counter() - after_join_started
        after_summary = _snapshot_summary(group.after)
        full = subagent._integrity(state, group.after)
        preview = subagent._preview_integrity(full)
    finally:
        recorder.close()
        _ACTIVE_RECORDER = None
    samples, errors = recorder.snapshot()
    supervised = [round(value * 1000.0, 3) for value in samples.get("supervised_scan", [])]
    entry = {
        "run": run_index,
        "fixture": fixture,
        "phases": _phase_summary(samples, errors),
        "snapshots": {
            "before": {
                "wall_ms": round(before_wall * 1000.0, 3),
                "supervised_scan_ms": supervised[0] if len(supervised) > 0 else None,
                "worker_join_ms": round(before_join * 1000.0, 3),
                "stray_workers": before_stray,
                "data": before_summary,
            },
            "after": {
                "wall_ms": round(after_wall * 1000.0, 3),
                "supervised_scan_ms": supervised[1] if len(supervised) > 1 else None,
                "worker_join_ms": round(after_join * 1000.0, 3),
                "stray_workers": after_stray,
                "data": after_summary,
            },
        },
        "integrity": {
            "status": full["status"],
            "incomplete": bool(full["incomplete"]),
            "reason": full["reason"],
            "reason_kind": full.get("reason_kind", ""),
            "strategy": full["strategy"],
            "hashed": full.get("hashed"),
            "metadata": full.get("metadata"),
            "head_changed": bool(full.get("head_changed")),
            "root_changed": bool(full.get("root_changed")),
            "counts": {key: len(full.get(key, [])) for key in ("created", "modified", "deleted", "unreadable")},
            "preview": preview,
        },
    }
    return entry, samples, errors


def _snapshot_aggregate(fixture_runs: list[dict[str, Any]], key: str) -> dict[str, Any]:
    items = [run["snapshots"][key] for run in fixture_runs]
    walls = [item["wall_ms"] for item in items]
    present = [item["data"] for item in items if item["data"].get("present")]
    reasons: dict[str, int] = {}
    for data in present:
        reason = data.get("reason") or ""
        if reason:
            reasons[reason] = reasons.get(reason, 0) + 1
    timeouts = sum(1 for data in present
                   if data.get("incomplete") and data.get("reason") == subagent_audit._AUDIT_TIMEOUT)
    return {
        "present_runs": len(present),
        "walls_ms": [round(value, 3) for value in walls],
        "max_ms": round(max(walls), 3) if walls else 0.0,
        "p50_ms": round(statistics.median(walls), 3) if walls else 0.0,
        "incomplete": sum(1 for data in present if data.get("incomplete")),
        "timeouts": timeouts,
        "reasons": reasons,
        "strategies": sorted({str(data.get("strategy")) for data in present}),
        "hashed": [data.get("hashed") for data in present],
        "records": [data.get("record_count") for data in present],
    }


def _aggregate_fixture(fixture_runs: list[dict[str, Any]], samples: dict[str, list[float]],
                       errors: dict[str, int]) -> dict[str, Any]:
    phases = _phase_summary(samples, errors)
    for phase, stats in phases.items():
        stats["run_totals_ms"] = [
            round(run["phases"][phase]["total_ms"], 3) if phase in run["phases"] else 0.0
            for run in fixture_runs
        ]
    before = _snapshot_aggregate(fixture_runs, "before")
    after = _snapshot_aggregate(fixture_runs, "after")
    statuses = [run["integrity"]["status"] for run in fixture_runs]
    reasons: dict[str, int] = {}
    for run in fixture_runs:
        reason = run["integrity"].get("reason") or ""
        if reason:
            reasons[reason] = reasons.get(reason, 0) + 1
    return {
        "runs": len(fixture_runs),
        "phases": phases,
        "snapshots": {"before": before, "after": after},
        "integrity_statuses": statuses,
        "integrity_incomplete_runs": sum(1 for run in fixture_runs if run["integrity"]["incomplete"]),
        "integrity_reasons": reasons,
        "incomplete_snapshots": before["incomplete"] + after["incomplete"],
        "timeout_snapshots": before["timeouts"] + after["timeouts"],
    }


def _platform_info() -> dict[str, Any]:
    return {
        "python_version": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "platform": platform.platform(),
        "os_name": os.name,
        "machine": platform.machine(),
        "processor": platform.processor(),
        "cpu_count": os.cpu_count(),
        "git_version": _git_version(),
        "audit_module": subagent_audit.__name__,
        "facade_module": subagent.__name__,
    }


def _audit_constants(effective_deadline: float) -> dict[str, Any]:
    return {
        "AUDIT_MAX_SECONDS": effective_deadline,
        "audit_timeout_s_default": subagent.DEFAULT_SUBAGENT.get("audit_timeout_s"),
        "AUDIT_MAX_ENTRIES": subagent_audit.AUDIT_MAX_ENTRIES,
        "AUDIT_MAX_HASH_FILE_BYTES": subagent_audit.AUDIT_MAX_HASH_FILE_BYTES,
        "AUDIT_MAX_HASH_TOTAL_BYTES": subagent_audit.AUDIT_MAX_HASH_TOTAL_BYTES,
        "GIT_MAX_HASH_FILE_BYTES": subagent_audit._GIT_MAX_HASH_FILE_BYTES,
        "GIT_CLEAN_MAX_PATHS": subagent_audit._GIT_CLEAN_MAX_PATHS,
        "GIT_CLEAN_LIST_BYTES": subagent_audit._GIT_CLEAN_LIST_BYTES,
        "GIT_MAX_OUTPUT_BYTES": subagent_audit._GIT_MAX_OUTPUT_BYTES,
        "AUDIT_WORKER_SLOTS": getattr(subagent_audit._AUDIT_WORKERS, "_initial_value", None),
        "AUDIT_POLL_SECONDS": subagent_audit._AUDIT_POLL_SECONDS,
    }


def _prepare_workdir(args: argparse.Namespace, env_temp: str | None) -> tuple[Path, bool]:
    if args.workdir:
        base = Path(args.workdir).resolve()
        if env_temp and not base.is_relative_to(Path(env_temp).resolve()):
            raise SystemExit("error: --workdir must be inside AGENTRELAY_TEMP when AGENTRELAY_TEMP is set")
        if base.exists():
            if not base.is_dir():
                raise SystemExit(f"error: --workdir is not a directory: {base}")
            if any(base.iterdir()):
                raise SystemExit(f"error: --workdir must be empty or absent: {base}")
            return base, False
        base.mkdir(parents=True)
        return base, True
    if env_temp:
        root = Path(env_temp).resolve()
        root.mkdir(parents=True, exist_ok=True)
        base = root / f"audit_profile_{uuid.uuid4().hex[:12]}"
        base.mkdir()
        return base, True
    return Path(tempfile.mkdtemp(prefix="freehand_audit_profile_")), True


def _retry_readonly_unlink(func: Callable[..., Any], path: str, exc: BaseException) -> None:
    # * Git marks loose object files read-only on Windows; clear only that attribute and retry the unlink.
    if os.name != "nt" or func is not os.unlink or not isinstance(exc, PermissionError):
        raise exc
    try:
        mode = os.stat(path).st_mode
    except OSError:
        raise exc
    if not stat.S_ISREG(mode) or mode & stat.S_IWRITE:
        raise exc
    try:
        os.chmod(path, mode | stat.S_IWRITE)
        func(path)
    except OSError:
        raise exc


def _cleanup_created(base: Path, created_base: bool, fixture_dirs: list[Path]) -> None:
    for directory in fixture_dirs:
        if directory.exists():
            shutil.rmtree(directory, onexc=_retry_readonly_unlink)
    if created_base:
        try:
            base.rmdir()
        except OSError:
            # * Output files or user data inside the base keep the directory in place.
            pass


def _add_fixture_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--runs", type=int, default=FIXTURE_DEFAULTS["runs"],
                        help="measured runs per fixture (default: %(default)s)")
    parser.add_argument("--keep", action="store_true",
                        help="keep created fixture directories (required when AGENTRELAY_TEMP is set)")
    parser.add_argument("--workdir", metavar="DIR",
                        help="empty or new directory for fixtures (default: temporary directory)")
    parser.add_argument("--json", nargs="?", const="-", metavar="PATH",
                        help="write JSON summary to PATH; '-' or no PATH prints JSON to stdout")
    parser.add_argument("--deadline-seconds", type=float, default=None,
                        help="override production AUDIT_MAX_SECONDS during measurement only")
    parser.add_argument("--fixtures", choices=("all", "git", "non-git"), default="all",
                        help="fixture selection (default: %(default)s)")
    git_group = parser.add_argument_group("Git fixture parameters")
    git_group.add_argument("--git-clean-files", type=int, default=FIXTURE_DEFAULTS["git_clean_files"])
    git_group.add_argument("--git-clean-file-kib", type=int, default=FIXTURE_DEFAULTS["git_clean_file_kib"])
    git_group.add_argument("--git-clean-big-files", type=int, default=FIXTURE_DEFAULTS["git_clean_big_files"])
    git_group.add_argument("--git-clean-big-kib", type=int, default=FIXTURE_DEFAULTS["git_clean_big_kib"])
    git_group.add_argument("--git-clean-over-files", type=int, default=FIXTURE_DEFAULTS["git_clean_over_files"])
    git_group.add_argument("--git-clean-over-kib", type=int, default=FIXTURE_DEFAULTS["git_clean_over_kib"])
    git_group.add_argument("--git-dirty-files", type=int, default=FIXTURE_DEFAULTS["git_dirty_files"])
    git_group.add_argument("--git-dirty-kib", type=int, default=FIXTURE_DEFAULTS["git_dirty_kib"])
    git_group.add_argument("--git-dirty-large-files", type=int,
                           default=FIXTURE_DEFAULTS["git_dirty_large_files"])
    git_group.add_argument("--git-dirty-large-kib", type=int, default=FIXTURE_DEFAULTS["git_dirty_large_kib"])
    git_group.add_argument("--git-dirty-over-files", type=int, default=FIXTURE_DEFAULTS["git_dirty_over_files"])
    git_group.add_argument("--git-dirty-over-kib", type=int, default=FIXTURE_DEFAULTS["git_dirty_over_kib"])
    git_group.add_argument("--git-staged-files", type=int, default=FIXTURE_DEFAULTS["git_staged_files"])
    git_group.add_argument("--git-staged-kib", type=int, default=FIXTURE_DEFAULTS["git_staged_kib"])
    git_group.add_argument("--git-staged-new-files", type=int, default=FIXTURE_DEFAULTS["git_staged_new_files"])
    git_group.add_argument("--git-staged-new-kib", type=int, default=FIXTURE_DEFAULTS["git_staged_new_kib"])
    git_group.add_argument("--git-untracked-files", type=int, default=FIXTURE_DEFAULTS["git_untracked_files"])
    git_group.add_argument("--git-untracked-kib", type=int, default=FIXTURE_DEFAULTS["git_untracked_kib"])
    git_group.add_argument("--git-transition-files", type=int,
                           default=FIXTURE_DEFAULTS["git_transition_files"])
    git_group.add_argument("--git-transition-file-kib", type=int,
                           default=FIXTURE_DEFAULTS["git_transition_file_kib"])
    non_git_group = parser.add_argument_group("non-Git fixture parameters")
    non_git_group.add_argument("--non-git-small-files", type=int,
                               default=FIXTURE_DEFAULTS["non_git_small_files"])
    non_git_group.add_argument("--non-git-file-kib", type=int, default=FIXTURE_DEFAULTS["non_git_file_kib"])
    non_git_group.add_argument("--non-git-medium-files", type=int,
                               default=FIXTURE_DEFAULTS["non_git_medium_files"])
    non_git_group.add_argument("--non-git-medium-kib", type=int,
                               default=FIXTURE_DEFAULTS["non_git_medium_kib"])
    non_git_group.add_argument("--opaque-files-per-dir", type=int,
                               default=FIXTURE_DEFAULTS["opaque_files_per_dir"])


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Opt-in profiler for Freehand workspace audit phases on isolated fixtures.",
        epilog="No production telemetry; wrappers and deadline overrides are restored after measurement.",
    )
    _add_fixture_args(parser)
    args = parser.parse_args(argv)
    numeric_fields = (
        "git_clean_files", "git_clean_file_kib", "git_clean_big_files", "git_clean_big_kib",
        "git_clean_over_files", "git_clean_over_kib", "git_dirty_files", "git_dirty_kib",
        "git_dirty_large_files", "git_dirty_large_kib", "git_dirty_over_files", "git_dirty_over_kib",
        "git_staged_files", "git_staged_kib", "git_staged_new_files", "git_staged_new_kib",
        "git_untracked_files", "git_untracked_kib", "git_transition_files", "git_transition_file_kib",
        "non_git_small_files", "non_git_file_kib",
        "non_git_medium_files", "non_git_medium_kib", "opaque_files_per_dir",
    )
    for field in numeric_fields:
        if getattr(args, field) < 0:
            parser.error(f"--{field.replace('_', '-')} must be non-negative")
    if args.runs < 1:
        parser.error("--runs must be at least 1")
    if args.deadline_seconds is not None and args.deadline_seconds <= 0:
        parser.error("--deadline-seconds must be positive")
    return args


def _phase_order(phases: dict[str, Any]) -> list[str]:
    ordered = [phase for phase in PHASE_DISPLAY_ORDER if phase in phases]
    ordered.extend(sorted(phase for phase in phases if phase not in ordered))
    return ordered


def render_summary(payload: dict[str, Any]) -> str:
    lines: list[str] = []
    info = payload["platform"]
    lines.append("Freehand workspace audit profile (opt-in; no production telemetry)")
    lines.append(f"Python {info['python_version']} ({info['python_implementation']}) | {info['platform']}"
                 f" | git {info['git_version']}")
    lines.append(f"deadline_seconds: {payload['deadline_seconds']} ({payload['deadline_source']})"
                 f" | production_default_s: {payload.get('production_default_seconds')}"
                 f" | config_default_s: {payload.get('config_default_seconds')}"
                 f" | runs: {payload['runs_requested']}")
    lines.append(f"fixture_root: {payload['fixture_root']}")
    for name, fixture in payload["fixtures"].items():
        lines.append(f"fixture {name}: path={fixture['path']}")
        lines.append(f"  files_created={fixture['files_created']} bytes_written={fixture['bytes_written']}"
                     f" params={json.dumps(fixture['params'], sort_keys=True)}")
    for name, aggregate in payload["aggregate"].items():
        lines.append(f"[{name}] runs={aggregate['runs']} incomplete_snapshots={aggregate['incomplete_snapshots']}"
                     f" timeouts={aggregate['timeout_snapshots']}"
                     f" integrity_statuses={aggregate['integrity_statuses']}"
                     f" integrity_reasons={aggregate['integrity_reasons']}")
        lines.append("  phase                               calls    total_ms      max_ms      p50_ms   errors")
        for phase in _phase_order(aggregate["phases"]):
            stats = aggregate["phases"][phase]
            lines.append(f"  {phase:<34} {stats['calls']:>7} {stats['total_ms']:>11.3f}"
                         f" {stats['max_ms']:>11.3f} {stats['p50_ms']:>11.3f} {stats['errors']:>8}")
        for run in payload["runs"]:
            if run["fixture"] != name:
                continue
            for key in ("before", "after"):
                snap = run["snapshots"][key]
                data = snap["data"]
                if data.get("present"):
                    lines.append(
                        f"  run {run['run']} {key}: wall={snap['wall_ms']:.3f}ms"
                        f" supervised={snap['supervised_scan_ms']}ms strategy={data['strategy']}"
                        f" incomplete={data['incomplete']} reason={data['reason']!r}"
                        f" hashed={data['hashed']} metadata={data['metadata']}"
                        f" entries={data['entries']} records={data['record_count']}"
                        f" clean_hashes={data['clean_hash_count']} hash_bytes={data['hash_bytes']}"
                        f" stray_workers={snap['stray_workers']}")
                else:
                    lines.append(f"  run {run['run']} {key}: absent (wall={snap['wall_ms']:.3f}ms)")
            integrity = run["integrity"]
            lines.append(
                f"  run {run['run']} integrity: status={integrity['status']}"
                f" incomplete={integrity['incomplete']} reason={integrity['reason']!r}"
                f" reason_kind={integrity.get('reason_kind', '')!r}"
                f" strategy={integrity['strategy']} hashed={integrity['hashed']}"
                f" metadata={integrity['metadata']} counts={integrity['counts']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    env_temp = os.environ.get("AGENTRELAY_TEMP")
    if env_temp and not args.keep:
        print("error: --keep is required when AGENTRELAY_TEMP is set", file=sys.stderr)
        return 2
    try:
        base, created_base = _prepare_workdir(args, env_temp)
    except SystemExit as exc:
        print(str(exc), file=sys.stderr)
        return 2
    git_dir = base / "git-repo"
    transition_dir = base / "git-transition-repo"
    non_git_dir = base / "non-git-tree"
    fixture_dirs = [git_dir, transition_dir, non_git_dir]
    fixtures: list[tuple[str, Path, dict[str, Any]]] = []
    run_entries: list[dict[str, Any]] = []
    combined_samples: dict[str, dict[str, list[float]]] = {}
    combined_errors: dict[str, dict[str, int]] = {}
    original_deadline = subagent.AUDIT_MAX_SECONDS
    effective_deadline = original_deadline if args.deadline_seconds is None else float(args.deadline_seconds)
    try:
        if args.fixtures in ("all", "git"):
            started = time.perf_counter()
            git_info = build_git_fixture(git_dir, args)
            git_info["build_ms"] = round((time.perf_counter() - started) * 1000.0, 3)
            fixtures.append(("git", git_dir, git_info))
            started = time.perf_counter()
            transition_info = build_git_transition_fixture(transition_dir, args)
            transition_info["build_ms"] = round((time.perf_counter() - started) * 1000.0, 3)
            fixtures.append(("git-transition", transition_dir, transition_info))
        if args.fixtures in ("all", "non-git"):
            started = time.perf_counter()
            non_git_info = build_non_git_fixture(non_git_dir, args)
            non_git_info["build_ms"] = round((time.perf_counter() - started) * 1000.0, 3)
            fixtures.append(("non-git", non_git_dir, non_git_info))
        originals = install_wrappers()
        if args.deadline_seconds is not None:
            subagent.AUDIT_MAX_SECONDS = effective_deadline
        try:
            for fixture_name, fixture_path, fixture_info in fixtures:
                for run_index in range(1, args.runs + 1):
                    between: Callable[[], None] | None = None
                    if fixture_name == "git-transition":
                        _run_git(fixture_path, "checkout", "-q", "--detach", fixture_info["head_before"])
                        between = (lambda repo=fixture_path, ref=fixture_info["head_after"]:
                                   _run_git(repo, "checkout", "-q", "--detach", ref))
                    entry, samples, errors = _run_audit_once(fixture_path, fixture_name, run_index, between)
                    run_entries.append(entry)
                    target_samples = combined_samples.setdefault(fixture_name, {})
                    for phase, values in samples.items():
                        target_samples.setdefault(phase, []).extend(values)
                    target_errors = combined_errors.setdefault(fixture_name, {})
                    for phase, count in errors.items():
                        target_errors[phase] = target_errors.get(phase, 0) + count
        finally:
            restore_wrappers(originals)
            subagent.AUDIT_MAX_SECONDS = original_deadline
        aggregate: dict[str, Any] = {}
        for fixture_name, _, _ in fixtures:
            fixture_runs = [entry for entry in run_entries if entry["fixture"] == fixture_name]
            aggregate[fixture_name] = _aggregate_fixture(
                fixture_runs, combined_samples.get(fixture_name, {}), combined_errors.get(fixture_name, {}),
            )
        payload = {
            "tool": "subagent_audit_profile",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "opt_in": True,
            "production_telemetry": False,
            "deadline_seconds": effective_deadline,
            "deadline_source": "override" if args.deadline_seconds is not None else "production",
            "production_default_seconds": original_deadline,
            "config_default_seconds": subagent.DEFAULT_SUBAGENT.get("audit_timeout_s"),
            "runs_requested": args.runs,
            "platform": _platform_info(),
            "audit_constants": _audit_constants(effective_deadline),
            "phase_notes": PHASE_NOTES,
            "fixture_root": str(base),
            "fixtures": {name: info for name, _, info in fixtures},
            "runs": run_entries,
            "aggregate": aggregate,
        }
        summary = render_summary(payload)
        if args.json == "-":
            sys.stdout.write(json.dumps(payload, indent=2) + "\n")
        else:
            sys.stdout.write(summary + "\n")
            if args.json:
                json_path = Path(args.json)
                if str(json_path.parent) not in ("", "."):
                    json_path.parent.mkdir(parents=True, exist_ok=True)
                json_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
                sys.stdout.write(f"json_written: {json_path}\n")
    finally:
        if not args.keep:
            _cleanup_created(base, created_base, fixture_dirs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
