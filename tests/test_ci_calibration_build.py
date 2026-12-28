"""Real build.ps1 calibration-mode contracts in disposable repositories with boundary shims."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from test_local_ci import FAKE_PSD1, FAKE_PSM1, LAUNCHER_TEMPLATE, _csharp_compiler, requires_windows_ci


REPO = Path(__file__).resolve().parents[1]
PWSH = shutil.which("pwsh")
WINDOWS = os.name == "nt"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SERIES = "0123456789abcdef"
RUN_ID = "1111222233334444"
PRIVATE_SYNC = "private-sync-location-9f7c6d5e"

UV_SHIM = '''"""Boundary uv shim: forward python/pytest to real tools, simulate offline sync checks."""
import os
import subprocess
import sys

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def main():
    args = sys.argv[1:]
    if args == ["--version"]:
        print("uv 0.13.5-calibration-fixture")
        return 0
    if args[:2] == ["sync", "--check"]:
        if os.environ.get("CAL_FAKE_SYNC_STALE") == "1":
            print(os.environ.get("CAL_FAKE_SYNC_PRIVATE", "out of sync"), file=sys.stderr)
            return 1
        return 0
    if args[:2] == ["lock", "--check"]:
        return 0
    if len(args) >= 3 and args[:2] == ["run", "--no-sync"]:
        rest = args[2:]
        if rest[0] == "python":
            if os.environ.get("CAL_FAKE_INVENTORY_FAIL") == "1" and "--inventory" in rest:
                print("simulated inventory runner crash", file=sys.stderr)
                return 3
            cmd = [sys.executable, *rest[1:]]
        elif rest[0] == "pytest":
            cmd = [sys.executable, "-m", "pytest", *rest[1:]]
        elif rest[0] in ("pyflakes", "ruff"):
            return 0
        else:
            print("unsupported uv shim command: " + repr(rest[:2]), file=sys.stderr)
            return 97
        return subprocess.run(
            cmd, env=os.environ.copy(), stdout=sys.stdout, stderr=sys.stderr, creationflags=NO_WINDOW
        ).returncode
    print("unsupported uv args: " + repr(args), file=sys.stderr)
    return 97


if __name__ == "__main__":
    raise SystemExit(main())
'''

FIXTURE_CONFTEST = '''"""Minimal --suite/--shard selection matching the project's JUnit sharding semantics."""
import hashlib
import pytest


def pytest_addoption(parser):
    parser.addoption("--suite", choices=("all", "core"), default="all")
    parser.addoption("--shard", action="store")


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items):
    shard = config.getoption("--shard")
    selected, deselected = [], []
    for item in items:
        keep = True
        if shard:
            index, count = (int(part) for part in shard.split("/"))
            bucket = int.from_bytes(hashlib.sha256(item.nodeid.encode()).digest()[:8], "big") % count
            keep = bucket == index - 1
        (selected if keep else deselected).append(item)
    if deselected:
        config.hook.pytest_deselected(items=deselected)
        items[:] = selected
