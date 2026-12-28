"""Deterministic calibration driver contracts through calibrate.main with external boundaries scripted."""
from __future__ import annotations

import hashlib
import importlib
import importlib.metadata
import json
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest


REPO = Path(__file__).resolve().parents[1]
GIB = 1024 ** 3
INV_SHA = "b" * 64
PRIVATE_MARK = "private-cal-path-5e4c3b2a"

BASE_CASES = [(f"tests/test_mod.py::test_t{i}", "tests.test_mod", f"test_t{i}") for i in range(16)]
CONTAIN_NAMES = (
    "test_settings_polling_tolerates_concurrent_credential_saves_on_windows",
    "test_expired_handshake_and_pending_request_allow_fresh_request",
    "test_background_server_records_mode_and_reuses_only_matching_requests",
)


class _CiqProcess:
    """Process handle returned by the substituted Windows process launcher for host.enqueue."""

    def __init__(self, code: int, stream):
        self._code = code
        self._stream = stream

    def wait(self):
        return self._code

    def close(self):
        # * Closing the pipe write end lets host.enqueue's progress reader reach EOF before reader.join().
        if not self._stream.closed:
            self._stream.close()


class _DriverBoundary:
    """Simulate the external CIQD service: write attempt artifacts and admission receipts into scratch."""

    def __init__(self, cal_module, repo_root: Path, source_head: str):
        self.cal = cal_module
        self.repo_root = repo_root
        self.source_head = source_head
        self.queue = []
        self.calls = []

    def plan(self, *specs):
        self.queue.extend(specs)

    def run_admitted(self, series_id: str, run_id: str) -> int:
        series_dir = self.cal.SERIES / series_id
        state = json.loads((series_dir / "summary.json").read_text(encoding="utf-8"))
        pending = state["pending"]
        self.calls.append((pending["side"], pending["mode"], pending["workers"], pending["warmup"]))
        if not self.queue:
            raise AssertionError("driver requested an unplanned extra attempt")
        spec = self.queue.pop(0)

        if spec.get("mutate_frozen_during_run"):
            frozen = series_dir / "frozen" / "test_durations.json"
            frozen.write_bytes(frozen.read_bytes() + b"\n")
        if spec.get("mutate_source"):
            (self.repo_root / "tracked.py").write_text("VALUE = 2\n", encoding="utf-8")

        scratch = self.cal.ATTEMPTS / run_id
        assert scratch.is_dir(), "driver did not pre-create attempt scratch"

        info = self._receipt(run_id, pending["workers"], spec)
        receipt_path = series_dir / f"{run_id}.json"
        if not spec.get("omit_receipt"):
            receipt_path.write_text(json.dumps(info), encoding="utf-8")

        if not (info.get("blocked") == "ram_cap"):
            self._write_artifacts(scratch, run_id, state, pending, spec)
        return spec.get("ciq_exit_code", 0)

    def _receipt(self, run_id: str, workers: int, spec: dict) -> dict:
        external = spec.get("external", 0)
        test_ok = not spec.get("fail_test") and not spec.get("contain")
        duration_ms = spec.get("duration_ms", 10000)
        info = {
            "run_id": run_id,
            "complete": True,
            "queue_wait_ms": spec.get("queue_wait_ms", 11),
            "quiet_s": self.cal.host.QUIET_SECONDS + 1.0,
            "ram_cap": spec.get("ram_cap", 64),
            "observed_cap": spec.get("observed_cap", 64),
            "memory_samples": 3,
            "physical": {"headroom_bytes": 20 * GIB, "peak_delta_bytes": GIB},
            "commit": {"headroom_bytes": 30 * GIB, "peak_delta_bytes": 2 * GIB},
            "observations": [{"elapsed_s": 1.0, "external": external}],
            "build_exit_code": spec.get("build_exit_code", 0 if test_ok else 1),
            "observed_s": max(1.0, duration_ms / 1000.0 + 0.5),
        }
        if info["ram_cap"] < workers:
            info["blocked"] = "ram_cap"
            info.pop("build_exit_code", None)
        if "receipt_mutate" in spec:
            spec["receipt_mutate"](info)
        return info

    def _write_artifacts(self, scratch: Path, run_id: str, state: dict, pending: dict, spec: dict) -> None:
        mode, n = pending["mode"], pending["workers"]
        test_ok = not spec.get("fail_test") and not spec.get("contain")
        duration_ms = spec.get("duration_ms", 10000)
        cases = list(BASE_CASES)
        failures = {}
        if spec.get("fail_test"):
            failures[0] = f"AssertionError: C:/Users/{PRIVATE_MARK}/secret.py [Errno 13]"
        if spec.get("contain"):
            contain_name = spec["contain"]
            cases[0] = (f"tests/test_contain.py::{contain_name}", "tests.test_contain", contain_name)
            failures[0] = f"AssertionError: C:/Users/{PRIVATE_MARK}/secret.py"
        xml_total = xml_passed = xml_skipped = xml_failed = 0

        def write_suite(path: Path, group):
            nonlocal xml_total, xml_passed, xml_skipped, xml_failed
            suite = ET.Element("testsuite", {
                "name": "pytest", "tests": "0", "skipped": "0", "failures": "0", "errors": "0",
                "hostname": "private-hostname",
            })
            passed = skipped = failed = 0
            for idx, nodeid, cls, name in group:
                case = ET.SubElement(suite, "testcase", {"classname": cls, "name": name})
                if idx in failures:
                    ET.SubElement(case, "failure", {"message": failures[idx]}).text = (
                        f"private traceback {PRIVATE_MARK}"
                    )
                    failed += 1
                else:
                    passed += 1
            total = passed + skipped + failed
            suite.set("tests", str(total))
            suite.set("failures", str(failed))
            suite.set("skipped", str(skipped))
            root = ET.Element("testsuites")
            root.append(suite)
            path.write_bytes(ET.tostring(root, encoding="utf-8", xml_declaration=True))
            xml_total += total
            xml_passed += passed
            xml_skipped += skipped
            xml_failed += failed

        shard_lines = []
        if mode == "sharded":
            for i in range(n):
                group = [(idx, *cases[idx]) for idx in range(i, len(cases), n)]
                write_suite(scratch / f"shard-{i + 1}.xml", group)
                code = 1 if (not test_ok and i == 0 and failures) else 0
                shard_lines.append(f"=== Shard {i + 1}/{n} (exit {code}) ===")
        else:
            group = [(idx, *cases[idx]) for idx in range(len(cases))]
            write_suite(scratch / "junit.xml", group)

        durations = {nodeid: 0.25 for nodeid, _, _ in BASE_CASES}
        # * worker_start_setup holds one first-item setup entry per worker (at most worker_count keys).
        starts = {nodeid: 0.01 for nodeid in list(durations)[:min(n, len(durations))]}
        if mode != "sharded":
            (scratch / "durations_report.json").write_text(
                json.dumps({"durations": durations, "worker_start_setup": starts}), encoding="utf-8"
            )
            before_list = [nodeid for nodeid, _, _ in BASE_CASES]
            after_list = list(reversed(before_list)) if mode == "xdist-ord1" else before_list
            before_sha = self._digest(before_list)
            after_sha = self._digest(after_list)
            workers_ev = []
            colls_ev = []
            for gw in range(n):
                wid = f"gw{gw}"
                colls_ev.append({"worker_id": wid, "count": len(after_list), "sha256": after_sha})
                workers_ev.append({
                    "worker_id": wid, "crashed": False, "exitstatus": 0,
                    "collection": {
                        "worker_id": wid, "worker_count": n, "dist": "worksteal", "mode": mode,
                        "count": len(after_list), "history_sha256": state["history_sha256"],
                        "before_sha256": before_sha, "after_sha256": after_sha,
                        "reordered": before_sha != after_sha,
                    },
                })
            evidence = {
                "schema_version": 1, "run_id": run_id, "mode": mode, "dist": "worksteal",
                "worker_count": n, "history_sha256": state["history_sha256"],
                "scheduler": "WorkStealingScheduling", "configured": [f"gw{i}" for i in range(n)],
                "collections": colls_ev, "workers": workers_ev,
            }
            (scratch / "evidence.json").write_text(json.dumps(evidence), encoding="utf-8")

        log_lines = list(shard_lines)
        log_lines.append(f"{xml_passed} passed in 1.00s")
        for idx in failures:
            nodeid, _, name = cases[idx]
            log_lines.append(f"FAILED {nodeid.split('::')[0]}::{name} - AssertionError: C:/Users/{PRIVATE_MARK}/a.py")
        if spec.get("log_timeout"):
            log_lines.append("timeout after 30s")
        log_lines.append(f"non-whitelisted noise at C:/Users/{PRIVATE_MARK}/with space/token.txt")
        (scratch / "test.log").write_text("\n".join(log_lines) + "\n", encoding="utf-8")
        (scratch / "inventory.log").write_text("inventory synchronized\n", encoding="utf-8")

        counts = {"total": xml_total, "passed": xml_passed, "skipped": xml_skipped, "failed": xml_failed}
        details = {
            "scope": "Windows full core", "suite": "core", "cache_scope": "full", "mode": mode,
            "workers": n, "shards": n, "pytest_exit_code": 0 if test_ok else 1,
            "runner": "ci.py parallel" if mode == "sharded" else "pytest-xdist", "counts": counts,
        }
        status = "ok" if test_ok else "fail"
        issues = [] if test_ok else [{
            "language": "ci", "tool": "test", "rule": "test_failed", "count": 1,
            "message": f"AssertionError at C:/Users/{PRIVATE_MARK}/secret.py",
        }]
        note = status if test_ok else f"failed with private path {PRIVATE_MARK}"
        report = {
            "schema_version": 1, "profile": "Calibration", "status": status,
            "duration_ms": max(duration_ms + 20, 100), "issues": issues,
            "metrics": {
                "queue_wait_ms": spec.get("queue_wait_ms", 11),
                "test_workers": {"requested": n, "selected": n, "source": "cli"},
                "test_counts": counts,
            },
            "ci": {
                "passed": False, "full_scope": False, "head": spec.get("head", self.source_head),
                "dirty": spec.get("dirty", False),
                "flags": {"Fast": True, "NoCache": True, "SkipLaunch": True, "TestWorkers": n, "SelectiveTests": False},
            },
            "calibration": {
                "schema_version": 1, "run_id": run_id, "mode": mode,
                "timeout_stage": spec.get("timeout_stage"),
                "failure_stage": None if test_ok else "test",
                "failure_code": None if test_ok else "stage_failed",
                "inventory_sha256": spec.get("inventory_sha256", INV_SHA),
                "history_sha256": spec.get("history_sha256", state["history_sha256"]),
            },
            "stages": [{
                "name": "test", "status": status, "duration_ms": duration_ms, "note": note, "details": details,
            }],
        }
        (scratch / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    @staticmethod
    def _digest(value) -> str:
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _git(cwd: Path, *args: str) -> None:
    proc = subprocess.run(
        ["git", "--no-optional-locks", *args], cwd=cwd,
        capture_output=True, text=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr


def _source_repo(path: Path) -> Path:
    """Create a clean disposable git checkout for real _source() hashing."""
    path.mkdir(parents=True)
    (path / "uv.lock").write_text("fixture lock\n", encoding="utf-8")
    (path / "tracked.py").write_text("VALUE = 1\n", encoding="utf-8")
    (path / ".gitignore").write_text(".ci_cache/\n", encoding="utf-8")
    _git(path, "init", "-q")
    _git(path, "config", "user.name", "Fixture")
    _git(path, "config", "user.email", "fixture@example.invalid")
    _git(path, "add", "uv.lock", "tracked.py", ".gitignore")
    _git(path, "commit", "-qm", "base")
    return path.resolve()


def _tool_boundaries(tmp_path: Path, monkeypatch) -> None:
    """Pin external tool version probes via PATH shims and fill missing distribution metadata."""
    bin_dir = tmp_path / "tool-bin"
    bin_dir.mkdir()
    version_shims = set()
    for name in ("pwsh", "uv", "node", "npm"):
        # * Keep _source() tool fingerprints real and deterministic without spawning heavy npm/pwsh CLIs.
        if os.name == "nt":
            shim = bin_dir / f"{name}.cmd"
            shim.write_text(f"@echo off\r\necho {name} 0.0-fixture\r\n", encoding="ascii")
        else:
            shim = bin_dir / name
            shim.write_text(f"#!/bin/sh\necho {name} 0.0-fixture\n", encoding="ascii")
            shim.chmod(0o755)
        if name in ("uv", "node", "npm"):
            version_shims.add(shim)
    ciq = bin_dir / "ciq.exe"
    ciq.write_text("#!/bin/sh\nexit 99\n", encoding="ascii")
    ciq.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))

    # * Only these immutable shims have stable output across attempts. Keep PATH discovery and Git live.
    check_output = subprocess.check_output
    versions = {}

    def probe_output(*args, **kwargs):
        if (
            len(args) == 1
            and isinstance(args[0], list)
            and args[0][1:] == ["--version"]
            and isinstance(tool := args[0][0], str)
            and Path(tool) in version_shims
            and kwargs == {"text": True, "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        ):
            if tool not in versions:
                versions[tool] = check_output(*args, **kwargs)
            return versions[tool]
        return check_output(*args, **kwargs)

    monkeypatch.setattr(subprocess, "check_output", probe_output)

    if os.name != "nt":
        real_bash = shutil.which("bash")
        assert real_bash is not None
        bash_exe = bin_dir / "bash.exe"
        try:
            bash_exe.symlink_to(real_bash)
        except OSError:
            shutil.copyfile(real_bash, bash_exe)
        monkeypatch.setenv("FREEHAND_BASH", str(bash_exe))

    dist_dir = tmp_path / "dist-meta"
    dist_dir.mkdir()
    for name in ("ruff", "coverage", "pip-audit", "pyflakes", "pytest", "pytest-xdist"):
        try:
            importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            info = dist_dir / f"{name.replace('-', '_')}-0.0.dist-info"
            info.mkdir()
            (info / "METADATA").write_text(
                f"Metadata-Version: 2.1\nName: {name}\nVersion: 0.0\n", encoding="utf-8"
            )
    monkeypatch.syspath_prepend(str(dist_dir))


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "tools/ci"))
    for name in ("inputs", "calibrate_evidence", "calibrate_host", "duration_plugin", "calibrate"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    cal = importlib.import_module("calibrate")
    inputs_mod = sys.modules["inputs"]
    monkeypatch.setitem(sys.modules, "calibrate", cal)

    repo_root = _source_repo(tmp_path / "checkout")
    _tool_boundaries(tmp_path, monkeypatch)
    monkeypatch.setattr(cal, "SERIES", repo_root / ".ci_cache/mc2b")
    monkeypatch.setattr(cal, "ATTEMPTS", repo_root / ".ci_cache/cal")
    monkeypatch.setattr(cal, "ROOT", repo_root)
    monkeypatch.setattr(inputs_mod, "ROOT", repo_root)
    monkeypatch.setattr(cal, "WINDOWS", True)
    boundary = _DriverBoundary(cal, repo_root, cal._source()["head"])

    venv = tmp_path / "venv"
    fake_python = venv / "Scripts" / "python.exe"
    fake_python.parent.mkdir(parents=True)
    monkeypatch.setattr(sys, "executable", str(fake_python))
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(venv))
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "fh-home"))
    monkeypatch.chdir(repo_root)

    def start_stdio(command, *, cwd, env, stdin, stdout, stderr):
        # * Replace only the CIQD process launch, leaving host.enqueue admission and env logic real.
        assert Path(command[0]).name.lower() == "ciq.exe" and command[-3] == "_admitted"
        assert "CI_QUEUE_WAIT_MS" not in env and "PYTHONPATH" not in env
        code = boundary.run_admitted(command[-2], command[-1])
        return _CiqProcess(code, stdout)

    fake_winprocess = SimpleNamespace(enable_cli_interrupt=lambda: None, start_stdio=start_stdio)
    import freehand.runtime

    monkeypatch.setitem(sys.modules, "freehand.runtime.winprocess", fake_winprocess)
    monkeypatch.setattr(freehand.runtime, "winprocess", fake_winprocess, raising=False)
    return cal, boundary


