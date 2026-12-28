"""Opt-in Windows MC2b comparisons. A measurement is never a CI pass."""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path
from statistics import median

import calibrate_host as host
import inputs
from calibrate_evidence import (
    HISTORY,
    INVALID,
    InvalidEvidence,
    check,
    digest,
    inspect,
    read,
)
from inputs import CACHE, NO_WINDOW, ROOT, WINDOWS, sha256

GRID = (3, 6, 8, 12, 16, 20, 24, 28, 32)
MAX_CONTAMINATED_STREAK = 3
SHARDS, X, ORDERED = "sharded", "xdist-ord0", "xdist-ord1"
SERIES = CACHE / "mc2b"
ATTEMPTS = CACHE / "cal"
ID = re.compile("[0-9a-f]{16}")
FAILURES = (*INVALID, ImportError, RuntimeError, subprocess.SubprocessError)


class CalibrationAbort(RuntimeError):
    """Stop without advancing a point or reusing partial samples."""

    def __init__(self, reason: str, code: int = 3):
        super().__init__(reason)
        self.code = code


def publish(path: Path, data: dict) -> None:
    temp = path.with_suffix(".tmp")
    temp.write_text(
        json.dumps(data, allow_nan=False, indent=2) + "\n", encoding="utf-8"
    )
    temp.replace(path)


def _source() -> dict:
    """Pin the checkout and tools on both sides of the build's own inventory."""

    def git(*args):
        return subprocess.check_output(
            ["git", "--no-optional-locks", *args],
            cwd=ROOT,
            stderr=subprocess.DEVNULL,
            creationflags=NO_WINDOW,
        ).strip()

    head = git("rev-parse", "--verify", "HEAD").decode("ascii")
    check(re.fullmatch(r"[a-f0-9]{40,64}", head), "No valid HEAD")
    check(
        not git("status", "--porcelain=v1", "--untracked-files=all"),
        "Calibration needs a clean checkout",
    )
    return {
        "head": head,
        "lock_sha256": sha256(ROOT / "uv.lock"),
        "tree_sha256": digest([(name, sha256(ROOT / name)) for name in inputs.files()]),
        "tools_sha256": digest([inputs.tools(), inputs.windows_test_inputs()]),
    }


def _environment() -> dict:
    env = os.environ.copy()
    for key in tuple(env):
        if key.startswith("CI_QUEUE_") and key != "CI_QUEUE_WAIT_MS":
            continue
        if (
            key.startswith(("FREEHAND_CI_", "PYTEST_", "COVERAGE_"))
            or key.endswith(("TOKEN", "PASSWORD", "PRIVATE_KEY", "SECRET", "API_KEY"))
            or key
            in {
                "PYTHONPATH",
                "PYTHONHOME",
                "CI_QUEUE_WAIT_MS",
                "FREEHAND_HOME",
                "FREEHAND_UI_ARTIFACTS",
            }
        ):
            env.pop(key)
    env["UV_PROJECT_ENVIRONMENT"] = str(Path(sys.executable).parent.parent)
    return env


def _admitted(series: str, run_id: str) -> int:
    """Claim exactly one pending request of a live driver, after ciq sets its wait."""
    from freehand.runtime.filelock import hold

    check(ID.fullmatch(series) and ID.fullmatch(run_id), "Invalid ticket")
    folder = SERIES / series
    try:
        with hold(folder / "series.lock", blocking=False, existing_only=True):
            raise CalibrationAbort("Missing foreground driver")
    except BlockingIOError:
        pass
    state = read(folder / "summary.json")
    row = state["pending"]
    check(
        state["status"] == "running"
        and state["series"] == series
        and row["run_id"] == run_id
        and row["mode"] in (SHARDS, X, ORDERED)
        and row["workers"] in GRID,
        "No matching pending attempt",
    )
    receipt = folder / f"{run_id}.json"
    receipt.touch(exist_ok=False)
    info = {"run_id": run_id, "complete": False}
    try:
        wait = os.environ.get("CI_QUEUE_WAIT_MS", "")
        check(
            re.fullmatch("[0-9]{1,19}", wait) and int(wait) <= 2**63 - 1,
            "Missing or invalid CIQD admission",
        )
        info["queue_wait_ms"] = int(wait)
        publish(receipt, info)
        for key in tuple(os.environ):
            if key.startswith("CI_QUEUE_") and key != "CI_QUEUE_WAIT_MS":
                os.environ.pop(key)
        check(_source() == state["source"], "Checkout or tool drift at admission")
        scratch = ATTEMPTS / run_id
        history = scratch / HISTORY
        check(
            (sha256(history) if history.exists() else None) == state["history_sha256"],
            "Invalid history",
        )
        check(
            all(file == history for file in scratch.iterdir()),
            "Stale attempt directory",
        )
        host.build(series, row, info, lambda: publish(receipt, info))
        info["complete"] = True
    except (host.HostError, InvalidEvidence) as exc:
        info["error"] = str(exc)
    except FAILURES as exc:
        info["error"] = f"Admitted attempt failed ({type(exc).__name__})"
    publish(receipt, info)
    # * Transport failure and pytest failure must not share a return code.
    return 0


