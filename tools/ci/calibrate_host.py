"""Windows boundaries for a single admitted, foreground MC2b attempt."""

from __future__ import annotations

import ctypes as ct
import os
import re
import shutil
import subprocess
import sys
import threading
import time

from inputs import CACHE, NO_WINDOW, ROOT

QUIET_SECONDS = 20
QUIET_LIMIT = 180
OBSERVE_SECONDS = 20
GIB = 1 << 30
BUDGET = 3 * GIB // 2


class HostError(RuntimeError):
    """A missing admission or host observation invalidates the attempt."""


def _progress(stream) -> None:
    """Keep the runner's heartbeat without forwarding snippets of captured output."""
    with stream:
        for line in stream:
            match = re.match(
                rb"^\[heartbeat\] (?:test|self-check) alive t\+[\d:]+ last-out=\d+s",
                line,
            )
            if match:
                print(match[0].decode("ascii"), flush=True)
            elif line.startswith(b"[queue]"):
                print("[queue] CIQD", flush=True)


def enqueue(series: str, run_id: str, env: dict) -> int:
    """Give CIQD the foreground job so interruption also closes its entire child tree."""
    from freehand.runtime import winprocess

    client = shutil.which("ciq.exe")
    if not client:
        raise HostError("Missing ciq.exe on PATH")
    winprocess.enable_cli_interrupt()
    command = [
        client,
        "exec",
        "--project",
        "freehand",
        "--root",
        str(ROOT),
        "--label",
        "Fast",
        "--",
        sys.executable,
        "-B",
        "tools/ci/calibrate.py",
        "_admitted",
        series,
        run_id,
    ]
    env.pop("CI_QUEUE_WAIT_MS", None)
    read, write = os.pipe()
    with os.fdopen(read, "rb") as observer:
        with os.fdopen(write, "wb") as output, open(os.devnull, "rb") as stdin:
            process = winprocess.start_stdio(
                command,
                cwd=str(ROOT),
                env=env,
                stdin=stdin,
                stdout=output,
                stderr=output,
            )
        try:
            reader = threading.Thread(target=_progress, args=(observer,), daemon=True)
            reader.start()
            return process.wait()
        finally:
            process.close()
            reader.join()


def external() -> int:
    """Use only the aggregate. Never forward a sampler error containing CIM data."""
    try:
        output = subprocess.check_output(
            [
                "pwsh",
                "-NoProfile",
                "-NonInteractive",
                "-File",
                "tools/ci/calibrate_processes.ps1",
                "-Owner",
                str(os.getpid()),
            ],
            cwd=ROOT,
            creationflags=NO_WINDOW,
            stderr=subprocess.DEVNULL,
            timeout=15,
        ).strip()
    except subprocess.SubprocessError as exc:
        raise HostError("External workload sampling failed") from exc
    if not output.isdigit():
        raise HostError("Invalid workload count")
    return int(output)


def cpu_times() -> tuple[int, int]:
    """Return cumulative idle and total ticks, including idle ticks in kernel time."""
    idle, kernel, user = ct.c_uint64(), ct.c_uint64(), ct.c_uint64()
    if not ct.windll.kernel32.GetSystemTimes(
        ct.byref(idle), ct.byref(kernel), ct.byref(user)
    ):
        raise HostError("GetSystemTimes failed")
    return idle.value, kernel.value + user.value


def quiet(host: dict) -> None:
    """Charge only adjacent quiet intervals after admission, within a bounded preflight."""
    start = time.monotonic()
    since = None
    idle, total = cpu_times()
    samples = host["preflight"] = []
    while time.monotonic() - start < QUIET_LIMIT:
        count = external()
        new_idle, new_total = cpu_times()
        elapsed = new_total - total
        busy = elapsed - (new_idle - idle)
        if elapsed <= 0 or not 0 <= busy <= elapsed:
            raise HostError("Invalid system CPU sample")
        now = time.monotonic()
        samples.append(
            {
                "elapsed_s": now - start,
                "cpu_pct": 100 * busy / elapsed,
                "external": count,
            }
        )
        if count or 100 * busy >= 22 * elapsed:
            since = None
        elif since is None:
            since = now
        elif now - since >= QUIET_SECONDS:
            host["quiet_s"] = now - since
            return
        idle, total = new_idle, new_total
        time.sleep(2)
    raise HostError("Quiet window unavailable after admission")