def _fresh_root(cal, boundary, name: str):
    cal.SERIES = cal.ROOT / ".ci_cache" / name / "mc2b"
    cal.ATTEMPTS = cal.ROOT / ".ci_cache" / name / "cal"


def _clean_warmups():
    # * Runner phase warms B then A.
    return [{"duration_ms": 9000}, {"duration_ms": 10000}]


def _rounds(pairs):
    """Emit explicit A,B adjacent interleaving for each (a_ms, b_ms) pair."""
    return [spec for a, b in pairs for spec in ({"duration_ms": a}, {"duration_ms": b})]


def _clean_pairs(count: int, a_ms=10000, b_ms=9000):
    return _rounds([(a_ms, b_ms)] * count)


def _read_summary(cal, series_id: str) -> dict:
    return json.loads((cal.SERIES / series_id / "summary.json").read_text(encoding="utf-8"))


def _series_ids(root: Path) -> list[str]:
    return sorted(p.name for p in root.iterdir() if p.is_dir())


def _assert_no_private_leak(series_dir: Path):
    for path in series_dir.rglob("*"):
        if path.is_file() and path.suffix in (".json", ".log", ".xml"):
            assert PRIVATE_MARK not in path.read_text(encoding="utf-8", errors="replace")


def test_public_driver_runner_warmups_interleave_median3_freeze_and_identity(rig):
    cal, boundary = rig
    boundary.plan(*_clean_warmups(), *_clean_pairs(3, a_ms=10000, b_ms=9000))
    assert cal.main(["start"]) == 0
    assert not boundary.queue

    series_id = _series_ids(cal.SERIES)[0]
    summary = _read_summary(cal, series_id)
    assert summary["status"] == "ready" and summary["phase"] == "workers"
    assert set(summary["warmups"]) == {"xdist-ord0-8", "sharded-8"}
    assert len(summary["comparisons"]) == 1
    point = summary["comparisons"][0]
    assert point["accepted"] is True and "extended" not in point
    assert point["A"]["times_ms"] == [10000] * 3 and point["B"]["times_ms"] == [9000] * 3
    assert point["A"]["median_ms"] == statistics.median(point["A"]["times_ms"])
    assert point["speedup"] == pytest.approx(10000 / 9000 - 1, rel=1e-12)

    assert boundary.calls[0][0] == "B" and boundary.calls[0][3] is True
    assert boundary.calls[1][0] == "A" and boundary.calls[1][3] is True
    measured = [(side, warmup) for side, _, _, warmup in boundary.calls[2:]]
    assert measured == [("A", False), ("B", False)] * 3

    frozen = cal.SERIES / series_id / "frozen/test_durations.json"
    assert frozen.is_file() and cal.sha256(frozen) == summary["history_sha256"]
    lines = [json.loads(line) for line in (cal.SERIES / series_id / "results.jsonl").read_text().splitlines()]
    assert len(lines) == 8 and all(row["outcome"] == "runs" for row in lines)
    for row in lines:
        target = cal.SERIES / series_id / row["evidence_dir"]
        assert target.is_dir() and re.fullmatch(r"[0-9a-f]{64}", row["artifacts_sha256"])
        assert all(path.is_file() for path in target.iterdir())
        assert row["corpus"]["exec_count"] == row["corpus"]["exec_unique"] == row["counts"]["passed"] == 16
        if not row["warmup"]:
            assert cal.sha256(target / "test_durations.json") == summary["history_sha256"]


