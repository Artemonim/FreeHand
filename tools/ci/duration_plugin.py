"""Optional pytest timings for local CI.

The controller publishes one report with phase totals and first-item setup costs.
The version 1 caches map node IDs to either the last five adjusted observations
(`samples`) or their lower medians (`durations`). Neither cache grants CI trust.
"""

from __future__ import annotations

from collections import defaultdict
import json
import math
import os
from pathlib import Path
from statistics import median_low
import sys
import tempfile

import pytest


WINDOW = 5
DURATIONS = "freehand-test-durations"
SAMPLES = "freehand-test-duration-samples"


def _write(path: Path, data: dict) -> None:
    """Publish only complete documents, including when a run is interrupted."""
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        temp = Path(directory) / path.name
        temp.write_text(
            json.dumps(data, allow_nan=False, sort_keys=True), encoding="utf-8"
        )
        temp.replace(path)


def _seconds(value) -> bool:
    return type(value) in (int, float) and 0 <= value and math.isfinite(value)


def _read(path: Path, schema: str) -> dict:
    """Ignore invalid data but propagate I/O errors so a failed read prevents replacement."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(data, dict)
            or data.get("format") != schema
            or type(data.get("version")) is not int
            or data["version"] != 1
        ):
            return {}
        values = data.get("durations" if schema == DURATIONS else "samples")
        if not isinstance(values, dict):
            return {}
        for value in values.values():
            if schema == DURATIONS:
                if not _seconds(value):
                    return {}
            elif not (
                isinstance(value, list)
                and 0 < len(value) <= WINDOW
                and all(map(_seconds, value))
            ):
                return {}
        return values
    except (FileNotFoundError, ValueError, OverflowError, RecursionError):
        return {}


def update_history(cache: Path, report: Path, *, full: bool) -> None:
    """Merge a successful run and prune retired tests only with a complete inventory."""
    data = json.loads(report.read_text(encoding="utf-8"))
    timings, starts = data["durations"], data["worker_start_setup"]
    if not timings or not isinstance(starts, dict):
        return
    history_path = cache / "test_durations.json"
    samples_path = cache / "test_duration_samples.json"
    _read(history_path, DURATIONS)
    previous = _read(samples_path, SAMPLES)
    samples = {} if full else previous.copy()
    for nodeid, seconds in timings.items():
        startup = starts.get(nodeid, 0)
        if not _seconds(seconds) or not _seconds(startup):
            raise ValueError("Invalid pytest timing")
        adjusted = max(0.0, seconds - startup)
        samples[nodeid] = (previous.get(nodeid, []) + [adjusted])[-WINDOW:]
    durations = {key: median_low(values) for key, values in samples.items()}
    _write(samples_path, {"format": SAMPLES, "version": 1, "samples": samples})
    _write(history_path, {"format": DURATIONS, "version": 1, "durations": durations})


def _order(items: list, history: dict, workers: int) -> list:
    """Fit weighted module groups into worksteal's fixed initial queue lengths."""
    known = [history[item.nodeid] for item in items if item.nodeid in history]
    if not known:
        return items
    # * The typical observed test is a better estimate for new items than a zero cost.
    default = median_low(known)
    weights = [history.get(item.nodeid, default) for item in items]
    modules = [item.nodeid.partition("::")[0] for item in items]
    capacity = []
    remaining = len(items)
    for n in range(workers, 0, -1):
        size = remaining // n
        remaining -= size
        capacity.append(size)

    # * Split modules only above one worker's fair share. Smaller groups can
    # * start a nested CI pipeline on every worker simultaneously.
    target = sum(weights) / workers
    groups = []
    start = 0
    weight = 0.0
    for i, cost in enumerate(weights):
        if i > start and (modules[i] != modules[start] or weight + cost > target):
            groups.append((weight, start, i))
            weight = 0.0
            start = i
        weight += cost
    groups.append((weight, start, len(items)))

    loads = [0.0] * workers
    queues = [defaultdict(list) for _ in capacity]
    for _, start, end in sorted(groups, key=lambda group: -group[0]):
        while start < end:
            free = [i for i, slots in enumerate(capacity) if slots]
            fits = [i for i in free if capacity[i] >= end - start]
            index = min(fits or free, key=loads.__getitem__)
            stop = min(end, start + capacity[index])
            queues[index][modules[start]].extend(range(start, stop))
            loads[index] += sum(weights[start:stop])
            capacity[index] -= stop - start
            start = stop

    # * Start heavy modules early, restoring fixture order inside each module.
    ordered = []
    for queue in queues:
        by_cost = sorted(queue.values(), key=lambda ids: -sum(weights[i] for i in ids))
        for indices in by_cost:
            ordered.extend(items[i] for i in sorted(indices))
    if any(capacity) or sorted(map(id, ordered)) != sorted(map(id, items)):
        return items
    return ordered


def _diagnostic(exc: Exception) -> None:
    print(
        f"Optional pytest timing data unavailable ({type(exc).__name__})",
        file=sys.stderr,
    )


class _Controller:
    """Collect reports once, using xdist's originating node as the process identity."""

    def __init__(self, config):
        self.timings = defaultdict(float)
        self.starts = {}
        self.started = set()
        self.history = {}
        self.dist = config.getoption("dist", default="no")
        path = os.environ.get("FREEHAND_CI_DURATION_HISTORY")
        if path and os.environ.get("FREEHAND_CI_DURATION_ORDERING") == "1":
            try:
                self.history = _read(Path(path), DURATIONS)
            except OSError as exc:
                _diagnostic(exc)

    @pytest.hookimpl(optionalhook=True)
    def pytest_configure_node(self, node):
        # * Workers must share one snapshot even if a different run publishes history.
        node.workerinput["ci_durations"] = self.history
        node.workerinput["ci_dist"] = self.dist

    def pytest_runtest_logreport(self, report):
        try:
            if report.when not in {"setup", "call", "teardown"}:
                return
            worker = getattr(report, "node", None)
            if (
                report.when == "call"
                and not report.skipped
                and worker not in self.started
            ):
                # * Before the first real call, the only recorded phase is its setup.
                self.starts[report.nodeid] = self.timings[report.nodeid]
                self.started.add(worker)
            self.timings[report.nodeid] += report.duration
        except Exception as exc:
            _diagnostic(exc)

    def pytest_sessionfinish(self):
        path = os.environ.get("FREEHAND_CI_DURATION_REPORT")
        if path:
            try:
                _write(
                    Path(path),
                    {"durations": self.timings, "worker_start_setup": self.starts},
                )
            except Exception as exc:
                _diagnostic(exc)


def pytest_configure(config):
    if not hasattr(config, "workerinput"):
        try:
            config.pluginmanager.register(_Controller(config))
        except Exception as exc:
            _diagnostic(exc)


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    try:
        info = getattr(config, "workerinput", {})
        history = info.get("ci_durations")
        workers = info.get("workercount", 0)
        if history and info.get("ci_dist") == "worksteal" and workers >= 2:
            items[:] = _order(items, history, workers)
    except Exception as exc:
        # * A bad estimate must leave the original collection intact on every worker.
        _diagnostic(exc)
