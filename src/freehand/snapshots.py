"""Per-turn snapshots of the working directory, for /undo.

Every folder worked in has one private git repository under ~/.freehand/snapshots/, shared by all its sessions: its
work tree is the folder, and before every turn the current files are committed there; /undo compares that
checkpoint with the files now and restores what the turn changed. A session only keeps the list of its own
checkpoints (snapshots.json), so a second session in a folder adds what changed, not another copy of everything.
In a git repository the private one borrows the project's object store (objects/info/alternates): files the project
has committed are already there and are not stored again. Nothing is ever written
to the project's own repository, index or branches. For ignored files only their names (or ignored directory
roots) are saved, so a change of ignore rules cannot turn them into additions to delete. Sessions from before the
shared store keep their own <session>/snapshots.git.
"""
from __future__ import annotations

import contextlib
import difflib
import hashlib
import itertools
import json
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

from freehand.runtime import filelock, shellenv
from freehand.sessions.store import atomic_write_json

TIMEOUT_S = 30
# Left out of snapshots: a file larger than this (data, media, archives: rarely what a turn edits, and copying them
# into every session cost seconds before the first model call and hundreds of megabytes per session), and what
# can be made again. A file once left out stays out for the session, so undo never mistakes it for a new file.
MAX_FILE_BYTES = 1024 * 1024
ALWAYS_LEFT_OUT = ["node_modules/", ".venv/", "venv/", "__pycache__/", "*.pyc", ".mypy_cache/", ".pytest_cache/",
                   ".ruff_cache/", ".tox/", ".DS_Store"]
# The project's own .git/config is read by rev-parse here, and core.fsmonitor there would run a command it names.
GIT = ("git", "-c", "core.fsmonitor=false", "-c", "core.quotePath=false")   # paths as they are: 说明.md, not "\350…"
IDENTITY = ["-c", "user.name=freehand", "-c", "user.email=freehand@localhost", "-c", "commit.gpgsign=false"]


class SnapshotError(Exception):
    pass


class SnapshotTimeout(SnapshotError):
    pass


class SnapshotConflict(SnapshotError):
    """Someone changed the same lines a turn changed. Nothing was restored; force=True overwrites *paths*."""

    def __init__(self, paths: list[str]) -> None:
        self.paths = paths
        shown = ", ".join(paths[:10]) + (f" and {len(paths) - 10} more" if len(paths) > 10 else "")
        super().__init__(f"{shown} changed after the agent edited {'them' if len(paths) > 1 else 'it'}, in the same "
                         "places. Nothing was restored, so those changes are kept.")


def store_for(workdir: Path) -> Path:
    """The folder's snapshot repository, shared by every session that works in it."""
    try:
        from freehand.runtime.auth import home
        root = home()
    except ImportError:                              # pragma: no cover  (the runtime copied without its package)
        root = Path.home() / ".freehand"
    key = hashlib.sha256(str(workdir.resolve()).encode("utf-8")).hexdigest()[:16]
    return root / "snapshots" / f"{workdir.resolve().name or 'root'}-{key}"


def ignores_case(folder: Path) -> bool:
    """Whether names in *folder* ignore case, as on a Windows drive in WSL. An entry with a letter in its name tells
    (the same file under the name with its case swapped); the folder's own name speaks for its parent, as a fallback."""
    try:
        entries = list(itertools.islice(folder.iterdir(), 200))
    except OSError:
        return False
    for path in [*entries, folder]:
        swapped = path.name.swapcase()
        if swapped == path.name:
            continue
        try:
            own = os.lstat(path)
        except OSError:
            continue
        try:
            other = os.lstat(path.with_name(swapped))
        except OSError:
            return False
        return (own.st_dev, own.st_ino) == (other.st_dev, other.st_ino)
    return False


def _ignored_paths(part: dict[str, Any], key: str) -> list[str]:
    ignored = part.get(key, [])  # * Older snapshots have no inventory.
    if not isinstance(ignored, list) or not all(isinstance(p, str) and p for p in ignored):
        raise SnapshotError("Cannot read the checkpoint's ignored paths.")
    return ignored


def _ignored_in(turns: list[dict[str, Any]]) -> set[str]:
    """A continuation can expose an ignored file from any earlier attempt of the same message."""
    paths: set[str] = set()
    for turn in turns:
        for part in (turn, *turn.get("segments", [])):
            paths.update(_ignored_paths(part, "ignored"))
    return paths


class _DiffTarget(str):
    """Carry exclusions to finish with the exact Git ID, even if another thread previews a diff in between."""

    end_ignored: list[str]


class _Ignored:
    """Git names are literal. Only a trailing slash protects descendants, never a sibling with the same prefix."""

    def __init__(self, paths: set[str], ignore_case: bool) -> None:
        self.ignore_case = ignore_case
        self.paths = {p.casefold() for p in paths} if ignore_case else paths

    def __contains__(self, path: str) -> bool:
        if not self.paths:
            return False
        path = path.casefold() if self.ignore_case else path
        if path in self.paths or "./" in self.paths:
            return True
        while path:
            if path + "/" in self.paths:
                return True
            path = path.rpartition("/")[0]
        return False