def test_public_driver_exact_five_percent_ratio_accepted_after_median5(rig):
    cal, boundary = rig
    boundary.plan(*_clean_warmups(), *_clean_pairs(5, a_ms=21000, b_ms=20000))
    assert cal.main(["start"]) == 0
    point = _read_summary(cal, _series_ids(cal.SERIES)[0])["comparisons"][0]
    assert point["extended"] is True and point["accepted"] is True
    assert point["A"]["median_ms"] / point["B"]["median_ms"] == pytest.approx(1.05, abs=1e-12)


def test_public_driver_below_threshold_runner_review_gate_and_override(rig):
    cal, boundary = rig
    boundary.plan(*_clean_warmups(), *_clean_pairs(5, a_ms=20900, b_ms=20000))
    assert cal.main(["start"]) == 0
    series_id = _series_ids(cal.SERIES)[0]
    summary = _read_summary(cal, series_id)
    point = summary["comparisons"][0]
    assert point["extended"] is True and point["accepted"] is False and summary["status"] == "review"

    before_calls = len(boundary.calls)
    assert cal.main(["next", series_id]) == 1
    assert len(boundary.calls) == before_calls and summary["status"] == "review"

    boundary.plan({"duration_ms": 10000}, {"duration_ms": 9000}, *_clean_pairs(3, a_ms=10000, b_ms=9000))
    assert cal.main(["next", series_id, "--allow-slower-xdist"]) == 0
    summary = _read_summary(cal, series_id)
    assert summary.get("runner_override") is True and summary["status"] == "ready"


