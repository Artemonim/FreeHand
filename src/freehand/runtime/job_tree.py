"""Bounded, content-free snapshots of active jobs in one delegated Freehand run."""
from __future__ import annotations

import contextlib
import hashlib
import json
import re
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any, Iterable, Iterator

if __package__:
    from . import atomicfile, subagent_config
else:
    import atomicfile
    import subagent_config


FILENAME = "freehand-jobs.json"
_MAX_BYTES = 8192
_MAX_JOBS = 16
_MAX_DEPTH = 4
_FIELDS = {"job_id", "label", "state", "started_ms", "progress_ms", "waiting", "children"}


def route_id(provider: str, alias: str) -> str:
    """Identify a route for display only, without copying its alias into the snapshot."""
    return hashlib.sha256(f"{provider}\0{alias}".encode("utf-8", "surrogatepass")).hexdigest()[:16]


def route_index(models: dict[str, Any]) -> dict[tuple[str, str], str]:
    """Resolve only unambiguous matches within the observer's own provider catalog."""
    routes = {}
    for alias, entry in models.items():
        provider = entry["provider"]
        key = (provider, route_id(provider, alias))
        routes[key] = provider if key in routes else alias
    return routes


def _valid(tree: Any) -> bool:
    """Apply the same closed schema to the complete document at both ends of each hop."""
    left = _MAX_JOBS

    def valid_children(rows: Any, depth: int) -> bool:
        nonlocal left
        if not isinstance(rows, list) or len(rows) > left or (rows and depth > _MAX_DEPTH):
            return False
        left -= len(rows)
        for row in rows:
            if not isinstance(row, dict) or row.keys() not in (_FIELDS, _FIELDS | {"route_id"}):
                return False
            if "route_id" in row and (not isinstance(row["route_id"], str)
                                      or not re.fullmatch(r"[0-9a-f]{16}", row["route_id"])):
                return False
            key, label, state = row["job_id"], row["label"], row["state"]
            start, last = row["started_ms"], row["progress_ms"]
            if (not isinstance(key, str) or not re.fullmatch(r"b?job_[0-9a-f]{32}", key)
                    or type(start) is not int or type(last) is not int or not 0 <= start <= last < 2**63
                    or type(row["waiting"]) is not bool):
                return False
            if key.startswith("bjob_"):
                if "route_id" in row or label not in ("bash", "cmd", "powershell") or state != "running":
                    return False
            elif (label not in subagent_config.PROVIDERS
                  or state not in ("queued", "running", "no_progress", "finished")):
                return False
            if (label != "Freehand" and row["children"]) or not valid_children(row["children"], depth + 1):
                return False
        return True

    return (isinstance(tree, dict) and tree.keys() == {"children", "truncated"}
            and type(tree["truncated"]) is bool and valid_children(tree["children"], 1))


def read(path: Path) -> dict[str, Any] | None:
    """A bad snapshot never invalidates an independent progress observation."""
    try:
        with path.open("rb", buffering=0) as stream:
            raw = stream.read(_MAX_BYTES + 1)
        if len(raw) <= _MAX_BYTES:
            tree = json.loads(raw.decode("ascii"))
            if _valid(tree):
                return tree
    except (OSError, ValueError, RecursionError):
        pass
    return None


def view(tree: dict[str, Any] | None, now: float,
         routes: dict[tuple[str, str], str] | None = None) -> dict[str, Any]:
    """Compute ages at the observing end. Monotonic time is shared across local processes."""
    def describe(rows: list[dict[str, Any]]) -> dict[str, Any]:
        waiting, children = [], []
        for row in rows:
            key = row["job_id"]
            if row["waiting"]:
                waiting.append(key)
            item = dict(job_id=key, state=row["state"], age_s=round(max(0, now - row["started_ms"] / 1000), 3),
                        idle_s=round(max(0, now - row["progress_ms"] / 1000), 3))
            if key.startswith("bjob_"):
                item.update(kind="bash_jobs", description=row["label"])
            else:
                provider = row["label"]
                route = (routes or {}).get((provider, row.get("route_id")), provider)
                item.update(kind="subagent_jobs", route=route)
            if row["children"]:
                item.update(describe(row["children"]))
            children.append(item)
        return dict(waiting_on=waiting, children=children)

    result = describe(tree["children"] if tree else [])
    if tree and tree["truncated"]:
        result["children_truncated"] = True
    return result