class _PerformanceInfo(ct.Structure):
    _fields_ = [
        ("size", ct.c_uint32),
        *(
            (name, ct.c_size_t)
            for name in (
                "commit",
                "limit",
                "peak",
                "physical",
                "available",
                "cache",
                "kernel",
                "paged",
                "nonpaged",
                "page_size",
            )
        ),
        ("counts", ct.c_uint32 * 3),
    ]


def memory() -> tuple[int, int]:
    """Read current physical and commit availability in bytes, not boot-time peaks."""
    info = _PerformanceInfo()
    info.size = ct.sizeof(info)
    if not ct.windll.psapi.GetPerformanceInfo(ct.byref(info), info.size):
        raise HostError("GetPerformanceInfo failed")
    if not (
        info.page_size and info.physical >= info.available and info.limit >= info.commit
    ):
        raise HostError("Invalid memory counters")
    return info.available * info.page_size, (info.limit - info.commit) * info.page_size


def _observe_memory(host: dict) -> None:
    physical, commit = memory()
    for key, available, reserve in (
        ("physical", physical, 4 * GIB),
        ("commit", commit, 8 * GIB),
    ):
        item = host.setdefault(key, {"start_bytes": available, "min_bytes": available})
        item["min_bytes"] = min(item["min_bytes"], available)
        item["peak_delta_bytes"] = item["start_bytes"] - item["min_bytes"]
        item["headroom_bytes"] = item["min_bytes"] - reserve
    host["memory_samples"] = host.get("memory_samples", 0) + 1


def build(series: str, row: dict, host: dict, publish) -> None:
    """Observe the unmodified stage timer. Only the runner owns its timeout."""
    quiet(host)
    _observe_memory(host)
    available = min(
        host["physical"]["headroom_bytes"], host["commit"]["headroom_bytes"]
    )
    host["ram_cap"] = max(1, available // BUDGET)
    if row["workers"] > host["ram_cap"]:
        host["blocked"] = "ram_cap"
        return
    command = [
        "pwsh",
        "-NoProfile",
        "-NonInteractive",
        "-File",
        "tools/ci/build.ps1",
        "-Fast",
        "-SkipLaunch",
        "-NoCache",
        "-TestWorkers",
        str(row["workers"]),
        "-Calibration",
        f"v1-{series}-{row['run_id']}-{row['mode']}",
    ]
    # * Ordinary CI can clean its own bytecode between admissions, but not this series' warm cache.
    env = os.environ.copy()
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    env["PYTHONPYCACHEPREFIX"] = str(CACHE / "mc2b" / series / "pycache")
    samples = host["observations"] = []
    publish()
    start = time.monotonic()
    due = start + OBSERVE_SECONDS
    with subprocess.Popen(
        command,
        env=env,
        cwd=ROOT,
        creationflags=NO_WINDOW,
        stdin=subprocess.DEVNULL,
        stdout=sys.stdout,
        stderr=sys.stderr,
    ) as process:
        while True:
            try:
                host["build_exit_code"] = process.wait(timeout=2)
                _observe_memory(host)
                break
            except subprocess.TimeoutExpired:
                _observe_memory(host)
                if time.monotonic() >= due:
                    samples.append(
                        {"elapsed_s": time.monotonic() - start, "external": external()}
                    )
                    publish()
                    due += OBSERVE_SECONDS
    host["observed_s"] = time.monotonic() - start
    # * Conservative sampled headroom limits further increases. It cannot certify the true instantaneous peak.
    remaining = min(
        host["physical"]["headroom_bytes"], host["commit"]["headroom_bytes"]
    )
    host["observed_cap"] = min(
        host["ram_cap"], max(1, row["workers"] + remaining // BUDGET)
    )