def test_public_driver_spread_above_ten_percent_extends_and_slow_valid_kept(rig):
    cal, boundary = rig
    plan = _clean_warmups() + _rounds([(10000, 9000), (10000, 11000), (10000, 9000),
                                      (10000, 9000), (10000, 9000)])
    boundary.plan(*plan)
    assert cal.main(["start"]) == 0
    point = _read_summary(cal, _series_ids(cal.SERIES)[0])["comparisons"][0]
    assert point["extended"] is True and point["accepted"] is True
    assert point["B"]["times_ms"] == [9000, 11000, 9000, 9000, 9000] and point["B"]["median_ms"] == 9000

    # Exactly 10% spread (10*span == center) with speedup outside [3,7]% does NOT extend; slow valid kept.
    _fresh_root(cal, boundary, "spread-eq")
    boundary.plan(*_clean_warmups(), *_rounds([(10000, 9000), (10000, 9900), (10000, 9000)]))
    assert cal.main(["start"]) == 0
    summary2 = _read_summary(cal, _series_ids(cal.SERIES)[0])
    point2 = summary2["comparisons"][0]
    assert "extended" not in point2 and point2["accepted"] is True
    assert point2["B"]["times_ms"] == [9000, 9900, 9000] and point2["B"]["median_ms"] == 9000