def _artifacts(path: Path) -> str:
    return digest(
        {file.name: sha256(file) for file in path.iterdir() if file.is_file()}
    )


def _reason(exc: Exception) -> str:
    if isinstance(exc, (InvalidEvidence, host.HostError, CalibrationAbort)):
        return str(exc)
    return f"Calibration failed ({type(exc).__name__})"


class Series:
    """Commit each attempt, but allow continuation only after a complete comparison."""

    def __init__(self, path: Path):
        self.path = path
        self.summary = path / "summary.json"
        self.results = path / "results.jsonl"
        self.frozen = path / "frozen" / HISTORY
        self.state = {}

    def open(self, source: dict | None, override: bool) -> None:
        if source is not None:
            self.results.touch(exist_ok=False)
            self.state = {
                "schema_version": 1,
                "series": self.path.name,
                "source": source,
                "history_sha256": None,
                "warmups": {},
                "comparisons": [],
                "rejected_runs": [],
                "contaminated_runs": [],
                "blocked_runs": [],
                "attempts": 0,
                "phase": "runner",
                "workers": GRID[0],
                "status": "ready",
            }
        else:
            state = self.state = read(self.summary)
            seal = state.pop("checkpoint", None)
            check(
                state["status"] in {"ready", "review"} and seal == digest(state),
                "No completed checkpoint",
            )
            check(
                state["series"] == self.path.name and state["schema_version"] == 1,
                "Wrong series",
            )
            check(state["results_sha256"] == sha256(self.results), "Changed results")
            check(
                state["history_sha256"] == sha256(self.frozen), "Changed frozen history"
            )
            check(_source() == state["source"], "Checkout or tool drift")
            for line in self.results.read_text(encoding="utf-8").splitlines():
                row = json.loads(line)
                check(
                    _artifacts(self.path / row["evidence_dir"])
                    == row["artifacts_sha256"],
                    "Changed evidence",
                )
            if state["status"] == "review":
                check(override, "Review the runner result before --allow-slower-xdist")
                state["runner_override"] = True
            else:
                check(not override, "No runner decision pending")
        self.state["status"] = "running"
        publish(self.summary, self.state)

    def _admission(self, row: dict) -> int:
        """Classify contamination solely from observations, even on a failing stage."""
        code = 0
        try:
            code = host.enqueue(self.path.name, row["run_id"], _environment())
        except KeyboardInterrupt:
            code = 130
        except FAILURES as exc:
            row["errors"].append(_reason(exc))
            code = 1
        row["ciq_exit_code"] = code
        if code:
            row["stop"] = f"CIQD interrupted or failed (exit {code})"
            if row["errors"]:
                row["stop"] += f" {row['errors'][0]}"
        receipt = self.path / (row["run_id"] + ".json")
        try:
            info = read(receipt)
            check(info["run_id"] == row["run_id"], "Wrong admission receipt")
            row["host"] = info
            seen = info.get("observations", [])
            row["contaminated"] = any(sample["external"] > 0 for sample in seen)
            row["queue_wait_ms"] = info.get("queue_wait_ms")
            if info.get("error"):
                row["errors"].append(info["error"])
                row.setdefault("stop", info["error"])
            check(
                info["complete"] is True
                and type(row["queue_wait_ms"]) is int
                and row["queue_wait_ms"] >= 0,
                "Incomplete CIQD admission or host guard",
            )
            check(info["quiet_s"] >= host.QUIET_SECONDS, "Missing quiet interval")
            check(
                type(info["ram_cap"]) is int and info["ram_cap"] >= 1,
                "Invalid RAM or commit cap",
            )
            if info["ram_cap"] < row["workers"]:
                check(
                    info["blocked"] == "ram_cap" and "build_exit_code" not in info,
                    "RAM gate bypass",
                )
                row["blocked"] = "ram_cap"
            else:
                check(
                    type(info["memory_samples"]) is int
                    and info["memory_samples"] >= 2
                    and type(info["observed_cap"]) is int
                    and 1 <= info["observed_cap"] <= info["ram_cap"]
                    and all(
                        type(info[key]["headroom_bytes"]) is int
                        and type(info[key]["peak_delta_bytes"]) is int
                        and info[key]["peak_delta_bytes"] >= 0
                        for key in ("physical", "commit")
                    )
                    and isinstance(info["observations"], list)
                    and type(info["build_exit_code"]) is int
                    and type(info["observed_s"]) in (int, float)
                    and info["observed_s"] >= 0
                    and all(
                        type(s["external"]) is int and s["external"] >= 0 for s in seen
                    )
                    and (info["observed_s"] < host.OBSERVE_SECONDS + 2 or seen),
                    "Incomplete observation",
                )
                if info["observed_cap"] < row["workers"]:
                    row["blocked"] = "observed_cap"
                if info["build_exit_code"] != 0:
                    row["errors"].append("Build failed")
                    if info["build_exit_code"] == 124:
                        row["stop"] = "timeout"
        except INVALID as exc:
            row.setdefault(
                "stop", _reason(exc) if receipt.exists() else "Missing CIQD receipt"
            )
        if receipt.exists():
            try:
                receipt.rename(ATTEMPTS / row["run_id"] / "host.json")
            except OSError as exc:
                # * Leave the original receipt in place and still inspect the stage for contained failures.
                row["errors"].append(_reason(exc))
                row.setdefault("stop", "Cannot archive admission receipt")
        return code

    def _freeze(self, row: dict, scratch: Path) -> None:
        from duration_plugin import update_history

        check(
            row["warmup"] and row["mode"] == X and row["workers"] == 8,
            "Invalid first warmup",
        )
        self.frozen.parent.mkdir()
        update_history(self.frozen.parent, scratch / "durations_report.json", full=True)
        self.state["history_sha256"] = sha256(self.frozen)
        for key in ("corpus", "inventory_sha256", "before_sha256", "timed_sha256"):
            self.state[key] = row[key]

    def _attempt(self, config: tuple, side: str, warmup: bool, rejected: int) -> dict:
        mode, n = config
        run_id = secrets.token_hex(8)
        state = self.state
        scratch = ATTEMPTS / run_id
        scratch.mkdir(parents=True)
        row = {
            "run_id": run_id,
            "phase": state["phase"],
            "point": len(state["comparisons"]) + 1,
            "mode": mode,
            "workers": n,
            "side": side,
            "warmup": warmup,
            "history_sha256": state["history_sha256"],
            "contaminated": False,
            "errors": [],
            "failed_tests": [],
        }
        state["pending"] = row
        publish(self.summary, state)
        print(
            f"[{run_id}] {mode} N={n} {'warmup' if warmup else side} requesting CIQD",
            flush=True,
        )
        code = 0
        try:
            if state["history_sha256"]:
                history = self.frozen.read_bytes()
                (scratch / HISTORY).write_bytes(history)
                check(
                    sha256(scratch / HISTORY) == state["history_sha256"],
                    "Changed history before admission",
                )
            code = self._admission(row)
            # * Only a preflight block has no stage. Even a reserve breach must retain any test failures.
            if row.get("blocked") != "ram_cap":
                inspect(scratch, row, state)
            check(_source() == state["source"], "Checkout or tool drift after attempt")
            if state["history_sha256"]:
                check(
                    sha256(self.frozen) == state["history_sha256"],
                    "Changed frozen history",
                )
            if not (
                row["errors"]
                or row["contaminated"]
                or "stop" in row
                or row.get("blocked")
            ):
                if not state["history_sha256"]:
                    self._freeze(row, scratch)
                if mode == ORDERED:
                    state["ordered_sha256"] = row["after_sha256"]
        except KeyboardInterrupt:
            code = 130
            row["stop"] = "Interrupted"
        except FAILURES as exc:
            row["errors"].append(_reason(exc))
            row.setdefault("stop", row["errors"][-1])
        bucket = "runs"
        # * A clean attempt (accepted or rejected) breaks the streak, including at the end of warmup.
        current = state["active"][side]
        streak = current.pop("contamination_streak", 0)
        if row["contaminated"]:
            bucket = "contaminated"
            row["contamination_streak"] = current["contamination_streak"] = streak + 1
            if streak + 1 >= MAX_CONTAMINATED_STREAK:
                row.setdefault("stop", "Consecutive contamination limit reached")
            state["contaminated_runs"].append(row)
        elif row["errors"] or "stop" in row:
            bucket = "failures"
            state["rejected_runs"].append(row)
            row["rejection_number"] = rejected + 1
            current["warmup_rejected" if warmup else "rejected"] = rejected + 1
            if rejected >= 3:
                row.setdefault("stop", "Rejection budget exceeded")
        elif row.get("blocked"):
            bucket = "blocked"
            state["blocked_runs"].append(row)
        elif mode == X:
            caps = state.setdefault("sampled_caps", {})
            cap = row["host"]["observed_cap"]
            caps[str(n)] = min(cap, caps.get(str(n), cap))
        row["outcome"] = bucket
        row["evidence_dir"] = f"{bucket}/{run_id}"
        target = self.path / row["evidence_dir"]
        target.parent.mkdir(exist_ok=True)
        scratch.rename(target)
        row["artifacts_sha256"] = _artifacts(target)
        with self.results.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, allow_nan=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        del state["pending"]
        state["attempts"] += 1
        publish(self.summary, state)
        print(f"[{run_id}] {bucket} {row.get('duration_ms', '-')} ms", flush=True)
        if "stop" in row:
            raise CalibrationAbort(row["stop"], code or 3)
        return row

    def _sample(self, config, side, point, *, warmup=False) -> bool:
        """Replacements stay on the same side. Warmups have a separate rejection budget."""
        if self.state["phase"] == "workers" and side == "B":
            cap = self.state["sampled_caps"].get(str(point["A"]["workers"]))
            if cap is not None and config[1] > cap:
                point["cap"] = cap
                point["reason"] = "Observed headroom limits the next step"
                return False
        key = f"{config[0]}-{config[1]}"
        if warmup and key in self.state["warmups"]:
            return True
        rejected = 0 if warmup else point[side]["rejected"]
        while True:
            row = self._attempt(config, side, warmup, rejected)
            if row["outcome"] == "failures":
                rejected += 1
            elif row["outcome"] == "blocked":
                cap = row["host"][row["blocked"]]
                if (
                    self.state["phase"] != "workers"
                    or side != "B"
                    or cap < point["A"]["workers"]
                ):
                    raise CalibrationAbort("Insufficient RAM or commit for comparison")
                point["cap"] = cap
                point["reason"] = (
                    "Admission RAM or commit cap"
                    if row["blocked"] == "ram_cap"
                    else "Observed memory reserve exhausted"
                )
                return False
            elif row["outcome"] == "runs":
                evidence = {
                    key: row[key] for key in ("run_id", "counts", "evidence_dir")
                }
                if warmup:
                    self.state["warmups"][key] = evidence
                else:
                    point[side]["runs"].append(evidence)
                    point[side]["times_ms"].append(row["duration_ms"])
                    for resource in ("physical", "commit"):
                        sample = row["host"][resource]
                        memory = point[side].setdefault(resource, {})
                        for key, select in (
                            ("headroom_bytes", min),
                            ("peak_delta_bytes", max),
                        ):
                            memory[key] = select(
                                memory.get(key, sample[key]), sample[key]
                            )
                return True

    def _pair(self, point: dict, configs: dict) -> None:
        for side in ("B", "A") if self.state["phase"] == "runner" else ("A", "B"):
            if not self._sample(configs[side], side, point, warmup=True):
                return
        # * Integer cross-products keep all four decision boundaries exact, even for long stages.
        for size in (3, 5):
            while len(point["B"]["times_ms"]) < size:
                for side, config in configs.items():
                    if not self._sample(config, side, point):
                        return
            spread = False
            for side in configs:
                samples = point[side]["times_ms"]
                center = point[side]["median_ms"] = median(samples)
                span = max(samples) - min(samples)
                point[side]["spread"] = span / center
                spread |= 10 * span > center
            a, b = point["A"]["median_ms"], point["B"]["median_ms"]
            if size == 3 and (103 * b <= 100 * a <= 107 * b or spread):
                point["extended"] = True
                continue
            point.update(speedup=(a - b) / b, accepted=100 * a >= 105 * b)
            break

    def run(self) -> None:
        state = self.state
        phase, n = state["phase"], state["workers"]
        if phase == "runner":
            configs = {"A": (SHARDS, 8), "B": (X, 8)}
        elif phase == "workers":
            configs = {"A": (X, n), "B": (X, GRID[GRID.index(n) + 1])}
        else:
            configs = {"A": (X, n), "B": (ORDERED, n)}
        point = state["active"] = {"phase": phase}
        for side, (mode, workers) in configs.items():
            point[side] = {
                "mode": mode,
                "workers": workers,
                "times_ms": [],
                "runs": [],
                "rejected": 0,
            }
        self._pair(point, configs)
        state["comparisons"].append(state.pop("active"))
        state["status"] = "ready"
        if phase == "runner":
            state["phase"] = "workers"
            if not point["accepted"]:
                state["status"] = "review"
        elif phase == "workers":
            candidate = configs["B"][1]
            if point.get("accepted"):
                state["workers"] = candidate
            if not point.get("accepted") or state["workers"] == GRID[-1]:
                state["phase"] = "ordering"
        else:
            state["ordering"] = point["accepted"]
            state["status"] = "complete"
        state["results_sha256"] = sha256(self.results)
        state["checkpoint"] = digest(state)
        publish(self.summary, state)
        print(json.dumps(point), flush=True)
        print(f"{self.path.name} {state['status']} ({state['phase']})", flush=True)


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(
        description=__doc__,
        allow_abbrev=False,
        epilog="Runs one comparison per call. Read .ci_cache/mc2b/ID/summary.json before continuing. "
        "Exit 3 stops for triage. CIQD errors retain the client exit code.",
    )
    commands = parser.add_subparsers(required=True)
    commands.add_parser(
        "start", help="Freeze history and compare 8 shards with 8 xdist workers"
    )
    resume = commands.add_parser(
        "next", help="Measure one adjacent worker pair or ordering", allow_abbrev=False
    )
    resume.add_argument(
        "series", help="16-digit lowercase hexadecimal ID under .ci_cache/mc2b"
    )
    resume.add_argument(
        "--allow-slower-xdist",
        action="store_true",
        help="Proceed after reviewing xdist below +5%%",
    )
    internal = len(argv) == 3 and argv[0] == "_admitted"
    if not internal:
        args = parser.parse_args(argv)
        series = getattr(args, "series", None)
        if series is not None and not ID.fullmatch(series):
            parser.error("Invalid series ID")
    try:
        check(WINDOWS and Path.cwd() == ROOT, "Run from the Windows checkout root")
        venv = os.environ.get("UV_PROJECT_ENVIRONMENT") or CACHE / "venv313"
        check(
            Path(sys.executable) == Path(os.path.abspath(venv)) / "Scripts/python.exe",
            "Use the local CI interpreter",
        )
        if internal:
            return _admitted(*argv[1:])
        from freehand.runtime.filelock import hold

        source = None if series else _source()
        folder = SERIES / (series or secrets.token_hex(8))
        if not series:
            folder.mkdir(parents=True)
        print(f"MC2b {folder.relative_to(ROOT).as_posix()}/summary.json", flush=True)
        with hold(folder / "series.lock", blocking=False, existing_only=bool(series)):
            driver = Series(folder)
            driver.open(source, getattr(args, "allow_slower_xdist", False))
            try:
                driver.run()
            except (KeyboardInterrupt, Exception) as exc:
                driver.state.update(status="aborted", reason=_reason(exc))
                publish(driver.summary, driver.state)
                raise
    except KeyboardInterrupt:
        return 130
    except BlockingIOError:
        print("Series already in use", file=sys.stderr)
        return 1
    except FAILURES as exc:
        print(_reason(exc), file=sys.stderr)
        return exc.code if isinstance(exc, CalibrationAbort) else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
