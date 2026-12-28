"""Evidence verification contracts over real pytest JUnit and duration plugin artifacts."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid
import xml.etree.ElementTree as ET

import pytest


REPO = Path(__file__).resolve().parents[1]
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
HEAD_SHA = "a" * 40
INV_SHA = "b" * 64
PRIVATE_MARK = "priv-user-dir-7d3b9c1e"
HAS_XDIST = importlib.util.find_spec("xdist") is not None
requires_xdist = pytest.mark.skipif(not HAS_XDIST, reason="pytest-xdist is not installed")

CONFTEST = '''"""Real shard partition option matching tests/conftest.py bucket semantics."""
import hashlib
import pytest


def pytest_addoption(parser):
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


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def evidence():
    mp = pytest.MonkeyPatch()
    mp.syspath_prepend(str(REPO / "tools/ci"))
    try:
        yield _load("calibrate_evidence_under_test", REPO / "tools/ci/calibrate_evidence.py")
    finally:
        mp.undo()


def _env():
    env = os.environ.copy()
    for key in list(env):
        if key.upper() in ("PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "PYTEST_ADDOPTS", "PYTEST_PLUGINS"):
            env.pop(key)
        elif key.startswith(("FREEHAND_CI_DURATION_", "COVERAGE_")):
            env.pop(key)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(REPO / "tools/ci")
    return env


def _parse_counts(paths: list[Path]) -> dict:
    total = passed = skipped = failed = 0
    for path in paths:
        root = ET.parse(path).getroot()
        for suite in root.iter("testsuite"):
            total += int(suite.get("tests"))
            skipped += int(suite.get("skipped"))
            failed += int(suite.get("failures")) + int(suite.get("errors"))
            for case in suite.findall("testcase"):
                if not any(child.tag in {"skipped", "failure", "error"} for child in case):
                    passed += 1
    return {"total": total, "passed": passed, "skipped": skipped, "failed": failed}


def _write_report(art: Path, run_id: str, mode: str, n: int, hist_sha: str | None, ok: bool = True) -> None:
    xmls = [art / "junit.xml"] if mode != "sharded" else sorted(art.glob("shard-*.xml"))
    counts = _parse_counts(xmls)
    status = "ok" if ok else "fail"
    issues = [] if ok else [
        {"language": "ci", "tool": "test", "rule": "test_failed", "count": 1,
         "message": f"AssertionError at C:/Users/{PRIVATE_MARK}/secret.py"}
    ]
    details = {
        "scope": "Windows full core", "suite": "core", "cache_scope": "full", "mode": mode,
        "workers": n, "shards": n, "pytest_exit_code": 0 if ok else 1,
        "runner": "ci.py parallel" if mode == "sharded" else "pytest-xdist", "counts": counts,
    }
    report = {
        "schema_version": 1, "profile": "Calibration", "status": status,
        "duration_ms": 5100, "issues": issues,
        "metrics": {
            "queue_wait_ms": 7, "test_workers": {"requested": n, "selected": n, "source": "cli"},
            "test_counts": counts,
        },
        "ci": {
            "passed": False, "full_scope": False, "head": HEAD_SHA, "dirty": False,
            "flags": {"Fast": True, "NoCache": True, "SkipLaunch": True, "TestWorkers": n, "SelectiveTests": False},
        },
        "calibration": {
            "schema_version": 1, "run_id": run_id, "mode": mode, "timeout_stage": None,
            "failure_stage": None if ok else "test", "failure_code": None if ok else "stage_failed",
            "inventory_sha256": INV_SHA, "history_sha256": hist_sha,
        },
        "stages": [{"name": "test", "status": status, "duration_ms": 4800, "note": status, "details": details}],
    }
    (art / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    (art / "inventory.log").write_text("inventory ok\n", encoding="utf-8")


@pytest.fixture(scope="module")
def baselines(tmp_path_factory):
    """Generate authentic pytest/xdist/sharded/duration-plugin evidence directories once per module."""
    base = tmp_path_factory.mktemp("cal-evidence-baselines")
    repo = base / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (repo / "conftest.py").write_text(CONFTEST, encoding="utf-8")
    (repo / "tests/test_mod_a.py").write_text(
        "\n\n".join(f"def test_a{i}():\n    assert {i} * 2 == {2 * i}" for i in range(8)) + "\n", encoding="utf-8"
    )
    (repo / "tests/test_mod_b.py").write_text(
        "\n\n".join(f"def test_b{i}():\n    assert {i} + 1 == {i + 1}" for i in range(8)) + "\n", encoding="utf-8"
    )
    (repo / "tests/test_posix_only.py").write_text(
        'import pytest\npytest.skip("collection skip fixture", allow_module_level=True)\n',
        encoding="utf-8",
    )
    durations = {f"tests/test_mod_a.py::test_a{i}": 1.0 for i in range(8)} | {
        f"tests/test_mod_b.py::test_b{i}": 80.0 for i in range(8)
    }
    hist_bytes = json.dumps(
        {"format": "freehand-test-durations", "version": 1, "durations": durations},
        allow_nan=False, sort_keys=True,
    ).encode()
    hist_sha = hashlib.sha256(hist_bytes).hexdigest()

    specs = [("sharded", 2, "sharded")]
    if HAS_XDIST:
        specs += [("xdist-ord0", 2, "xdist-ord0"), ("xdist-ord1", 2, "xdist-ord1")]
    templates = {}
    for key, n, mode in specs:
        run_id = f"aa{len(templates):02d}" + "0" * 12
        run_id = run_id[:16]
        art = base / run_id
        art.mkdir()
        (art / "test_durations.json").write_bytes(hist_bytes)
        env = _env()
        if mode == "sharded":
            cmd = [
                sys.executable, str(REPO / ".github/scripts/ci.py"), "parallel", "--shards", str(n), "--",
                sys.executable, "-m", "pytest", "-q", f"--junitxml={art}/shard-{{shard}}.xml",
            ]
        else:
            cmd = [
                sys.executable, "-m", "pytest", "-q", "-p", "duration_plugin", f"--ci-calibration={mode}",
                "-n", str(n), "--dist", "worksteal", f"--junitxml={art}/junit.xml",
            ]
        proc = subprocess.run(
            cmd, cwd=repo, env=env, capture_output=True, text=True, timeout=120, creationflags=NO_WINDOW
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        (art / "test.log").write_text(proc.stdout + proc.stderr, encoding="utf-8")
        _write_report(art, run_id, mode, n, hist_sha, ok=True)
        templates[key] = (art, {
            "run_id": run_id, "mode": mode, "workers": n, "queue_wait_ms": 7,
            "history_sha256": hist_sha,
        }, hist_sha)

    if HAS_XDIST:
        fail_run_id = "ff000000000000ff"
        fail_art = base / fail_run_id
        fail_art.mkdir()
        fail_repo = base / "fail_repo"
        (fail_repo / "tests").mkdir(parents=True)
        (fail_repo / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
        (fail_repo / "conftest.py").write_text(CONFTEST, encoding="utf-8")
        (fail_repo / "tests/test_contain.py").write_text(
            "def test_plain_failure():\n"
            f"    raise AssertionError('boom at C:/Users/secretuser/{PRIVATE_MARK}/f.txt [WinError 32]')\n",
            encoding="utf-8",
        )
        fail_cmd = [
            sys.executable, "-m", "pytest", "-q", "-p", "duration_plugin", "--ci-calibration=xdist-ord0",
            "-n", "2", "--dist", "worksteal", f"--junitxml={fail_art}/junit.xml",
        ]
        fail_proc = subprocess.run(
            fail_cmd, cwd=fail_repo, env=_env(), capture_output=True, text=True, timeout=120, creationflags=NO_WINDOW
        )
        assert fail_proc.returncode != 0
        (fail_art / "test.log").write_text(fail_proc.stdout + fail_proc.stderr, encoding="utf-8")
        (fail_art / "test_durations.json").write_bytes(hist_bytes)
        _write_report(fail_art, fail_run_id, "xdist-ord0", 2, hist_sha, ok=False)
        templates["failed"] = (fail_art, {
            "run_id": fail_run_id, "mode": "xdist-ord0", "workers": 2, "queue_wait_ms": 7,
            "history_sha256": hist_sha,
        }, hist_sha)
    return templates


def _inspect_copy(evidence, baselines, tmp_path, key: str, mutate=None, state_extra=None):
    src, row_template, hist_sha = baselines[key]
    dst = tmp_path / f"copy-{uuid.uuid4().hex[:8]}" / src.name
    dst.parent.mkdir(parents=True)
    shutil.copytree(src, dst)
    row = {**row_template, "errors": [], "failed_tests": []}
    state = {"source": {"head": HEAD_SHA}, "history_sha256": hist_sha, **(state_extra or {})}
    if mutate is not None:
        mutate(dst, row, state)
    evidence.inspect(dst, row, state)
    return dst, row, state


def test_valid_real_sharded_evidence_passes_and_deduplicates_collection_skips(evidence, baselines, tmp_path):
    # * Real sharded runs carry one collection-skip record per shard while unique skips stay deduplicated.
    _, sh_row, _ = _inspect_copy(evidence, baselines, tmp_path, "sharded")
    assert sh_row["errors"] == [] and "stop" not in sh_row
    assert sh_row["raw_skipped"] == 2 and sh_row["counts"]["skipped"] == 2
    assert sh_row["counts"]["passed"] == 16 and sh_row["counts"]["failed"] == 0
    assert sh_row["corpus"]["exec_count"] == 16 and sh_row["corpus"]["exec_unique"] == 16
    assert sh_row["corpus"]["skipped_unique"] == 1


@requires_xdist
def test_valid_real_xdist_evidence_passes_and_orders(evidence, baselines, tmp_path):
    for key in ("xdist-ord0", "xdist-ord1"):
        _, row, _ = _inspect_copy(evidence, baselines, tmp_path, key)
        assert row["errors"] == [] and "stop" not in row
        assert row["counts"]["passed"] == 16 and row["counts"]["failed"] == 0
        assert row["corpus"]["exec_count"] == 16 and row["corpus"]["exec_unique"] == 16
        assert row["corpus"]["skipped_unique"] == 1
    _, ord0, _ = _inspect_copy(evidence, baselines, tmp_path, "xdist-ord0")
    _, ord1, _ = _inspect_copy(evidence, baselines, tmp_path, "xdist-ord1")
    assert ord0["before_sha256"] == ord0["after_sha256"]
    assert ord1["before_sha256"] != ord1["after_sha256"]


@requires_xdist
def test_evidence_mutations_in_corrupt_artifacts_reject_without_stopping(evidence, baselines, tmp_path):
    def bump_suite_tests(art, row, state):
        path = art / "junit.xml"
        tree = ET.parse(path)
        suite = tree.getroot().find("testsuite")
        suite.set("tests", str(int(suite.get("tests")) + 1))
        tree.write(path, encoding="utf-8", xml_declaration=True)

    def duplicate_case(art, row, state):
        path = art / "junit.xml"
        tree = ET.parse(path)
        suite = tree.getroot().find("testsuite")
        target = next(c for c in suite.findall("testcase") if c.find("skipped") is None)
        suite.append(ET.fromstring(ET.tostring(target)))
        suite.set("tests", str(int(suite.get("tests")) + 1))
        tree.write(path, encoding="utf-8", xml_declaration=True)

    def duplicate_noncollection_skip_in_shards(art, row, state):
        for filename in ("shard-1.xml", "shard-2.xml"):
            path = art / filename
            tree = ET.parse(path)
            suite = tree.getroot().find("testsuite")
            case = '<testcase classname="tests.fake" name="skipped_twice"><skipped /></testcase>'
            suite.append(ET.fromstring(case))
            suite.set("tests", str(int(suite.get("tests")) + 1))
            suite.set("skipped", str(int(suite.get("skipped")) + 1))
            tree.write(path, encoding="utf-8", xml_declaration=True)

    def edit_json(rel, fn):
        def apply(art, row, state):
            p = art / rel
            data = json.loads(p.read_text(encoding="utf-8"))
            fn(data)
            p.write_text(json.dumps(data), encoding="utf-8")
        return apply

    cases = [
        ("xdist-ord0", duplicate_case),
        ("sharded", duplicate_noncollection_skip_in_shards),
        ("xdist-ord0", bump_suite_tests),
        ("xdist-ord0", edit_json("report.json", lambda r: r["metrics"]["test_counts"].update(passed=99))),
        ("xdist-ord0", edit_json("report.json", lambda r: r["ci"].update(passed=True))),
        ("xdist-ord0", edit_json("report.json", lambda r: r["ci"]["flags"].update(TestWorkers=9))),
        ("xdist-ord0", edit_json("report.json", lambda r: r["metrics"].update(queue_wait_ms=999))),
        ("xdist-ord0", edit_json("report.json", lambda r: r["calibration"].update(run_id="0" * 16))),
        ("xdist-ord0", edit_json("evidence.json", lambda e: e["workers"].pop(0))),
        ("xdist-ord0", edit_json("evidence.json", lambda e: e["configured"].__setitem__(0, "gw-x"))),
        ("xdist-ord0", edit_json("evidence.json", lambda e: e["workers"][0].update(crashed=True))),
        ("xdist-ord0", edit_json("durations_report.json", lambda d: d.update(durations={}))),
    ]
    for index, (key, apply) in enumerate(cases):
        _, row, _ = _inspect_copy(evidence, baselines, tmp_path / str(index), key, mutate=apply)
        assert row["errors"], f"mutation {index} was not rejected"
        assert "stop" not in row, f"artifact validation error escalated to stop: {row.get('stop')}"

    for fn in [
        lambda a: (a / "junit.xml").write_text("<testsuites><broken", encoding="utf-8"),
        lambda a: (a / "junit.xml").unlink(),
        lambda a: (a / "rogue.xml").write_text("<testsuite />", encoding="utf-8"),
        lambda a: (a / "test.log").unlink(),
    ]:
        _, row, _ = _inspect_copy(evidence, baselines, tmp_path, "xdist-ord0", mutate=lambda a, r, s, f=fn: f(a))
        assert row["errors"] and "stop" not in row

    _, row, _ = _inspect_copy(
        evidence, baselines, tmp_path, "xdist-ord0",
        mutate=lambda a, r, s: (a / "report.json").write_text(
            '{"schema_version": 1, "schema_version": 1}', encoding="utf-8"
        ),
    )
    assert row["errors"] and "stop" not in row


@requires_xdist
def test_corpus_mismatch_against_reference_is_rejected(evidence, baselines, tmp_path):
    _, first, _ = _inspect_copy(evidence, baselines, tmp_path, "xdist-ord0")

    def rename_case(art, row, state):
        path = art / "junit.xml"
        tree = ET.parse(path)
        case = next(c for c in tree.getroot().findall(".//testcase") if c.get("name", "").startswith("test_"))
        case.set("name", "test_renamed_outside_reference")
        tree.write(path, encoding="utf-8", xml_declaration=True)

    _, row, _ = _inspect_copy(evidence, baselines, tmp_path, "xdist-ord0", mutate=rename_case,
                              state_extra={"corpus": first["corpus"]})
    assert row["errors"] and "stop" not in row
    assert row["corpus"]["executed_sha256"] != first["corpus"]["executed_sha256"]


@requires_xdist
def test_corrupt_duration_and_nan_payloads_are_rejected(evidence, baselines, tmp_path):
    src, row_template, hist_sha = baselines["xdist-ord0"]
    dst = tmp_path / "nan-case" / src.name
    shutil.copytree(src, dst)
    data = json.loads((dst / "durations_report.json").read_text(encoding="utf-8"))
    data["durations"][next(iter(data["durations"]))] = float("nan")
    (dst / "durations_report.json").write_text(json.dumps(data), encoding="utf-8")
    row = {**row_template, "errors": [], "failed_tests": []}
    evidence.inspect(dst, row, {"source": {"head": HEAD_SHA}, "history_sha256": hist_sha})
    assert row["errors"] and "stop" not in row
    assert "timed_sha256" not in row

    dst2 = tmp_path / "incomplete-timings" / src.name
    shutil.copytree(src, dst2)
    data = json.loads((dst2 / "durations_report.json").read_text(encoding="utf-8"))
    data["durations"].pop(next(iter(data["durations"])))
    (dst2 / "durations_report.json").write_text(json.dumps(data), encoding="utf-8")
    row2 = {**row_template, "errors": [], "failed_tests": []}
    evidence.inspect(dst2, row2, {"source": {"head": HEAD_SHA}, "history_sha256": hist_sha})
    assert row2["errors"] and "stop" not in row2
    assert "timed_sha256" not in row2


@requires_xdist
def test_ordering_fallback_and_unstable_order_are_rejected(evidence, baselines, tmp_path):
    def fallback(art, row, state):
        p = art / "evidence.json"
        data = json.loads(p.read_text(encoding="utf-8"))
        for worker in data["workers"]:
            coll = worker["collection"]
            coll["after_sha256"] = coll["before_sha256"]
            coll["reordered"] = False
        p.write_text(json.dumps(data), encoding="utf-8")

    _, row, _ = _inspect_copy(evidence, baselines, tmp_path, "xdist-ord1", mutate=fallback)
    assert row["errors"] and "stop" not in row

    _, row2, _ = _inspect_copy(
        evidence, baselines, tmp_path, "xdist-ord1", state_extra={"ordered_sha256": "c" * 64},
    )
    assert row2["errors"] and "stop" not in row2


@requires_xdist
def test_source_history_inventory_and_timeout_stage_changes_stop_immediately(evidence, baselines, tmp_path):
    def edit_report(fn):
        def apply(art, row, state):
            p = art / "report.json"
            data = json.loads(p.read_text(encoding="utf-8"))
            fn(data)
            p.write_text(json.dumps(data), encoding="utf-8")
        return apply

    cases = [
        (edit_report(lambda r: r["ci"].update(dirty=True)), False),
        (edit_report(lambda r: r["ci"].update(head="d" * 40)), False),
        (edit_report(lambda r: r["calibration"].update(history_sha256="e" * 64)), False),
        (edit_report(lambda r: r["calibration"].update(inventory_sha256="f" * 64)), True),
        (edit_report(lambda r: r["calibration"].update(timeout_stage="test")), False),
    ]
    for mutate, pin_inventory in cases:
        extra = {"inventory_sha256": INV_SHA} if pin_inventory else None
        _, row, _ = _inspect_copy(evidence, baselines, tmp_path, "xdist-ord0", mutate=mutate, state_extra=extra)
        assert isinstance(row.get("stop"), str) and row["stop"]

    _, row2, _ = _inspect_copy(
        evidence, baselines, tmp_path, "xdist-ord0",
        mutate=lambda a, r, s: (a / "test_durations.json").write_text('{"tampered": true}', encoding="utf-8"),
    )
    assert isinstance(row2.get("stop"), str) and row2["stop"]


@pytest.mark.parametrize("line", [
    "timeout after 1800s",
    "E   subprocess.TimeoutExpired: timed out at C:/Users/private/secret_runner.py",
    "Timeout (0:05:00)!",
])
@requires_xdist
def test_log_timeout_text_is_sanitized_rejection_evidence_not_stop(evidence, baselines, tmp_path, line):
    _, clean_row, _ = _inspect_copy(evidence, baselines, tmp_path, "xdist-ord0")

    def add_log_line(art, row, state):
        with (art / "test.log").open("a", encoding="utf-8") as stream:
            stream.write(line + "\nE   AssertionError: private path C:/Users/PrivateUser/abc\n")

    dst, row, _ = _inspect_copy(evidence, baselines, tmp_path, "xdist-ord0", mutate=add_log_line)
    assert set(row["errors"]) - set(clean_row["errors"])
    assert "stop" not in row, "log timeout text alone must not be an immediate machine stop"
    archived = (dst / "test.log").read_text(encoding="utf-8")
    assert "PrivateUser" not in archived and "secret_runner" not in archived
    assert all("PrivateUser" not in error and "secret_runner" not in error for error in row["errors"])


@pytest.mark.parametrize("line", [
    "[gw1] node down", "Fatal Python error: Aborted", "E   MemoryError: allocation failed",
])
@requires_xdist
def test_crash_lines_in_log_are_sanitized_rejection_evidence(evidence, baselines, tmp_path, line):
    _, clean_row, _ = _inspect_copy(evidence, baselines, tmp_path, "xdist-ord0")

    def add_log_line(art, row, state):
        with (art / "test.log").open("a", encoding="utf-8") as stream:
            stream.write(line + "\n")

    dst, row, _ = _inspect_copy(evidence, baselines, tmp_path, "xdist-ord0", mutate=add_log_line)
    assert set(row["errors"]) - set(clean_row["errors"]) and "stop" not in row
    assert line not in (dst / "test.log").read_text(encoding="utf-8")


@requires_xdist
def test_contain_failure_identity_and_junit_are_sanitized(evidence, baselines, tmp_path):
    contain_name = "test_settings_polling_tolerates_concurrent_credential_saves_on_windows"

    def inject_contain(art, row, state):
        with (art / "test.log").open("a", encoding="utf-8") as stream:
            line = f"FAILED tests/test_settings.py::{contain_name} - AssertionError: C:/Users/{PRIVATE_MARK}/a.py"
            stream.write(line + "\n")

    dst, row, _ = _inspect_copy(evidence, baselines, tmp_path, "xdist-ord0", mutate=inject_contain)
    assert row.get("stop") == contain_name
    assert row["failed_tests"] and all(item["message"] == "AssertionError" for item in row["failed_tests"])
    blob = json.dumps(row, ensure_ascii=False) + (dst / "test.log").read_text(encoding="utf-8")
    assert PRIVATE_MARK not in blob and "C:/Users" not in blob


@requires_xdist
def test_real_pytest_failure_evidence_never_leaks_paths_or_bodies(evidence, baselines, tmp_path):
    dst, row, _ = _inspect_copy(evidence, baselines, tmp_path, "failed")
    assert row["errors"] and row["failed_tests"]
    assert any(item["message"] == "AssertionError" for item in row["failed_tests"])
    for file in dst.rglob("*"):
        if file.is_file():
            text = file.read_text(encoding="utf-8", errors="replace")
            assert PRIVATE_MARK not in text and "secretuser" not in text
    xml_root = ET.parse(dst / "junit.xml").getroot()
    for tag in ("system-out", "system-err", "property"):
        assert all(not (el.text or el.attrib) for el in xml_root.iter(tag))


@requires_xdist
@pytest.mark.parametrize("err_kind", ["errno", "winerror"])
def test_failure_errno_and_winerror_recorded_without_filename(evidence, baselines, tmp_path, err_kind):
    tag = "[Errno 13]" if err_kind == "errno" else "[WinError 32]"

    def inject(art, row, state):
        with (art / "test.log").open("a", encoding="utf-8") as stream:
            stream.write(f"FAILED tests/test_os.py::test_io - PermissionError: {tag} C:/secret/dir/file.txt\n")

    _, row, _ = _inspect_copy(evidence, baselines, tmp_path, "xdist-ord0", mutate=inject)
    item = next(i for i in row["failed_tests"] if i["test"] == "tests.test_os::test_io")
    key = "errno" if err_kind == "errno" else "winerror"
    assert item[key] == (13 if err_kind == "errno" else 32)
    assert "file.txt" not in json.dumps(item)


@requires_xdist
def test_failed_redaction_sets_stop_and_fixed_diagnostic(evidence, baselines, tmp_path, monkeypatch):
    real_replace = Path.replace

    def broken_replace(self, target):
        if Path(target).name == "test.log":
            raise OSError("cannot write C:/Users/secretuser/file")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", broken_replace)
    dst, row, _ = _inspect_copy(evidence, baselines, tmp_path, "xdist-ord0")
    assert isinstance(row.get("stop"), str) and row["stop"] and row["errors"]
    assert all("secretuser" not in error and "C:/" not in error for error in row["errors"])
    assert (dst / "test.log").is_file()