def test_public_driver_workers_first_step_below_threshold_keeps_last_then_ordering(rig):
    cal, boundary = rig
    boundary.plan(*_clean_warmups(), *_clean_pairs(3, a_ms=10000, b_ms=9000))
    assert cal.main(["start"]) == 0
    series_id = _series_ids(cal.SERIES)[0]

    # Workers step 3 -> 6 warms A then B (new configs), then speedup 2.04% is outside borderline and below 5%.
    boundary.plan({"duration_ms": 10000}, {"duration_ms": 9800}, *_clean_pairs(3, a_ms=10000, b_ms=9800))
    assert cal.main(["next", series_id]) == 0
    summary = _read_summary(cal, series_id)
    point = summary["comparisons"][-1]
    assert point["phase"] == "workers" and point["A"]["workers"] == 3 and point["B"]["workers"] == 6
    assert point["accepted"] is False and summary["workers"] == 3
    assert summary["phase"] == "ordering" and summary["status"] == "ready"

    # Ordering step at N=3: only xdist-ord1-3 warmup is new; ord0 measured then ord1 measured interleaved.
    boundary.plan({"duration_ms": 9000}, *_clean_pairs(3, a_ms=10000, b_ms=9000))
    assert cal.main(["next", series_id]) == 0
    summary = _read_summary(cal, series_id)
    assert summary["status"] == "complete" and summary["ordering"] is True
    last = summary["comparisons"][-1]
    assert last["A"]["mode"] == "xdist-ord0" and last["B"]["mode"] == "xdist-ord1" and last["accepted"] is True
    assert "ordered_sha256" in summary
    last_sides = [(c[0], c[1], c[3]) for c in boundary.calls[-7:]]
    assert last_sides[0] == ("B", "xdist-ord1", True)
    assert last_sides[1:] == [("A", "xdist-ord0", False), ("B", "xdist-ord1", False)] * 3