class Snapshots:
    def __init__(self, session_dir: Path, workdir: Path) -> None:
        own = session_dir / "snapshots.git"          # a session from before the shared store keeps its own
        self.git_dir = own if (own / "HEAD").exists() else store_for(workdir)
        self.index = session_dir / "snapshots.json"
        self.workdir = workdir
        self.disabled: str | None = None
        self._permanent_disabled = False
        self._consecutive_timeouts = 0
        self.overwritten: tuple[str, list[str]] | None = None   # (commit of the files before, paths) after force
        self._overwritten_ignored: set[str] = set()
        self.lock = threading.RLock()                # a diff asked for from another thread while a turn checkpoints
        self._held = 0                               # how deep this process is inside the file lock
        self._flocked = False
        self._ignore_case: bool | None = None
        home = Path.home().resolve()
        if workdir.resolve() in (home, Path("/")):
            self.disabled = f"undo is off when working directly in {workdir}"
            self._permanent_disabled = True

    def _clear_stale_index_lock(self) -> None:
        try:
            (self.git_dir / "index.lock").unlink(missing_ok=True)
        except OSError:
            pass

    @contextlib.contextmanager
    def _locked(self) -> Any:
        """One git at a time in the repository: across threads (the lock) and across processes (a file lock, as the
        terminal and the browser may work in the same folder at once)."""
        with self.lock:
            if self._held:
                self._held += 1
                try:
                    yield
                finally:
                    self._held -= 1
                return
            self.git_dir.mkdir(parents=True, exist_ok=True)
            with contextlib.ExitStack() as stack:
                try:
                    stack.enter_context(filelock.hold(self.git_dir / "freehand.lock"))
                    flocked = True
                except OSError:   # no file lock (some network drives): the thread lock still holds
                    flocked = False
                self._held = 1
                self._flocked = flocked
                try:
                    if flocked:     # another process may own index.lock when we cannot exclude it
                        self._clear_stale_index_lock()
                    yield
                finally:
                    self._held = 0
                    self._flocked = False

    def _git(self, *args: str, check: bool = True, inventory: bool = False, stdin: list[str] | None = None) -> str:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        # The repository sits on FREEHAND_HOME's file system. Where the work tree's ignores case and that one does
        # not (a Windows drive in WSL), git must compare names as the work tree does: otherwise a case-only rename
        # looks like a new file beside the old one, and undo deletes the only copy. Given on every call, so
        # repositories made before this are covered too.
        if self._ignore_case is None:
            self._ignore_case = ignores_case(self.workdir)
        case = ["-c", "core.ignorecase=true"] if self._ignore_case else []
        with self._locked():
            try:
                repo = [f"--git-dir={self.git_dir}", f"--work-tree={self.workdir}"]
                if inventory:
                    # * A previous `now` can track a file that is ignored again. A missing index is empty for Git.
                    env["GIT_INDEX_FILE"] = str(self.git_dir / "freehand-empty-index")
                    if any((p / ".git").exists() for p in (self.workdir, *self.workdir.parents)):
                        # * Include project-local exclusions and parent .gitignore files even in a subfolder.
                        repo = ["--no-optional-locks"]
                        exclude = self.git_dir / "info" / "exclude"
                        if exclude.is_file():
                            args = (*args, f"--exclude-from={exclude}")
                command = shellenv.git_command(*GIT[1:], *case, *repo, *IDENTITY, *args)
                data = ("\0".join(stdin) + "\0").encode("utf-8") if stdin else None
                out = subprocess.run(command, cwd=self.workdir, capture_output=True, input=data, timeout=TIMEOUT_S,
                                     env=env)
            except FileNotFoundError:
                self._permanent_disabled = True
                raise SnapshotError("git is not installed") from None
            except subprocess.TimeoutExpired:
                if self._flocked:
                    self._clear_stale_index_lock()
                raise SnapshotTimeout(f"snapshot took longer than {TIMEOUT_S}s (too many files?)") from None
            except OSError as exc:
                raise SnapshotError(f"Cannot run Git for the snapshot: {exc}") from exc
        if check and (out.returncode != 0 or inventory and out.stderr):
            # ! Git can warn about an unreadable directory and still return success with a partial inventory.
            raise SnapshotError((out.stderr or out.stdout).decode("utf-8", "replace").strip()[:500])
        try:
            # * Text mode rewrites carriage returns, which are literal in NUL-delimited paths.
            if "-z" in args:
                return out.stdout.decode("utf-8")
            return out.stdout.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
        except UnicodeDecodeError as exc:
            raise SnapshotError("Cannot decode a Git path in the snapshot.") from exc

    def entries(self) -> list[dict[str, Any]]:
        try:
            return json.loads(self.index.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return []

    def _save(self, entries: list[dict[str, Any]]) -> None:
        atomic_write_json(self.index, entries)

    def _ignored_since(self, commit: str) -> set[str]:
        if self.overwritten and self.overwritten[0] == commit:
            return self._overwritten_ignored
        turns = self.entries()
        for i, turn in enumerate(turns):
            if any(commit in (part["commit"], part.get("end")) for part in (turn, *turn.get("segments", []))):
                return _ignored_in(turns[i:])
        return set()

    def _inventory(self) -> list[str]:
        raw = self._git("ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory", inventory=True)
        if raw and (not raw.endswith("\0") or raw.startswith("\0") or "\0\0" in raw):
            raise SnapshotError("The inventory of ignored Git paths is incomplete.")
        paths = sorted(raw.split("\0")[:-1])
        # * When only the contents match, --directory can report both a parent and its individual children.
        # * Only a collapsed root, not such an incidental parent, protects even new descendants.
        return [p for i, p in enumerate(paths) if not (p.endswith("/") and i + 1 < len(paths)
                                                       and (p == "./" or paths[i + 1].startswith(p)))]

    def _commit(self, message: str, *, protected: set[str] | None = None) -> tuple[str, list[str]]:
        with self._locked():
            if not (self.git_dir / "HEAD").exists():
                self._git("init", "-q")
                (self.git_dir / "info").mkdir(exist_ok=True)
                with open(self.git_dir / "info" / "exclude", "a", encoding="utf-8") as f:
                    f.write("\n".join(ALWAYS_LEFT_OUT) + "\n")
                (self.git_dir / "workdir").write_text(str(self.workdir.resolve()) + "\n", encoding="utf-8")
                self._borrow_objects()
            ignored = self._inventory()
            skip = _Ignored(set(ignored).union(protected or ()), bool(self._ignore_case))
            if skip.paths:
                # * Git add updates tracked files even if the rules now ignore them. Drop stale names from the
                # * private index only, before Git can read their contents. Neither list is limited by argv size.
                stale = [p for p in self._git("ls-files", "--cached", "-z").split("\0") if p and p in skip]
                if stale:
                    self._git("update-index", "--force-remove", "-z", "--stdin", stdin=stale)
            excluded = self._leave_out_large(skip)
            if excluded:
                specs = [".", *(f":(exclude,literal){p.rstrip('/')}" for p in excluded)]
                self._git("add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul", stdin=specs)
            else:
                self._git("add", "-A", "--", ".")
            self._git("commit", "-q", "--allow-empty", "--no-verify", "-m", message)
            return self._git("rev-parse", "HEAD").strip(), ignored

    def _borrow_objects(self) -> None:
        """In a git repository: read the project's objects instead of storing a copy (never written to)."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        try:
            out = subprocess.run(shellenv.git_command(*GIT[1:], "rev-parse", "--git-common-dir"), cwd=self.workdir,
                                 capture_output=True, text=True, encoding="utf-8" if os.name == "nt" else None,
                                 timeout=TIMEOUT_S, env=env)
        except (OSError, subprocess.SubprocessError):
            return
        common = out.stdout.strip() if out.returncode == 0 else ""
        objects = (self.workdir / common).resolve() / "objects" if common else None
        if objects and objects.is_dir() and objects.resolve() != (self.git_dir / "objects").resolve():
            (self.git_dir / "objects" / "info").mkdir(parents=True, exist_ok=True)
            # * Git treats a Windows carriage return as part of the alternate object directory's name.
            (self.git_dir / "objects" / "info" / "alternates").write_text(
                str(objects) + "\n", encoding="utf-8", newline="\n")

    def _has_commit(self, path: str) -> bool:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        try:
            return subprocess.run(shellenv.git_command(*GIT[1:], "rev-parse", "--verify", "-q", "HEAD"),
                                  cwd=self.workdir / path,
                                  capture_output=True, timeout=TIMEOUT_S, env=env).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def _leave_out_large(self, skip: _Ignored) -> list[str]:
        """Permanently exclude oversized files; return paths to exclude from this add only."""
        big, excluded = [], []
        for path in self._git("ls-files", "--others", "--exclude-standard", "-z").split("\0"):
            if not path:
                continue
            if path in skip:
                excluded.append(path)
                continue
            if path.endswith("/"):
                # * An unborn nested repository cannot be a gitlink. Once committed, restore checks must see it.
                if not self._has_commit(path):
                    excluded.append(path)
                continue
            try:
                if (self.workdir / path).stat().st_size > MAX_FILE_BYTES:
                    big.append(path)
            except OSError:
                continue
        if big:
            with open(self.git_dir / "info" / "exclude", "a", encoding="utf-8") as f:
                f.write("".join("/" + _literal(p) + "\n" for p in big))
        self.left_out = getattr(self, "left_out", 0) + len(big)
        return excluded

    def checkpoint_async(self, label: str, then: Any, lock: Any = None, *, agent: Any = None) -> threading.Event:
        """checkpoint() in a thread of its own, so a turn's first model call does not wait for it; *then* gets the
        commit. The event is set once both are done: the agent runs no command before (Agent.tools_gate)."""
        done = threading.Event()

        def run() -> None:
            commit = None
            try:
                if lock is not None:
                    with lock:
                        commit = self.checkpoint(label)
                else:
                    commit = self.checkpoint(label)
            finally:
                try:
                    then(commit)
                finally:
                    try:
                        if agent is not None:
                            agent._release_session()
                    finally:
                        done.set()

        # * Stop can return before the checkpoint. Keep the original lease through the messages.json write.
        worker = threading.Thread(target=run, name="freehand-snapshot", daemon=True)
        if agent is not None:
            agent._retain_session()
        try:
            worker.start()
        except BaseException:
            if agent is not None and worker.ident is None:
                agent._release_session()
            raise
        return done

    def checkpoint(self, label: str) -> str | None:
        """Record the files as they are before a turn. Returns the commit, or None when undo is unavailable."""
        if self._permanent_disabled:
            return None
        try:
            commit, ignored = self._commit(f"before: {label[:200]}")
        except SnapshotTimeout as exc:
            self._consecutive_timeouts += 1
            if self._consecutive_timeouts >= 2:
                self._permanent_disabled = True
                self.disabled = f"undo is off for this session: {exc}"
            else:
                self.disabled = f"undo is off until the next checkpoint succeeds: {exc}"
            return None
        except SnapshotError as exc:
            self._consecutive_timeouts = 0
            reason = "for this session" if self._permanent_disabled else "until the next checkpoint succeeds"
            self.disabled = f"undo is off {reason}: {exc}"
            return None
        self._consecutive_timeouts = 0
        self.disabled = None
        entries = self.entries()
        entries.append({"commit": commit, "label": label[:200], "time": time.time(),
                        "owner": self.index.parent.name, "ignored": ignored})
        self._save(entries)
        return commit

    def resume(self, commit: str) -> str:
        """Start tool work on a continuation without adding a user-visible checkpoint."""
        with self._locked():
            entries = self.entries()
            if (not entries or not commit or entries[-1].get("commit") != commit
                    or entries[-1].get("owner") != self.index.parent.name):
                raise SnapshotError("The original message checkpoint is unavailable.")
            turn = entries[-1]
            tail = (turn.get("segments") or [turn])[-1]
            if turn.get("retry_pending") or not tail.get("end"):
                raise SnapshotError("The previous tool work has no verified end checkpoint.")
            start = time.time()
            current, ignored = self._commit("now", protected=_ignored_in([turn]))
            # * A newly created ignored file leaves no tree diff, but belongs to the person between attempts.
            # * Deleting a file ignored at the previous end can also leave both trees unchanged.
            if (_ignored_paths(tail, "end_ignored") or ignored != tail.get("ignored", [])
                    or self._git("diff", "--name-only", "-z", tail["end"], current)):
                tail = {"commit": current, "time": start, "ignored": ignored}
                turn.setdefault("segments", []).append(tail)
            # * Publish the complete boundary before accepting a retry. A failed preflight remains retryable.
            turn["retry_pending"] = True
            self._save(entries)
            return tail["commit"]

    def finish(self, commit: str, end: str | None) -> None:
        """Record the end of a turn, or discard the provisional boundary of a tool-free retry."""
        with self._locked():
            entries = self.entries()
            for entry in entries:
                tail = (entry.get("segments") or [entry])[-1]
                if tail["commit"] == commit:
                    if end is not None:
                        tail.update(end=str(end), end_time=time.time())
                        if isinstance(end, _DiffTarget) and end.end_ignored:
                            tail["end_ignored"] = end.end_ignored
                        else:
                            tail.pop("end_ignored", None)
                    elif entry.get("retry_pending") and not tail.get("end"):
                        entry["segments"].pop()
                        if not entry["segments"]:
                            del entry["segments"]
                    entry.pop("retry_pending", None)
            self._save(entries)

    def plan(self, entries: list[dict[str, Any]]) -> tuple[str, list[tuple[str, str, Any, str]], set[str]] | None:
        """What going back before *entries* (oldest first) does to each file they changed, as (path, how, result,
        source). The turns' own edits are taken back newest first, as `git revert` would, so what changed between
        and after them stays. *how*: "restore" (no one else touched it), "kept" (taken back around someone else's
        change), "conflict" (someone changed the same lines; *result* is then the file before the first turn).
        *result*: (mode, object) from commit *source*, merged bytes, or None (no file). Also returns the commit and
        exclusions for the files now (for put-back). None for older checkpoints without an end boundary."""
        # * Keep logical boundaries in the index. Only the reverse application plan needs individual intervals.
        grouped = any(e.get("segments") for e in entries)
        if any(e.get("retry_pending") for e in entries):
            raise SnapshotError("A continued turn has no verified end checkpoint. Cannot safely restore its files.")
        latest = _ignored_in(entries[-1:])
        protected = _ignored_in(entries)
        if grouped:
            entries = [part for turn in entries for part in (turn, *turn.get("segments", []))]
            if not all(e.get("commit") and e.get("end") for e in entries):
                raise SnapshotError("A checkpoint is missing from the continued turn. Cannot safely restore its files.")
        if not entries or not all(e.get("end") for e in entries):
            return None  # Older snapshots have no end boundary; their original semantics are retained.
        first, last = entries[0], entries[-1]
        # Checkpoints can overlap across processes. A whole-folder snapshot cannot establish authorship then.
        root = self.index.parent.parent
        for index in root.glob("*/snapshots.json"):
            if index == self.index:
                continue
            try:
                others = json.loads(index.read_text(encoding="utf-8"))
                cfg = json.loads((index.parent / "config.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if Path(cfg.get("workdir") or "/").resolve() != self.workdir.resolve():
                continue
            for pos, other in enumerate(others):
                if other.get("owner") != index.parent.name or other.get("commit") in {e["commit"] for e in entries}:
                    continue
                other_end = (other.get("segments") or [other])[-1].get("end_time", float("inf"))
                if other.get("retry_pending"):
                    # * The next leased turn bounds an incomplete retry without making it safe to undo.
                    other_end = others[pos + 1]["time"] if pos + 1 < len(others) else float("inf")
                if other.get("time", 0) < last["end_time"] and other_end > first["time"]:
                    raise SnapshotError("Another session overlapped this turn in the same folder. Authorship is "
                                        "ambiguous; review the diff and restore individual changes in Git, or use "
                                        "separate worktrees for parallel work.")
        now, ignored = self._commit("before safe restore", protected=latest)
        # * A path omitted at the end was not deleted. A later manual replacement must not mask a real deletion.
        intervals = []
        for entry in entries:
            paths = set(entry.get("ignored", [])).union(_ignored_paths(entry, "end_ignored"))
            intervals.append((entry, _Ignored(paths, bool(self._ignore_case))))
        historical = _Ignored(protected.union(ignored), bool(self._ignore_case))
        owned = sorted({p for e in entries for _, p in self._pairs(self._git(
            "diff", "--name-status", "--no-renames", "-z", e["commit"], e["end"]))})
        trees = {c: self._tree(c, owned) for c in {now, *(e[k] for e in entries for k in ("commit", "end"))}}
        out = []
        for path in owned:
            result: Any = trees[now].get(path)
            how, source = "restore", now
            hidden = False
            for entry, excluded in reversed(intervals):
                if path in excluded:
                    # * An absent blob here means unknown contents, not a file added by this attempt.
                    hidden = True
                    continue
                before, after = trees[entry["commit"]].get(path), trees[entry["end"]].get(path)
                if before == after:
                    continue
                if hidden and (self.workdir / path).exists():
                    raise SnapshotError(f"Cannot replace {path}: it was ignored at a later checkpoint.")
                if result == after:
                    result, source = before, entry["commit"]
                    continue
                merged = self._merge(result, after, before)
                if merged is None:
                    how, source = "conflict", first["commit"]
                    result = trees[source].get(path)
                    if result is None and path in historical and (self.workdir / path).exists():
                        raise SnapshotError(f"Cannot remove {path}: the checkpoint excludes it.")
                    break
                result, how = merged, "kept"
            unchanged = (result == trees[now].get(path) or isinstance(result, bytes)
                         and result == self._text(trees[now].get(path)))
            if not unchanged or (grouped and how == "conflict"):
                out.append((path, how, result, source))
        # * Ignored files can occupy a deleted path even when a retry sees no intervening Git diff.
        omitted = latest.union(ignored)
        self._check_restore([path for path, *_ in out], omitted)
        self._check_plan_paths(out, trees[now])
        if grouped:
            # * Remove planned obstructions before writing a file where a directory used to be, or vice versa.
            out.sort(key=lambda step: step[2] is not None)
        return now, out, omitted

    def _check_plan_paths(self, steps: list[tuple[str, str, Any, str]], current: dict[str, tuple[str, str]]) -> None:
        """A missing blob can mean a directory. Never clear files outside the restore plan."""
        removals = {self.workdir / path for path, _, result, _ in steps if result is None}
        writes = {self.workdir / path for path, _, result, _ in steps if result is not None}

        def unreadable(error: OSError) -> None:
            raise error

        try:
            for target in writes | removals:
                if target.relative_to(self.workdir).as_posix() not in current and target.is_file():
                    raise SnapshotError(f"Cannot overwrite {target}: the current snapshot does not contain it.")
                for parent in target.parents:
                    if parent == self.workdir:
                        break
                    if ((parent in writes and target in writes)
                            or (parent not in removals and parent.exists() and not parent.is_dir())):
                        raise SnapshotError(f"Cannot safely restore files across a file/directory change at {parent}.")
                if target.is_dir() and not target.is_symlink():
                    for directory, _, files in os.walk(target, onerror=unreadable):
                        if any(Path(directory) / name not in removals for name in files):
                            raise SnapshotError(f"Cannot replace {target}: it contains files outside the restore plan.")
        except OSError as exc:
            raise SnapshotError(f"Cannot check restore paths: {exc}") from None

    def _tree(self, commit: str, paths: list[str]) -> dict[str, tuple[str, str]]:
        """path -> (mode, object id) in *commit*, for those of *paths* it has."""
        wanted, found = set(paths), {}
        for i in range(0, len(paths), 200):
            rows = self._git("--literal-pathspecs", "ls-tree", "-r", "-z", "--full-tree", commit, "--",
                             *paths[i:i + 200])
            for row in rows.split("\0"):
                meta, _, path = row.partition("\t")
                if path in wanted:
                    mode, _, oid = meta.split(" ")
                    found[path] = (mode, oid)
        return found

    def _blob(self, oid: str) -> bytes:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        out = subprocess.run([*GIT, f"--git-dir={self.git_dir}", "cat-file", "blob", oid], capture_output=True,
                             timeout=TIMEOUT_S, env=env)
        if out.returncode != 0:
            raise SnapshotError(out.stderr.decode("utf-8", "replace").strip()[:500])
        return out.stdout

    def _text(self, version: Any) -> bytes | None:
        """A version's bytes when lines can be merged: not absent, binary, a link or a nested repository."""
        if isinstance(version, tuple):
            version = self._blob(version[1]) if version[0] in ("100644", "100755") else None
        return version if isinstance(version, bytes) and b"\0" not in version else None

    def _merge(self, ours: Any, base: Any, theirs: Any) -> bytes | None:
        """*ours* with the change from *base* to *theirs* applied, or None when they overlap."""
        texts = [self._text(v) for v in (ours, base, theirs)]
        if any(t is None for t in texts):
            return None
        with tempfile.TemporaryDirectory(prefix="freehand-merge-") as tmp:
            names = []
            for name, data in zip(("current", "turn-end", "turn-start"), texts):
                (Path(tmp) / name).write_bytes(data)
                names.append(str(Path(tmp) / name))
            try:
                out = subprocess.run([*GIT, "merge-file", "-p", *names], capture_output=True, timeout=TIMEOUT_S)
            except (OSError, subprocess.SubprocessError):
                return None
        return out.stdout if out.returncode == 0 else None

    def restore_changes(self, commit: str) -> list[tuple[str, str]]:
        """Preview logical changes when an intervening edit can cancel out of the whole-folder diff."""
        entries = self.entries()
        at = next((i for i, entry in enumerate(entries) if entry["commit"] == commit), len(entries))
        turns = entries[at:]
        grouped = any(e.get("segments") or e.get("retry_pending") for e in turns)
        # * A whole-folder diff hides paths ignored in any turn, even edits made once they became visible.
        changed_scope = any(e.get("end_ignored") or e.get("ignored", []) != turns[0].get("ignored", [])
                            for e in turns)
        if grouped or (changed_scope and all(e.get("end") for e in turns)):
            changes = [(row["status"], row["path"]) for row in self.preview_restore_to(commit)]
            if grouped or changes:
                return changes
        # * A manual-only diff can still consume the checkpoint and cancel retry on an ordinary rewind.
        return self.changes_since(commit)

    def changes_since(self, commit: str) -> list[tuple[str, str]]:
        """(status, path) for every file that differs between *commit* and the files now: A added, M modified,
        D deleted since the checkpoint."""
        return self._working_changes(commit)[0]

    def _working_changes(self, commit: str) -> tuple[list[tuple[str, str]], set[str]]:
        protected = self._ignored_since(commit)
        now, ignored = self._commit("now", protected=protected)
        out = self._git("diff", "--name-status", "--no-renames", "-z", commit, now)
        return self._pairs(out), protected.union(ignored)

    def diff(self, commit: str, to: str | None = None, max_chars: int = 400_000, path: str = "",
             paths: list[str] | None = None) -> dict[str, Any]:
        """What changed between *commit* and *to* (the files now when None): each file with its status and line
        counts, and the unified diff (cut at *max_chars*). *path* narrows it to a file or a folder."""
        selected = [path] if path else paths
        spec = ["--", *(f":(literal){p}" for p in selected)] if selected else []
        with self._locked():
            ignored: list[str] = []
            if not to:
                to, ignored = self._commit("now", protected=self._ignored_since(commit))
            status = dict(reversed(pair) for pair in self._pairs(
                self._git("diff", "--name-status", "--no-renames", "-z", commit, to, *spec)))
            if ignored:
                excluded = _Ignored(set(ignored), bool(self._ignore_case))
                to = _DiffTarget(to)
                to.end_ignored = [p for p, kind in status.items() if kind == "D" and p in excluded]
            files = []
            for row in self._git("diff", "--numstat", "--no-renames", "-z", commit, to, *spec).split("\0"):
                added, _, rest = row.partition("\t")
                deleted, _, path = rest.partition("\t")
                if path:
                    files.append({"path": path, "status": status.get(path, "M"), "binary": added == "-",
                                  "added": int(added) if added.isdigit() else 0,
                                  "deleted": int(deleted) if deleted.isdigit() else 0})
            patch = (self._git("diff", "--no-renames", "--no-color", "--no-ext-diff", "--unified=3", commit, to, *spec)
                     if max_chars else "")
        cut = len(patch) > max_chars
        return {"commit": commit, "to": to, "files": files, "patch": patch[:max_chars], "cut": cut}

    @staticmethod
    def _pairs(out: str) -> list[tuple[str, str]]:
        parts = [p for p in out.split("\0") if p]
        return [(parts[i], parts[i + 1]) for i in range(0, len(parts) - 1, 2)]

    def undo(self, require_end: bool = False, force: bool = False, *,
             before_apply: Callable[[], None] | None = None) -> tuple[dict[str, Any], list[tuple[str, str]]] | None:
        """Take back the last turn's edits and drop its checkpoint. Returns (checkpoint, changes), or None."""
        entries = self.entries()
        if not entries:
            return None
        last = entries[-1]
        with self._locked():
            planned = self.plan([last])
            if require_end and planned is None:
                raise SnapshotError("This checkpoint has no recorded turn end. Its authorship cannot be established; "
                                    "inspect the diff and restore individual files in Git instead.")
            if planned is None:
                changes = self._restore(last["commit"], before_apply=before_apply)
            else:
                changes = self._apply(*planned, force=force, before_apply=before_apply)
            # * Even an empty undo consumes the checkpoint that a retry would extend.
            if not changes and before_apply:
                before_apply()
            self._save(entries[:-1])
        return last, changes

    def preview_restore_to(self, commit: str) -> list[dict[str, Any]]:
        """What rewinding to *commit* would do to each file, without doing it: its status and line counts, and
        whether someone else's change in it is "kept" or in "conflict" with the turns' own edits."""
        with self._locked():
            entries = self.entries()
            at = next((i for i, e in enumerate(entries) if e["commit"] == commit), len(entries))
            planned = self.plan(entries[at:])
            if planned is None:
                raise SnapshotError("These checkpoints have no recorded turn end. Use Git to restore reviewed files.")
            now, steps, _ = planned
            current = self._tree(now, [path for path, *_ in steps])
            stats: dict[str, dict[str, Any]] = {}
            for source in {source for _, how, result, source in steps if not isinstance(result, bytes)}:
                paths = [path for path, _, result, s in steps if s == source and not isinstance(result, bytes)]
                stats.update({f["path"]: f for f in self.diff(now, source, max_chars=0, paths=paths)["files"]})
            files = []
            for path, how, result, _ in steps:
                row = {"path": path, "status": _status(current.get(path), result), "kept": how == "kept",
                       "conflict": how == "conflict", "binary": False, "added": 0, "deleted": 0}
                if isinstance(result, bytes):
                    old = self._text(current.get(path)) or b""
                    row.update(zip(("added", "deleted"), _counts(old, result)))
                elif path in stats:
                    row.update({k: stats[path][k] for k in ("binary", "added", "deleted")})
                files.append(row)
            return files

    def restore_to(self, commit: str, require_end: bool = False, force: bool = False, *,
                   before_apply: Callable[[], None] | None = None) -> list[tuple[str, str]]:
        """Rewind: take back the edits of the turns from *commit* on, which and the later checkpoints are dropped.
        A change someone else made to the same lines stops it (SnapshotConflict) unless *force*; the files as they
        were are then in `overwritten` for restore_paths()."""
        with self._locked():
            entries = self.entries()
            at = next((i for i, e in enumerate(entries) if e["commit"] == commit), len(entries))
            planned = self.plan(entries[at:])
            if require_end and planned is None:
                raise SnapshotError("These checkpoints have no recorded turn end. Use Git to restore reviewed files.")
            if planned is None:
                changes = self._restore(commit, before_apply=before_apply)
            else:
                changes = self._apply(*planned, force=force, before_apply=before_apply)
            if not changes and before_apply and at < len(entries):
                before_apply()
            self._save(entries[:at])
        return changes

    def _apply(self, now: str, steps: list[tuple[str, str, Any, str]], omitted: set[str], force: bool = False, *,
               before_apply: Callable[[], None] | None = None) -> list[tuple[str, str]]:
        conflicts = [path for path, how, _, _ in steps if how == "conflict"]
        if conflicts and not force:
            raise SnapshotConflict(conflicts)
        current = self._tree(now, [path for path, *_ in steps])
        changes = [(_status(current.get(path), result), path) for path, _, result, _ in steps]
        if changes and before_apply:
            before_apply()
        by_source: dict[str, list[str]] = {}
        for path, _, result, source in steps:
            if result is None:
                self._remove(path)
            elif isinstance(result, bytes):
                self._clear_dir(path)
                (self.workdir / path).parent.mkdir(parents=True, exist_ok=True)
                (self.workdir / path).write_bytes(result)
            else:
                self._clear_dir(path)
                by_source.setdefault(source, []).append(path)
        for source, paths in by_source.items():
            for i in range(0, len(paths), 200):
                self._git("--literal-pathspecs", "checkout", source, "--", *paths[i:i + 200])
        # The files as they were, should the person want back what the overwrite replaced.
        self.overwritten = (now, conflicts) if conflicts else None
        self._overwritten_ignored = omitted if conflicts else set()
        return changes

    def restore_paths(self, commit: str, paths: list[str], *,
                      before_apply: Callable[[], None] | None = None) -> list[tuple[str, str]]:
        """Put back only *paths*, of the files that changed since *commit*; the checkpoint stays."""
        with self._locked():
            return self._restore(commit, set(paths), before_apply=before_apply)

    def restore(self, commit: str) -> list[tuple[str, str]]:
        """Put back every file that changed since *commit*. Returns those changes."""
        with self._locked():
            return self._restore(commit)

    def _check_restore(self, paths: list[str], omitted: set[str]) -> None:
        """Never clear an ignored file or a nested repository through a file/directory replacement."""
        ignored = _Ignored(omitted, bool(self._ignore_case))

        def protect(path: Path) -> None:
            if path.relative_to(self.workdir).as_posix() in ignored:
                raise SnapshotError(f"Cannot replace {path}: the snapshot excludes it. No files were changed.")

        def check(directory: Path) -> None:
            try:
                (directory / ".git").lstat()
            except (FileNotFoundError, NotADirectoryError):
                return
            path = directory.relative_to(self.workdir).as_posix()
            raise SnapshotError(f"Cannot restore files: nested Git repository at {path}. "
                                "The checkpoint does not contain its files or history. "
                                "No files were changed; checkpoints were kept. "
                                "Restore other files individually or use Git for this repository.")

        def unreadable(error: OSError) -> None:
            raise error

        checked: set[Path] = set()
        try:
            for path in paths:
                target = self.workdir / path
                if omitted and target.exists():
                    protect(target)
                # Old file paths can now be inside a repository, even when that repository is not selected.
                for parent in target.parents:
                    if parent == self.workdir or parent in checked:
                        break
                    if omitted and parent.is_file():
                        protect(parent)
                    check(parent)
                    checked.add(parent)
                if target.is_dir() and not target.is_symlink():
                    # Do not follow links: removing a link does not remove the repository it points to.
                    for directory, dirs, files in os.walk(target, onerror=unreadable, followlinks=False):
                        check(Path(directory))
                        if omitted:
                            for name in itertools.chain(dirs, files):
                                protect(Path(directory) / name)
        except OSError as exc:
            raise SnapshotError(f"Cannot check restore paths: {exc}. "
                                "No files were changed; checkpoints were kept.") from None

    def _remove(self, path: str) -> None:
        import shutil
        target = self.workdir / path
        try:
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            else:
                target.unlink()
        except FileNotFoundError:
            pass
        parent = target.parent
        while parent != self.workdir and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
            parent = parent.parent

    def _clear_dir(self, path: str) -> None:
        import shutil
        target = self.workdir / path
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)

    def _restore(self, commit: str, wanted: set[str] | None = None, *,
                 before_apply: Callable[[], None] | None = None) -> list[tuple[str, str]]:
        changes, omitted = self._working_changes(commit)
        if wanted is not None:
            changes = [(status, path) for status, path in changes if path in wanted]
        self._check_restore([path for _, path in changes], omitted)
        if changes and before_apply:
            before_apply()
        to_checkout: list[str] = []
        for status, path in changes:
            if status == "A":
                self._remove(path)
            else:
                self._clear_dir(path)
                to_checkout.append(path)
        for i in range(0, len(to_checkout), 200):
            self._git("--literal-pathspecs", "checkout", commit, "--", *to_checkout[i:i + 200])
        return changes


def _status(now: Any, result: Any) -> str:
    """As changes_since() says it: A (the file is there now, and goes), D (it is not, and comes back), M."""
    return "D" if now is None else "A" if result is None else "M"


def _counts(old: bytes, new: bytes) -> tuple[int, int]:
    added = deleted = 0
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old.splitlines(), new.splitlines(),
                                                      autojunk=False).get_opcodes():
        deleted += (i2 - i1) if op in ("replace", "delete") else 0
        added += (j2 - j1) if op in ("replace", "insert") else 0
    return added, deleted


def _literal(path: str) -> str:
    """A path as a gitignore pattern that matches only itself."""
    out = "".join("\\" + ch if ch in "*?[]\\!#" else ch for ch in path)
    return out[:-1] + "\\ " if out.endswith(" ") else out