'''


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def build_shims(tmp_path_factory):
    directory = tmp_path_factory.mktemp("cal-build-shims")
    uv_shim = directory / "uv_shim.py"
    uv_shim.write_text(UV_SHIM, encoding="utf-8")
    csc = _csharp_compiler()
    assert csc is not None
    source = directory / "uv.cs"
    source.write_text(
        LAUNCHER_TEMPLATE.replace("__PYTHON__", json.dumps(sys.executable)).replace(
            "__SHIM__", json.dumps(str(uv_shim))
        ),
        encoding="utf-8",
    )
    result = subprocess.run(
        [str(csc), "/nologo", "/target:exe", f"/out:{directory / 'uv.exe'}", source.name],
        cwd=directory, env=_base_process_env(), capture_output=True, text=True, timeout=120,
        creationflags=NO_WINDOW,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    (directory / "npm.cmd").write_text("@echo off\r\necho 10.9.0\r\n", encoding="ascii")
    psa = directory / "psmodules/PSScriptAnalyzer/1.25.0"
    psa.mkdir(parents=True)
    (psa / "PSScriptAnalyzer.psd1").write_text(FAKE_PSD1, encoding="utf-8")
    (psa / "PSScriptAnalyzer.psm1").write_text(FAKE_PSM1, encoding="utf-8")
    return {
        "dir": directory,
        "psmodules": directory / "psmodules",
        "pwsh_modules": Path(PWSH).parent / "Modules",
    }


def _base_process_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in list(env):
        upper = key.upper()
        if (
            upper.startswith(("GIT_", "CI_QUEUE_", "PYTEST_", "COVERAGE_", "FREEHAND_CI_", "CAL_FAKE_"))
            or upper in {
                "PYTHONPATH", "PYTHONHOME", "PYTHONDONTWRITEBYTECODE", "PYTEST_ADDOPTS",
                "PYTEST_PLUGINS", "FREEHAND_HOME", "PSMODULEPATH", "UV_PROJECT_ENVIRONMENT",
            }
            or upper.endswith(("TOKEN", "SECRET", "PASSWORD", "API_KEY", "PRIVATE_KEY"))
        ):
            env.pop(key)
    return env


def _git(root: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "--no-optional-locks", *args], cwd=root, env=_base_process_env(),
        capture_output=True, text=True, timeout=30, creationflags=NO_WINDOW,
    )
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


@pytest.fixture
def cal_root(tmp_path):
    root = (tmp_path / "repo").resolve()
    for relative in (
        "ci.ps1",
        "PSScriptAnalyzerSettings.psd1",
        "tools/ci/build.ps1",
        "tools/ci/build.py",
        "tools/ci/inputs.py",
        "tools/ci/duration_plugin.py",
        "tools/ci/coverage_plugin.py",
        "tools/ci/windows_headless.py",
        "tools/ci/self_check.ps1",
        ".github/scripts/ci.py",
        ".github/scripts/check_runtime.py",
    ):
        dst = root / relative
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO / relative, dst)
    (root / ".ci").mkdir(exist_ok=True)
    (root / ".ci/config.json").write_text(json.dumps({
        "schema_version": 1, "line_limit": 120, "line_baseline_file": ".ci/line_limits_baseline.json",
        "coverage": {"source": "src/freehand", "warn_percent": 75.0, "fail_percent": None},
    }), encoding="utf-8")
    (root / ".ci/line_limits_baseline.json").write_text(
        '{"schema_version": 1, "limit": 120, "files": {}}', encoding="utf-8"
    )
    (root / ".vscode").mkdir(exist_ok=True)
    (root / ".vscode/settings.json").write_text(json.dumps({
        "powershell.scriptAnalysis.enable": True,
        "powershell.scriptAnalysis.settingsPath": "${workspaceFolder}/PSScriptAnalyzerSettings.psd1",
    }), encoding="utf-8")
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / ".gitignore").write_text(".ci_cache/\n.enforcer/\n", encoding="utf-8")
    tests = root / "tests"
    tests.mkdir()
    (tests / "conftest.py").write_text(FIXTURE_CONFTEST, encoding="utf-8")
    alpha_cases = [f"def test_a{i}():\n    assert sum(range({i + 2})) == {(i + 1) * (i + 2) // 2}" for i in range(8)]
    (tests / "test_alpha.py").write_text("\n\n".join(alpha_cases) + "\n", encoding="utf-8")
    (tests / "test_beta.py").write_text(
        "\n\n".join(f"def test_b{i}():\n    assert len('abcd') == 4" for i in range(8)) + "\n",
        encoding="utf-8",
    )
    (tests / "test_posix_only.py").write_text(
        'import pytest\npytest.skip("calibration collection fixture", allow_module_level=True)\n',
        encoding="utf-8",
    )
    (root / "src").mkdir(exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Fixture")
    _git(root, "config", "user.email", "fixture@example.invalid")
    _git(root, "config", "core.autocrlf", "false")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")
    sentinels = _seed_sentinels(root)
    return root, sentinels


def _seed_sentinels(root: Path) -> dict[Path, bytes]:
    files = {
        ".ci_cache/report.json": b'{"ordinary_report_sentinel": true}\n',
        ".ci_cache/logs/test_last.log": b"ordinary test log sentinel\n",
        ".ci_cache/test-fast.sha256": b"sentinel-key\n",
        ".ci_cache/test-fast.meta.json": b'{"sentinel": 1}\n',
        ".ci_cache/test-fast.trusted": b"sentinel-trust\n",
        ".ci_cache/test_durations.json": b'{"format":"freehand-test-durations","version":1,"durations":{}}\n',
        ".ci_cache/test_duration_samples.json": b'{"format":"freehand-test-duration-samples"}\n',
        ".enforcer/Enforcer_last_check.log": b"enforcer-last-sentinel\n",
        ".enforcer/Enforcer_stats.log": b"enforcer-stats-sentinel\n",
    }
    result = {}
    for rel, data in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        result[path] = data
    return result


def _assert_untouched(sentinels: dict[Path, bytes]) -> None:
    for path, data in sentinels.items():
        assert path.read_bytes() == data, f"ordinary artifact was modified: {path}"


def _build_env(shims: dict, root: Path, monkeypatch, run_id: str = RUN_ID, mode: str = "xdist-ord0") -> dict:
    env = _base_process_env()
    env["PATH"] = str(shims["dir"]) + os.pathsep + env.get("PATH", "")
    env["PSModulePath"] = str(shims["psmodules"]) + os.pathsep + str(shims["pwsh_modules"])
    env["UV_PROJECT_ENVIRONMENT"] = str(root / ".ci_cache/venv313")
    env["CI_QUEUE_WAIT_MS"] = "37"
    env["PYTHONUTF8"] = "1"
    env["UV_OFFLINE"] = "1"
    from freehand.runtime.shellenv import resolve_windows_bash

    env["FREEHAND_BASH"] = resolve_windows_bash(os.environ)
    env["FREEHAND_HOME"] = str(root / ".ci_cache/test-home")
    env["PYTHONPYCACHEPREFIX"] = str(root / ".ci_cache/mc2b" / SERIES / "pycache")
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", env["UV_PROJECT_ENVIRONMENT"])
    return env


def _run_ps(root: Path, env: dict, *args: str, timeout: int = 180):
    return subprocess.run(
        [PWSH, "-NoProfile", "-NonInteractive", "-File", str(root / "tools/ci/build.ps1"), *args],
        cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, creationflags=NO_WINDOW,
    )


def _cal_args(run_id: str = RUN_ID, mode: str = "xdist-ord0", workers: int = 2, token: str | None = None):
    return [
        "-Fast", "-SkipLaunch", "-NoCache", "-TestWorkers", str(workers),
        "-Calibration", token or f"v1-{SERIES}-{run_id}-{mode}",
    ]


@pytest.fixture
def evidence_module(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "tools/ci"))
    return _load_module("calibrate_evidence_under_build_test", REPO / "tools/ci/calibrate_evidence.py")


def _inspect_args(root: Path, run_id: str, mode: str, history_sha: str | None = None, queue_wait: int = 37):
    row = {
        "run_id": run_id, "mode": mode, "workers": 2, "queue_wait_ms": queue_wait,
        "errors": [], "failed_tests": [], "history_sha256": history_sha,
    }
    state = {
        "source": {"head": _git(root, "rev-parse", "HEAD")},
        "history_sha256": history_sha,
    }
    return row, state


@requires_windows_ci
@pytest.mark.parametrize("mode", ["sharded", "xdist-ord0"])
def test_real_calibration_build_produces_valid_evidence_without_touching_ordinary_ci(
    cal_root, build_shims, monkeypatch, evidence_module, mode
):
    root, sentinels = cal_root
    env = _build_env(shims=build_shims, root=root, monkeypatch=monkeypatch, mode=mode)
    proc = _run_ps(root, env, *_cal_args(mode=mode))
    assert proc.returncode == 0, (proc.stdout[-2000:], proc.stderr[-2000:])
    _assert_untouched(sentinels)

    cal_dir = root / ".ci_cache/cal" / RUN_ID
    report = json.loads((cal_dir / "report.json").read_text(encoding="utf-8"))
    assert report["profile"] == "Calibration" and report["status"] == "ok"
    assert report["ci"]["passed"] is False and report["ci"]["full_scope"] is False
    assert report["calibration"]["run_id"] == RUN_ID and report["calibration"]["mode"] == mode
    assert report["calibration"]["failure_stage"] is None and report["calibration"]["failure_code"] is None
    assert [stage["name"] for stage in report["stages"]] == ["test"]

    row, state = _inspect_args(root, RUN_ID, mode)
    evidence_module.inspect(cal_dir, row, state)
    assert row["errors"] == [] and "stop" not in row
    assert row["corpus"]["exec_count"] == 16 and row["corpus"]["exec_unique"] == 16
    assert row["corpus"]["skipped_unique"] == 1 and row["counts"]["failed"] == 0
    assert row["duration_ms"] == report["stages"][0]["duration_ms"] > 0
    if mode == "sharded":
        assert row["raw_skipped"] == 2 and row["counts"]["skipped"] == 2
        assert sorted(p.name for p in cal_dir.glob("*.xml")) == ["shard-1.xml", "shard-2.xml"]
    else:
        assert (cal_dir / "durations_report.json").is_file() and (cal_dir / "evidence.json").is_file()
        assert row["before_sha256"] == row["after_sha256"]


@requires_windows_ci
def test_real_calibration_ordered_build_uses_seeded_fresh_history_and_reorders(
    cal_root, build_shims, monkeypatch, evidence_module
):
    root, sentinels = cal_root
    monkeypatch.syspath_prepend(str(REPO / "tools/ci"))
    plugin = _load_module("duration_plugin_for_history_seed", REPO / "tools/ci/duration_plugin.py")
    nodeids = [f"tests/test_alpha.py::test_a{i}" for i in range(8)] + [
        f"tests/test_beta.py::test_b{i}" for i in range(8)
    ]
    # * Make module beta heavy so duration ordering visibly moves beta ahead of alpha.
    durations = {nodeid: (100.0 if nodeid.startswith("tests/test_beta.py") else 1.0) for nodeid in nodeids}
    seed_src = root / ".ci_cache/test-home/seed"
    seed_src.mkdir(parents=True, exist_ok=True)
    report_in = seed_src / "durations_report.json"
    report_in.write_text(json.dumps({"durations": durations, "worker_start_setup": {}}), encoding="utf-8")
    plugin.update_history(seed_src, report_in, full=True)
    history_bytes = (seed_src / "test_durations.json").read_bytes()
    history_sha = hashlib.sha256(history_bytes).hexdigest()

    cal_dir = root / ".ci_cache/cal" / RUN_ID
    cal_dir.mkdir(parents=True)
    (cal_dir / "test_durations.json").write_bytes(history_bytes)

    env = _build_env(build_shims, root, monkeypatch, mode="xdist-ord1")
    proc = _run_ps(root, env, *_cal_args(mode="xdist-ord1"))
    assert proc.returncode == 0, (proc.stdout[-2000:], proc.stderr[-2000:])
    _assert_untouched(sentinels)
    report = json.loads((cal_dir / "report.json").read_text(encoding="utf-8"))
    assert report["calibration"]["history_sha256"] == history_sha
    assert (cal_dir / "test_durations.json").read_bytes() == history_bytes

    row, state = _inspect_args(root, RUN_ID, "xdist-ord1", history_sha=history_sha)
    evidence_module.inspect(cal_dir, row, state)
    assert row["errors"] == [] and "stop" not in row
    assert row["before_sha256"] != row["after_sha256"]


@requires_windows_ci
def test_calibration_build_rejects_wrong_flags_tokens_and_dirty_environment(cal_root, build_shims, monkeypatch):
    root, sentinels = cal_root
    env = _build_env(build_shims, root, monkeypatch)
    cases = []
    # Extra parameter changes PSBoundParameters.Count beyond the fixed five.
    cases.append((*_cal_args(), "-Clean"))
    cases.append([
        "-Fast", "-SkipLaunch", "-NoCache", "-TestWorkers", "1", "-Calibration", f"v1-{SERIES}-{RUN_ID}-sharded",
    ])
    cases.append(["-SkipLaunch", "-NoCache", "-TestWorkers", "2", "-Calibration", f"v1-{SERIES}-{RUN_ID}-sharded"])
    cases.append(["-Fast", "-NoCache", "-TestWorkers", "2", "-Calibration", f"v1-{SERIES}-{RUN_ID}-sharded"])
    cases.append(["-Fast", "-SkipLaunch", "-TestWorkers", "2", "-Calibration", f"v1-{SERIES}-{RUN_ID}-sharded"])
    cases.append((*_cal_args(token=f"V1-{SERIES}-{RUN_ID}-sharded"),))
    cases.append((*_cal_args(token=f"v1-{SERIES.upper()}-{RUN_ID}-sharded"),))
    cases.append((*_cal_args(token=f"v1-{SERIES}-{RUN_ID}-xdist-ord2"),))
    cases.append((*_cal_args(token=f"v1-{SERIES}-{RUN_ID}-../bad"),))
    for args in cases:
        proc = _run_ps(root, env, *args)
        assert proc.returncode == 2, (args, proc.returncode, proc.stdout[-500:], proc.stderr[-500:])
        _assert_untouched(sentinels)

    for bad_wait in ("", "-1", "1.5", "abc"):
        bad_env = {**env, "CI_QUEUE_WAIT_MS": bad_wait}
        proc = _run_ps(root, bad_env, *_cal_args())
        assert proc.returncode == 2, (bad_wait, proc.returncode)
    no_venv_env = dict(env)
    no_venv_env.pop("UV_PROJECT_ENVIRONMENT", None)
    proc = _run_ps(root, no_venv_env, *_cal_args())
    assert proc.returncode == 2
    assert not (root / ".ci_cache/cal" / RUN_ID / "report.json").exists()
    _assert_untouched(sentinels)


@requires_windows_ci
def test_calibration_build_rejects_nonfresh_artifact_directory(cal_root, build_shims, monkeypatch):
    root, sentinels = cal_root
    cal_dir = root / ".ci_cache/cal" / RUN_ID
    cal_dir.mkdir(parents=True)
    (cal_dir / "leftover.log").write_text("stale content", encoding="utf-8")
    env = _build_env(build_shims, root, monkeypatch)
    proc = _run_ps(root, env, *_cal_args())
    assert proc.returncode == 1
    assert (cal_dir / "leftover.log").read_text(encoding="utf-8") == "stale content"
    assert not (cal_dir / "report.json").exists()
    _assert_untouched(sentinels)


@requires_windows_ci
def test_calibration_build_out_of_sync_inventory_reports_machine_code_and_sanitizes_evidence(
    cal_root, build_shims, monkeypatch, evidence_module
):
    root, sentinels = cal_root
    env = _build_env(build_shims, root, monkeypatch)
    env["CAL_FAKE_SYNC_STALE"] = "1"
    env["CAL_FAKE_SYNC_PRIVATE"] = f"uv failed at C:/Users/PrivateUser/{PRIVATE_SYNC} token=SuperSecretValue123"
    env["CAL_TEST_SECRET"] = "SuperSecretValue123"
    proc = _run_ps(root, env, *_cal_args(mode="sharded"))
    assert proc.returncode == 1, (proc.stdout[-1000:], proc.stderr[-1000:])
    _assert_untouched(sentinels)
    assert (root / ".ci_cache/report.json").read_bytes() == sentinels[root / ".ci_cache/report.json"]

    cal_dir = root / ".ci_cache/cal" / RUN_ID
    report = json.loads((cal_dir / "report.json").read_text(encoding="utf-8"))
    assert report["status"] == "fail" and report["profile"] == "Calibration"
    assert report["ci"]["passed"] is False and report["ci"]["full_scope"] is False
    cal = report["calibration"]
    assert cal["failure_stage"] == "inventory" and cal["failure_code"] == "environment_out_of_sync"

    row, state = _inspect_args(root, RUN_ID, "sharded")
    evidence_module.inspect(cal_dir, row, state)
    assert row["errors"], "out-of-sync calibration must never be accepted as valid evidence"
    assert row["failure_stage"] == "inventory" and row["failure_code"] == "environment_out_of_sync"
    for artifact in cal_dir.rglob("*"):
        if artifact.is_file():
            text = artifact.read_text(encoding="utf-8", errors="replace")
            assert PRIVATE_SYNC not in text and "SuperSecretValue123" not in text


@requires_windows_ci
def test_calibration_build_inventory_runner_failure_reports_machine_code_and_sanitizes(
    cal_root, build_shims, monkeypatch, evidence_module
):
    root, sentinels = cal_root
    env = _build_env(build_shims, root, monkeypatch)
    env["CAL_FAKE_INVENTORY_FAIL"] = "1"
    proc = _run_ps(root, env, *_cal_args())
    assert proc.returncode == 1
    cal_dir = root / ".ci_cache/cal" / RUN_ID
    report = json.loads((cal_dir / "report.json").read_text(encoding="utf-8"))
    assert report["status"] == "fail" and report["ci"]["passed"] is False
    assert report["calibration"]["failure_stage"] == "inventory"
    assert report["calibration"]["failure_code"] == "inventory_failed"
    _assert_untouched(sentinels)

    row, state = _inspect_args(root, RUN_ID, "xdist-ord0")
    evidence_module.inspect(cal_dir, row, state)
    assert row["errors"]
    assert row["failure_stage"] == "inventory" and row["failure_code"] == "inventory_failed"


@requires_windows_ci
def test_ordinary_clean_preserves_series_bytecode_and_calibration_dirs(cal_root, build_shims, monkeypatch):
    root, sentinels = cal_root
    # Ordinary -Clean removes ordinary cache dirs and stamps, never mc2b or cal.
    ordinary_pycache = root / ".ci_cache/pycache"
    ordinary_temp = root / ".ci_cache/temp/old-temp"
    series_cache = root / ".ci_cache/mc2b" / SERIES / "pycache"
    cal_cache = root / ".ci_cache/cal/previous-run"
    for path in (ordinary_pycache, ordinary_temp, series_cache, cal_cache):
        path.mkdir(parents=True, exist_ok=True)
        (path / "marker.bin").write_bytes(b"marker")
    (root / ".ci_cache/psa_cache.json").write_text('"stale-psa-cache-marker"', encoding="utf-8")
    (root / ".ci_cache/test-fast.trusted").write_bytes(b"stale trust")

    env = _build_env(build_shims, root, monkeypatch)
    proc = _run_ps(root, env, "-Fast", "-SkipLaunch", "-Clean", "-TestWorkers", "2", timeout=180)
    assert proc.returncode in (0, 1), proc.stderr[-1000:]
    assert (root / ".ci_cache/report.json").exists()
    report = json.loads((root / ".ci_cache/report.json").read_text(encoding="utf-8"))
    assert report["profile"] == "Fast" and report["ci"]["full_scope"] is False
    assert (series_cache / "marker.bin").read_bytes() == b"marker"
    assert (cal_cache / "marker.bin").read_bytes() == b"marker"
    assert not (ordinary_pycache / "marker.bin").exists()
    assert not (ordinary_temp / "marker.bin").exists()
    psa_path = root / ".ci_cache/psa_cache.json"
    assert not psa_path.exists() or psa_path.read_text(encoding="utf-8") != '"stale-psa-cache-marker"'
    assert not (root / ".ci_cache/test-fast.trusted").exists()
    assert not (root / ".ci_cache/cal" / RUN_ID).exists()


@pytest.mark.skipif(not WINDOWS, reason="build.py calibration gate requires Windows")
def test_build_py_calibration_rejects_wrong_bytecode_cache_and_result_path(cal_root):
    """build.py --calibration must fail closed before pytest when bytecode cache or result path is wrong."""
    root, sentinels = cal_root
    env = _base_process_env()
    env["PYTHONPYCACHEPREFIX"] = str(root / ".ci_cache/mc2b/other-series/pycache")
    result_rel = ".ci_cache/temp/" + "a" * 32 + "/test.json"
    token = f"v1-{SERIES}-{RUN_ID}-xdist-ord0"
    proc = subprocess.run(
        [
            sys.executable, str(root / "tools/ci/build.py"), "--stage", "test",
            "--test-workers", "2", "--result", result_rel, "--calibration", token,
        ],
        cwd=root, env=env, capture_output=True, text=True, timeout=60, creationflags=NO_WINDOW,
    )
    assert proc.returncode == 2, (proc.returncode, proc.stderr)
    assert not (root / result_rel).exists()
    assert not (root / ".ci_cache/cal" / RUN_ID).exists()

    # * A non-temp result path is also refused even when the bytecode cache matches.
    env["PYTHONPYCACHEPREFIX"] = str(root / ".ci_cache/mc2b" / SERIES / "pycache")
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    proc = subprocess.run(
        [
            sys.executable, str(root / "tools/ci/build.py"), "--stage", "test",
            "--test-workers", "2", "--result", ".ci_cache/report.json", "--calibration", token,
        ],
        cwd=root, env=env, capture_output=True, text=True, timeout=60, creationflags=NO_WINDOW,
    )
    assert proc.returncode == 2
    _assert_untouched(sentinels)