def test_public_driver_rejected_limit_three_tolerated_fourth_aborts_and_evidence_kept(rig):
    cal, boundary = rig
    boundary.plan(*_clean_warmups(), *[{"duration_ms": 10000, "fail_test": True} for _ in range(3)])
    boundary.plan(*_clean_pairs(3, a_ms=10000, b_ms=9000))
    assert cal.main(["start"]) == 0
    series_id = _series_ids(cal.SERIES)[0]
    summary = _read_summary(cal, series_id)
    assert summary["status"] == "ready" and len(summary["rejected_runs"]) == 3
    assert [r["rejection_number"] for r in summary["rejected_runs"]] == [1, 2, 3]
    assert summary["comparisons"][0]["A"]["rejected"] == 3
    for rejected in summary["rejected_runs"]:
        assert rejected["evidence_dir"].startswith("failures/")
        assert list((cal.SERIES / series_id / rejected["evidence_dir"]).glob("*.xml"))
        assert rejected["failed_tests"][0]["message"] == "AssertionError"

    _fresh_root(cal, boundary, "budget-fourth")
    before_calls = len(boundary.calls)
    boundary.plan(*_clean_warmups(), *[{"duration_ms": 10000, "fail_test": True} for _ in range(4)])
    assert cal.main(["start"]) == 3
    folder = cal.SERIES / _series_ids(cal.SERIES)[0]
    aborted = _read_summary(cal, folder.name)
    assert aborted["status"] == "aborted"
    assert len(aborted["rejected_runs"]) == 4 and aborted["rejected_runs"][-1]["rejection_number"] == 4
    last = json.loads((folder / "results.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert last["outcome"] == "failures" and "stop" in last
    assert aborted["comparisons"] == [] and len(boundary.calls) - before_calls == 6
    _assert_no_private_leak(folder)


def test_public_driver_warmup_budget_separate_from_measured_budget(rig):
    cal, boundary = rig
    boundary.plan(*[{"duration_ms": 9000, "fail_test": True} for _ in range(3)], *_clean_warmups())
    boundary.plan(*_clean_pairs(3, a_ms=10000, b_ms=9000))
    assert cal.main(["start"]) == 0
    point = _read_summary(cal, _series_ids(cal.SERIES)[0])["comparisons"][0]
    assert point["A"]["rejected"] == 0 and point["B"]["rejected"] == 0
    assert point["B"]["warmup_rejected"] == 3 and "warmup_rejected" not in point["A"]

    _fresh_root(cal, boundary, "warm-fourth")
    boundary.plan(*[{"duration_ms": 9000, "fail_test": True} for _ in range(4)])
    assert cal.main(["start"]) == 3
    folder = cal.SERIES / _series_ids(cal.SERIES)[0]
    aborted = _read_summary(cal, folder.name)
    assert aborted["status"] == "aborted" and aborted["history_sha256"] is None
    assert not (folder / "frozen/test_durations.json").exists()
    assert all(c[3] and c[0] == "B" for c in boundary.calls[-4:])
    _assert_no_private_leak(folder)


@pytest.mark.parametrize("kind", ["warmup", "measured"])
def test_public_driver_contamination_streak_reset_and_three_consecutive_stop(rig, kind):
    cal, boundary = rig
    if kind == "warmup":
        # All within B warmup: 1 contaminated -> clean failure (breaks streak) -> 3 consecutive contaminated.
        boundary.plan(
            {"duration_ms": 9000, "external": 2},
            {"duration_ms": 9000, "fail_test": True},
            {"duration_ms": 9000, "external": 1},
            {"duration_ms": 9000, "fail_test": True, "external": 1},
            {"duration_ms": 9000, "external": 1},
        )
        expected_rejected = 1
    else:
        boundary.plan(*_clean_warmups())
        boundary.plan(
            {"duration_ms": 10000, "external": 1},                  # round 1 A: streak 1
            {"duration_ms": 10000, "fail_test": True},              # clean failure: breaks streak, rejected=1
            {"duration_ms": 10000},                                # clean valid A finishes round 1 A sample
            {"duration_ms": 9000},                                 # round 1 B valid
            {"duration_ms": 10000, "fail_test": True, "external": 3},  # round 2 A: streak 1 (contaminated fail)
            {"duration_ms": 10000, "external": 1},                  # round 2 A: streak 2
            {"duration_ms": 10000, "external": 1},                  # round 2 A: streak 3 -> stop
        )
        expected_rejected = 1
    assert cal.main(["start"]) == 3
    folder = cal.SERIES / _series_ids(cal.SERIES)[0]
    summary = _read_summary(cal, folder.name)
    last = json.loads((folder / "results.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert summary["status"] == "aborted"
    assert last["outcome"] == "contaminated" and "stop" in last and "rejection_number" not in last
    assert [r["contamination_streak"] for r in summary["contaminated_runs"]] == [1, 1, 2, 3]
    assert len(summary["rejected_runs"]) == expected_rejected
    for row in summary["contaminated_runs"]:
        assert "rejection_number" not in row
        archived = folder / row["evidence_dir"]
        assert row["evidence_dir"].startswith("contaminated/") and list(archived.glob("*.xml"))
        assert (archived / "host.json").is_file()
    if kind == "measured":
        tail_sides = [c[0] for c in boundary.calls[2:]]
        assert tail_sides == ["A", "A", "A", "B", "A", "A", "A"]
    _assert_no_private_leak(folder)


@pytest.mark.parametrize("contain_name", CONTAIN_NAMES)
def test_public_driver_contain_stop_immediate_under_external_load_and_timeout_noise(rig, contain_name):
    cal, boundary = rig
    boundary.plan(*_clean_warmups())
    boundary.plan({"duration_ms": 5000, "contain": contain_name, "external": 2, "log_timeout": True})
    assert cal.main(["start"]) == 3
    assert len(boundary.calls) == 3
    folder = cal.SERIES / _series_ids(cal.SERIES)[0]
    summary = _read_summary(cal, folder.name)
    assert summary["status"] == "aborted"
    rows = [json.loads(line) for line in (folder / "results.jsonl").read_text().splitlines()]
    assert rows[-1]["stop"] == contain_name and summary["comparisons"] == []
    assert list((folder / rows[-1]["evidence_dir"]).glob("*.xml"))
    _assert_no_private_leak(folder)


@pytest.mark.parametrize("kind", ["timeout_stage", "host_code_124", "ciq_code_124"])
def test_public_driver_machine_timeout_stops_immediately_even_with_load_and_test_timeout(rig, kind):
    cal, boundary = rig
    boundary.plan(*_clean_warmups())
    spec = {"duration_ms": 7777, "fail_test": True, "log_timeout": True, "external": 2}
    expected_rc = 3
    if kind == "timeout_stage":
        spec["timeout_stage"] = "test"
    elif kind == "host_code_124":
        spec["build_exit_code"] = 124
    else:
        spec["ciq_exit_code"] = 124
        expected_rc = 124
    boundary.plan(spec)
    assert cal.main(["start"]) == expected_rc
    assert len(boundary.calls) == 3
    folder = cal.SERIES / _series_ids(cal.SERIES)[0]
    summary = _read_summary(cal, folder.name)
    assert summary["status"] == "aborted" and summary["comparisons"] == []
    rows = [json.loads(line) for line in (folder / "results.jsonl").read_text().splitlines()]
    last = rows[-1]
    assert "stop" in last and last["outcome"] in ("contaminated", "failures")
    assert list((folder / last["evidence_dir"]).glob("*.xml"))
    if kind == "ciq_code_124":
        assert last["ciq_exit_code"] == 124 and "stop" in last
    else:
        assert last.get("stop") == "timeout"
    _assert_no_private_leak(folder)


def test_public_driver_log_timeout_rejected_not_median_and_under_load_contaminated(rig):
    cal, boundary = rig
    boundary.plan(*_clean_warmups())
    boundary.plan({"duration_ms": 999999, "fail_test": True, "log_timeout": True, "external": 0})
    boundary.plan(*_clean_pairs(3, a_ms=10000, b_ms=9000))
    assert cal.main(["start"]) == 0
    summary = _read_summary(cal, _series_ids(cal.SERIES)[0])
    point = summary["comparisons"][0]
    assert point["A"]["times_ms"] == [10000] * 3 and 999999 not in point["A"]["times_ms"]
    assert len(summary["rejected_runs"]) == 1
    rejected = summary["rejected_runs"][0]
    assert rejected["outcome"] == "failures" and rejected["errors"] and "stop" not in rejected
    assert all(PRIVATE_MARK not in e for e in rejected["errors"])
    sides = [c[0] for c in boundary.calls[2:]]
    assert sides[0] == "A" and sides[1] == "A"
    _assert_no_private_leak(cal.SERIES / _series_ids(cal.SERIES)[0])

    _fresh_root(cal, boundary, "load-timeout")
    boundary.calls.clear()
    boundary.plan(*_clean_warmups())
    boundary.plan({"duration_ms": 555555, "fail_test": True, "log_timeout": True, "external": 1})
    boundary.plan(*_clean_pairs(3, a_ms=10000, b_ms=9000))
    assert cal.main(["start"]) == 0
    summary = _read_summary(cal, _series_ids(cal.SERIES)[0])
    assert summary["rejected_runs"] == [] and len(summary["contaminated_runs"]) == 1
    assert summary["comparisons"][0]["A"]["times_ms"] == [10000] * 3
    sides = [c[0] for c in boundary.calls[2:]]
    assert sides[:2] == ["A", "A"]


@pytest.mark.parametrize("corruption", [
    "complete_false", "negative_wait", "low_quiet", "wrong_run_id", "missing_receipt", "bad_memory_samples",
])
def test_public_driver_corrupt_admission_receipt_stops_immediately(rig, corruption):
    cal, boundary = rig
    boundary.plan(*_clean_warmups())

    def mutate(info):
        if corruption == "complete_false":
            info["complete"] = False
        elif corruption == "negative_wait":
            info["queue_wait_ms"] = -5
        elif corruption == "low_quiet":
            info["quiet_s"] = 1
        elif corruption == "wrong_run_id":
            info["run_id"] = "0" * 16
        elif corruption == "bad_memory_samples":
            info["memory_samples"] = 1

    spec = {"fail_test": True, "log_timeout": True, "external": 1, "receipt_mutate": mutate}
    if corruption == "missing_receipt":
        spec["omit_receipt"] = True
    boundary.plan(spec)
    assert cal.main(["start"]) == 3
    assert len(boundary.calls) == 3
    folder = cal.SERIES / _series_ids(cal.SERIES)[0]
    summary = _read_summary(cal, folder.name)
    assert summary["status"] == "aborted" and summary["comparisons"] == []
    _assert_no_private_leak(folder)


def test_public_driver_source_and_frozen_history_drift_during_attempt_stop_even_with_contamination(rig):
    cal, boundary = rig
    boundary.plan(*_clean_warmups())
    boundary.plan({"duration_ms": 10000, "external": 1, "mutate_frozen_during_run": True})
    assert cal.main(["start"]) == 3
    folder = cal.SERIES / _series_ids(cal.SERIES)[0]
    summary = _read_summary(cal, folder.name)
    assert summary["status"] == "aborted" and len(boundary.calls) == 3
    rows = [json.loads(line) for line in (folder / "results.jsonl").read_text().splitlines()]
    assert "stop" in rows[-1] and rows[-1]["outcome"] == "contaminated"
    _assert_no_private_leak(folder)

    _fresh_root(cal, boundary, "src-drift")
    boundary.calls.clear()
    # * A real tracked-file edit during the attempt is caught by the unmocked _source() recheck.
    boundary.plan(*_clean_warmups(), {"duration_ms": 10000, "mutate_source": True, "external": 1})
    assert cal.main(["start"]) == 3
    folder2 = cal.SERIES / _series_ids(cal.SERIES)[0]
    summary2 = _read_summary(cal, folder2.name)
    rows2 = [json.loads(line) for line in (folder2 / "results.jsonl").read_text().splitlines()]
    assert summary2["status"] == "aborted" and len(boundary.calls) == 3 and summary2["comparisons"] == []
    assert "stop" in rows2[-1] and rows2[-1]["contaminated"] is True


@pytest.mark.parametrize("tamper", ["results", "evidence", "frozen_history", "summary_seal"])
def test_public_driver_resume_refuses_tampered_checkpoint_or_evidence(rig, tamper):
    cal, boundary = rig
    boundary.plan(*_clean_warmups(), *_clean_pairs(3, a_ms=10000, b_ms=9000))
    assert cal.main(["start"]) == 0
    series_id = _series_ids(cal.SERIES)[0]
    folder = cal.SERIES / series_id
    summary = _read_summary(cal, series_id)

    if tamper == "results":
        with (folder / "results.jsonl").open("a", encoding="utf-8") as stream:
            stream.write("{}\n")
    elif tamper == "evidence":
        evidence_file = folder / summary["warmups"]["xdist-ord0-8"]["evidence_dir"] / "report.json"
        evidence_file.write_bytes(evidence_file.read_bytes() + b"\n")
    elif tamper == "frozen_history":
        (folder / "frozen/test_durations.json").write_bytes(b'{"tampered": true}')
    else:
        summary["workers"] = 12
        (folder / "summary.json").write_text(json.dumps(summary), encoding="utf-8")

    before_calls = len(boundary.calls)
    before_lines = len((folder / "results.jsonl").read_text(encoding="utf-8").splitlines())
    assert cal.main(["next", series_id]) == 1
    assert len(boundary.calls) == before_calls
    assert len((folder / "results.jsonl").read_text(encoding="utf-8").splitlines()) == before_lines


def test_public_driver_series_lock_contention_returns_one_without_running(rig):
    cal, boundary = rig
    from freehand.runtime.filelock import hold

    folder = cal.SERIES / "0123456789abcdef"
    folder.mkdir(parents=True)
    with hold(folder / "series.lock"):
        assert cal.main(["next", "0123456789abcdef"]) == 1
    assert boundary.calls == []