class Registry:
    """One writer coalesces both managers' changes, including a final empty snapshot."""

    def __init__(self, path: Path, interval: float) -> None:
        self.path, self.interval = path, interval
        self._jobs: dict[str, dict[str, Any]] = {}
        self._waiting: Counter[str] = Counter()
        self._lock = threading.Lock()
        self._next_write = 0.0
        self._dirty = self._scheduled = False

    def record(self, key: str, label: str, state: str, started: float, last: float, *, foreground: bool,
               nested: dict[str, Any] | None = None, route_id: str | None = None) -> None:
        """Keep only enums and opaque identifiers. Aliases and tool descriptions can contain secrets."""
        row = dict(job_id=key, label=label, state=state, started_ms=int(started * 1000), progress_ms=int(last * 1000),
                   waiting=foreground, children=nested["children"] if nested else [],
                   truncated=bool(nested and nested["truncated"]))
        if route_id is not None:
            row["route_id"] = route_id
        with self._lock:
            if self._jobs.get(key) != row:
                self._jobs[key] = row
                self._schedule()

    def command(self, key: str, *, progress: float | None = None, handoff: bool = False) -> None:
        with self._lock:
            row = self._jobs.get(key)
            if row is not None and (progress is not None or (handoff and row["waiting"])):
                if progress is not None:
                    row["progress_ms"] = int(progress * 1000)
                if handoff:
                    row["waiting"] = False
                self._schedule()

    def remove(self, key: str) -> None:
        with self._lock:
            if self._jobs.pop(key, None) is not None:
                self._schedule()

    @contextlib.contextmanager
    def waiting(self, keys: Iterable[str]) -> Iterator[None]:
        """Track only the selected targets, and only for the duration of a blocking wait."""
        targets = tuple(keys)
        with self._lock:
            self._waiting.update(targets)
            self._schedule()
        try:
            yield
        finally:
            with self._lock:
                self._waiting -= Counter(targets)
                self._schedule()

    def _schedule(self) -> None:
        self._dirty = True
        if self._scheduled:
            return
        self._scheduled = True
        # * Replacement can wait for a Windows reader. Neither job deadlines nor manager locks wait for it.
        try:
            writer = threading.Timer(max(0, self._next_write - time.monotonic()), self._flush)
            writer.daemon = False
            writer.start()
        except (OSError, RuntimeError):
            # * Thread creation can fail during shutdown. A later change can try again.
            self._scheduled = False

    def _snapshot(self) -> dict[str, Any]:
        # * Reserve space for direct wait targets before slicing deeper levels of the tree.
        rows = sorted(self._jobs.values(), key=lambda r: not (r["waiting"] or self._waiting[r["job_id"]]))
        truncated = False
        left = _MAX_JOBS

        def take(items: list[dict[str, Any]], depth: int) -> list[dict[str, Any]]:
            nonlocal left, truncated
            selected = items[:left] if depth <= _MAX_DEPTH else []
            truncated |= len(selected) < len(items)
            left -= len(selected)
            result = []
            for item in selected:
                row = dict(item, children=take(item["children"], depth + 1))
                if depth == 1:
                    truncated |= row.pop("truncated")
                    row["waiting"] |= bool(self._waiting[row["job_id"]])
                result.append(row)
            return result

        children = take(rows, 1)
        return dict(children=children, truncated=truncated)

    def _flush(self) -> None:
        with self._lock:
            self._dirty = False
            tree = self._snapshot()
        try:
            if _valid(tree):
                raw = json.dumps(tree, separators=(",", ":")).encode("ascii")
                if len(raw) <= _MAX_BYTES:
                    atomicfile.write_bytes(self.path, raw)
        except (OSError, ValueError):
            # * A busy or missing relay directory must not affect jobs or the progress counter.
            pass
        finally:
            with self._lock:
                self._scheduled = False
                self._next_write = time.monotonic() + self.interval
                if self._dirty:
                    self._schedule()
