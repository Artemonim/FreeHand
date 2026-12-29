"""Execute a single FreeHand CI check, inventory probe or explicit baseline update."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import traceback
import xml.etree.ElementTree as ET

from inputs import (
    CACHE,
    ROOT,
    WINDOWS,
    ci_python,
    config,
    executable,
    files,
    find_chrome,
    inventory,
    line_fingerprints,
    read_baseline,
    read_json,
    sha256,
    tools,
    write_baseline,
)
from windows_headless import monitor


UV = ["uv", "run", "--no-sync"]
# * Enable only after the calibrated worksteal comparison clears the speed threshold.
DURATION_ORDERING_ENABLED = False
DESKTOP = ROOT / "desktop"
COVERAGE = CACHE / "coverage"
DIST = CACHE / "dist"
WINDOWS_BROWSER = (
    "tests/test_web_daily.py::test_integrated_terminal_renders_real_shell_output"
)
PIP_AUDIT_EXCEPTION_DEADLINE = datetime(2026, 12, 29, 16, 36, tzinfo=timezone.utc)
PIP_AUDIT_EXCEPTION_PACKAGE = "pillow"
PIP_AUDIT_EXCEPTION_VERSION = "13.0.0"
PIP_AUDIT_EXCEPTION_ID = "CVE-2026-137940"
PIP_AUDIT_EXCEPTION_ALIAS = "GHSA-rr9w-vmjp-9cg9"


def _invoke(command, *, cwd=ROOT, env=None, capture=False, silent=False, timeout=None):
    """Execute one command and print both streams without enforcing a status."""
    args = [str(item) for item in command]
    print(f"[{cwd.relative_to(ROOT)}] {subprocess.list2cmdline(args)}", flush=True)
    result = subprocess.run(
        args,
        cwd=cwd,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        stdout=subprocess.PIPE if capture or silent else None,
        stderr=subprocess.PIPE if capture or silent else subprocess.STDOUT,
        timeout=timeout,
    )
    for output in (result.stdout, result.stderr):
        if output:
            print(output.decode("utf-8", "replace"), end="", flush=True)
    return result


def run(command, *, cwd=ROOT, env=None, capture=False, silent=False) -> str:
    """Stream tool output except where stdout itself is part of the contract."""
    args = [str(item) for item in command]
    result = _invoke(command, cwd=cwd, env=env, capture=capture, silent=silent)
    if result.returncode:
        raise RuntimeError(
            f"{subprocess.list2cmdline(args[:5])} exited {result.returncode}"
        )
    if silent and (result.stdout or result.stderr):
        raise RuntimeError("ruff check must produce no output")
    if capture and not (result.stdout or b"").strip():
        raise RuntimeError(f"{args[0]} returned empty stdout")
    return result.stdout.decode("utf-8") if capture else ""


def outcome(
    note, *, status="ok", details=None, metrics=None, count=1, rule="check_failed"
) -> dict:
    """Create one result, with a grouped AE2 issue for each non-passing check."""
    issues = []
    if status != "ok":
        issues.append({"language": "ci", "rule": rule, "count": count, "message": note})
    return {
        "status": status,
        "note": note,
        "details": details or {},
        "metrics": metrics or {},
        "issues": issues,
    }


def check_python(paths: list[str], module: str) -> None:
    """Bound each command line on Windows while compiling only enumerated inputs."""
    env = dict(os.environ, PYTHONPYCACHEPREFIX=str(CACHE / "pycache"))
    options = ["-q"] if module == "compileall" else []
    for start in range(0, len(paths), 64):
        items = ["./" + path for path in paths[start : start + 64]]
        run([*UV, "python", "-m", module, *options, *items], env=env)


def _psa_key(pwsh: str) -> str | None:
    """Bind analysis to both the scripts and the installed PowerShell toolchain."""
    scripts = [
        ROOT / "ci.ps1",
        ROOT / "PSScriptAnalyzerSettings.psd1",
        *sorted((ROOT / "tools/ci").rglob("*.ps1")),
    ]
    module_path = os.environ.get("PSModulePath", "")
    # * Manifest paths include side-by-side versions. Hash the loaded code too
    # * so in-place updates and test modules invalidate an earlier success.
    modules = []
    for entry in module_path.split(os.pathsep):
        if entry:
            folder = Path(entry) / "PSScriptAnalyzer"
            for path in sorted(folder.rglob("*")):
                if (
                    path.suffix.lower() in {".psd1", ".psm1", ".dll", ".ps1"}
                    and path.is_file()
                ):
                    modules.append((str(path), sha256(path)))
    if not modules:
        return None
    shell = Path(pwsh).resolve()
    engine = shell.with_name("pwsh.dll")
    identity = [
        sys.version,
        pwsh,
        str(shell),
        sha256(shell),
        sha256(engine) if engine.is_file() else None,
        module_path,
        modules,
        [(p.relative_to(ROOT).as_posix(), sha256(p)) for p in scripts],
    ]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _check_powershell() -> str:
    """Cache only successful analyzer runs. Cache faults never bypass the check."""
    pwsh = executable("pwsh")
    path = CACHE / "psa_cache.json"
    key = None
    try:
        key = _psa_key(pwsh)
        if key and read_json(path) == {"key": key, "status": "ok"}:
            return "hit"
    except FileNotFoundError:
        pass
    except (OSError, ValueError, RecursionError) as exc:
        print(f"Cannot read PSScriptAnalyzer cache ({type(exc).__name__})")
    run(
        [
            pwsh,
            "-NoProfile",
            "-NonInteractive",
            "-File",
            "tools/ci/self_check.ps1",
        ]
    )
    if key:
        try:
            with tempfile.TemporaryDirectory(dir=CACHE) as directory:
                temp = Path(directory) / path.name
                temp.write_text(
                    json.dumps({"key": key, "status": "ok"}), encoding="utf-8"
                )
                temp.replace(path)
        except OSError as exc:
            print(f"Cannot save PSScriptAnalyzer cache ({type(exc).__name__})")
    return "miss"


def self_check() -> dict:
    """Verify CI scripts and required tools independently of project source checks."""
    print(json.dumps(tools()))
    run(["uv", "lock", "--check", "--offline"])
    psa = _check_powershell()
    settings = read_json(ROOT / ".vscode/settings.json")
    if (
        settings.get("powershell.scriptAnalysis.enable") is not True
        or settings.get("powershell.scriptAnalysis.settingsPath")
        != "${workspaceFolder}/PSScriptAnalyzerSettings.psd1"
    ):
        raise ValueError(
            "Invalid PowerShell analysis settings in .vscode/settings.json"
        )
    read_baseline(config()["line_limit"])
    owned = ci_python()
    check_python(owned, "py_compile")
    run([*UV, "ruff", "check", "--quiet", *owned], silent=True)
    note = "PowerShell, Python, toolchain and CI settings verified"
    if psa == "hit":
        note += " (PSScriptAnalyzer: cache hit)"
    return outcome(note, details={"psa_cache": psa})


def fmt() -> dict:
    """Limit formatting policy to CI-owned Python."""
    owned = ci_python()
    run([*UV, "ruff", "format", "--check", *owned])
    return outcome(f"Formatting verified for {len(owned)} CI files")


def lint() -> dict:
    """Match the upstream lint contract, including silence on success."""
    run(
        [
            *UV,
            "ruff",
            "check",
            "--quiet",
            "src",
            "tests",
            ".github/scripts",
            "tools/ci",
        ],
        silent=True,
    )
    return outcome("ruff check clean")


def line_limits() -> dict:
    """Spend each legacy occurrence at most once, independent of line position."""
    limit = config()["line_limit"]
    allowed = read_baseline(limit)
    seen = Counter()
    examples = []
    total = violations = 0
    for name, number, width, fingerprint in line_fingerprints(limit):
        total += 1
        seen[name, fingerprint] += 1
        if seen[name, fingerprint] <= allowed.get(name, {}).get(fingerprint, 0):
            continue
        violations += 1
        location = f"{name}:{number} ({width} characters)"
        print(location)
        if len(examples) < 10:
            examples.append(location)
    if violations:
        return outcome(
            f"{violations} new lines over {limit} characters, first at {examples[0]}",
            status="fail",
            rule="line_too_long",
            count=violations,
            details={"examples": examples},
        )
    return outcome(f"No new lines over {limit} characters ({total} legacy occurrences)")


def compile_sources() -> dict:
    """Run both compilers over Git's current Python and JavaScript inputs."""
    paths = files()
    python = [path for path in paths if path.lower().endswith(".py")]
    javascript = [path for path in paths if path.lower().endswith(".js")]
    check_python(python, "compileall")
    node = executable("node")
    for path in javascript:
        run([node, "--check", "./" + path])
    return outcome(f"{len(python)} Python and {len(javascript)} JavaScript files")


def runtime_stdlib() -> dict:
    """Check the standalone runtime with the selected CI Python."""
    run([*UV, "python", "-I", "-S", ".github/scripts/check_runtime.py"])
    return outcome("Isolated standard library runtime imports verified")


def desktop_tree_digest() -> bytes:
    """Bind the install to npm's hidden lock and verify all recorded package paths."""
    lock = DESKTOP / "node_modules/.package-lock.json"
    packages = read_json(lock).get("packages")
    if not isinstance(packages, dict):
        raise ValueError(
            "Expected a packages object in desktop/node_modules/.package-lock.json"
        )
    for name in packages:
        if not name:
            continue
        path = Path(name)
        if path.anchor or ".." in path.parts:
            raise ValueError(f"Invalid desktop package path: {name}")
        installed = DESKTOP / path
        if not (installed.is_dir() or installed.is_file()):
            raise FileNotFoundError(f"Missing installed desktop package: {name}")
    return sha256(lock).encode("ascii")


def desktop() -> dict:
    """Refresh npm dependencies when the lock or installed tree is stale."""
    executable("node")
    npm = executable("npm")
    digest = sha256(DESKTOP / "package-lock.json").encode("ascii")
    stamps = (
        CACHE / "desktop_modules.sha256",
        DESKTOP / "node_modules/.ci-install.sha256",
    )
    tree_stamp = CACHE / "desktop_tree.sha256"
    # * npm prune can change the hidden lock without replacing the install marker.
    try:
        current = (
            all(stamp.read_bytes().strip() == digest for stamp in stamps)
            and tree_stamp.read_bytes().strip() == desktop_tree_digest()
        )
    except (OSError, ValueError, RecursionError):
        current = False
    if not current:
        # * A failed npm ci can leave a partial directory even when the lock did not change.
        for stamp in (*stamps, tree_stamp):
            stamp.unlink(missing_ok=True)
        # * The build checks need dev dependencies even if the caller sets NODE_ENV=production or omit=dev.
        install_env = {
            key: value
            for key, value in os.environ.items()
            if key.upper() != "NPM_CONFIG_INCLUDE"
        }
        install_env["npm_config_include"] = "dev"
        run([npm, "ci"], cwd=DESKTOP, env=install_env)
        tree_digest = desktop_tree_digest()
        for stamp in stamps:
            stamp.write_bytes(digest)
        tree_stamp.write_bytes(tree_digest)
    for task in ("test:build-deps", "test:updates"):
        run([npm, "run", task], cwd=DESKTOP)
    return outcome("Desktop dependency and update contracts passed")


def test_scope(browser: bool) -> tuple[str, list[str], dict]:
    """Select only the native CI job for the current OS and describe its boundaries."""
    if not WINDOWS:
        suite = "browser" if browser else "core"
        return f"POSIX full {suite}", [f"--suite={suite}"], {}
    if browser:
        return "Windows real terminal smoke", [WINDOWS_BROWSER], {}
    return "Windows full core", ["--suite=core"], {"suite": "core"}


def test_counts(directory: Path) -> dict:
    """Read only suite results. A plugin probe can also leave an XML file."""
    junit = directory / "junit.xml"
    paths = [junit] if junit.is_file() else sorted(directory.glob("shard-*.xml"))
    if not paths:
        raise ValueError("Missing pytest JUnit XML")
    total = failures = skipped = 0
    for path in paths:
        root = ET.parse(path).getroot()
        suites = list(root.iter("testsuite"))
        if not suites:
            raise ValueError(f"No testsuite in {path.name}")
        for suite in suites:
            tests, failed, errors, skips = (
                int(suite.attrib[key])
                for key in ("tests", "failures", "errors", "skipped")
            )
            if min(tests, failed, errors, skips) < 0 or failed + errors + skips > tests:
                raise ValueError(f"Inconsistent pytest counts in {path.name}")
            total += tests
            failures += failed + errors
            skipped += skips
    return {
        "total": total,
        "passed": total - failures - skipped,
        "skipped": skipped,
        "failed": failures,
    }


def _prepend_pythonpath(env: dict, folder: Path) -> None:
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, (str(folder), env.get("PYTHONPATH")))
    )


def _duration_options(
    env: dict, scratch: Path, calibration: str | None = None
) -> list[str]:
    """Probe the optional plugin in the same interpreter and import environment."""
    plugin = ["-p", "duration_plugin"]
    try:
        probe = _invoke(
            [*UV, "pytest", *plugin, "--version", f"--junitxml={scratch}/probe.xml"],
            env=env,
            timeout=60,
        )
        if probe.returncode:
            print(f"Duration plugin unavailable (pytest exited {probe.returncode})")
            return []
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"Cannot probe duration plugin ({type(exc).__name__})")
        return []
    if calibration:
        # * The plugin receives the mode only on this invocation, never through nested pytest environments.
        return [*plugin, f"--ci-calibration={calibration}"]
    default = "1" if DURATION_ORDERING_ENABLED else "0"
    ordering = os.environ.get("FREEHAND_CI_DURATION_ORDERING", default) == "1"
    env.update(
        FREEHAND_CI_DURATION_REPORT=str(scratch / "durations_report.json"),
        FREEHAND_CI_DURATION_HISTORY=str(CACHE / "test_durations.json"),
        FREEHAND_CI_DURATION_ORDERING="1" if ordering else "0",
    )
    return plugin


def _record_durations(scratch: Path) -> None:
    try:
        report = scratch / "durations_report.json"
        if report.is_file():
            import duration_plugin

            duration_plugin.update_history(CACHE, report, full=True)
    except Exception as exc:
        # * Invalid or inaccessible scheduling data must never affect CI status.
        print(f"Cannot update duration history ({type(exc).__name__})")


def _coverage_environment(env: dict, scratch: Path, source: str) -> None:
    """Share a fresh data file prefix between pytest, combine, and both reports."""
    data_dir = scratch / "covdata"
    data_dir.mkdir(parents=True, exist_ok=True)
    data_file = str(data_dir / ".coverage")
    env.update(
        COVERAGE_FILE=data_file,
        FREEHAND_CI_COV_DATA=data_file,
        FREEHAND_CI_COV_SOURCE=str((ROOT / source).resolve()),
        PYTEST_PLUGINS=",".join(
            filter(None, (env.get("PYTEST_PLUGINS"), "coverage_plugin"))
        ),
    )


def _coverage_percent(env: dict) -> float:
    """Combine only this run's parallel files and publish the machine-readable report."""
    data_dir = Path(env["COVERAGE_FILE"]).parent
    print(f"Parallel coverage files: {len(list(data_dir.glob('.coverage.*')))}")
    run([*UV, "coverage", "combine", data_dir], env=env)
    COVERAGE.mkdir(parents=True, exist_ok=True)
    path = COVERAGE / "coverage.json"
    run([*UV, "coverage", "json", "-o", path], env=env)
    run([*UV, "coverage", "report"], env=env)
    totals = read_json(path)["totals"]
    percent = totals["percent_covered"]
    if totals["num_statements"] <= 0 or not 0 <= percent <= 100:
        raise ValueError("Invalid coverage totals")
    return percent


def suite(
    stage: str, workers: int, scratch: Path, calibration: str | None = None
) -> dict:
    """Use one pytest controller for ordinary and measured tests."""
    browser = stage == "browser"
    measured = stage == "coverage"
    scope, targets, details = test_scope(browser)
    sharded = calibration == "sharded"
    env = os.environ.copy()
    for key in ("PYTEST_ADDOPTS", "PYTHONDONTWRITEBYTECODE", "COVERAGE_PROCESS_START"):
        env.pop(key, None)
    env["PYTHONPYCACHEPREFIX"] = (
        sys.pycache_prefix if calibration else str(CACHE / "pycache")
    )
    if calibration:
        details["mode"] = calibration
        # * Failed assertions can land in retained JUnit as well as the redacted stage log.
        signals = (
            "FREEHAND_CI_DURATION_",
            "FREEHAND_CI_COV_",
            "FREEHAND_CI_CALIBRATION",
        )
        secrets = ("TOKEN", "SECRET", "PASSWORD", "API_KEY", "PRIVATE_KEY")
        for key in tuple(env):
            if (
                key.startswith(signals)
                or key.endswith(secrets)
                or key in {"PYTEST_PLUGINS", "PYTHONPATH", "CI_QUEUE_WAIT_MS"}
            ):
                env.pop(key)
    if WINDOWS:
        # * Agent launchers can pass an inherited Ctrl+C ignore bit to every new console.
        from freehand.runtime.winprocess import enable_cli_interrupt

        enable_cli_interrupt()
    if browser:
        chrome = find_chrome()
        if not chrome:
            raise RuntimeError(
                "Install Chrome/Chromium, set FREEHAND_CHROME or explicitly use -SkipBrowser"
            )
        env["FREEHAND_CHROME"] = str(chrome)
        targets.append("--require-browser")
        if WINDOWS:
            workers = 1
    elif WINDOWS:
        run(
            [
                *UV,
                "python",
                "-c",
                "import os, sys; from freehand.runtime.shellenv import resolve_windows_bash; "
                "assert sys.platform == 'win32'; print(resolve_windows_bash(os.environ))",
            ],
            env=env,
        )
    details.update(
        scope=scope,
        shards=workers,
        workers=workers,
        cache_scope="full",
        runner="pytest-xdist" if workers > 1 else "pytest",
    )
    options = []
    if sharded:
        details["runner"] = "ci.py parallel"
    elif not browser:
        _prepend_pythonpath(env, ROOT / "tools/ci")
        options = _duration_options(env, scratch, calibration)
        if calibration and not options:
            raise RuntimeError("Calibration requires the duration plugin")
    if calibration:
        # * Keep each controller's --lf state in temporary stage storage, outside retained evidence.
        cache_name = "pytest-{shard}" if sharded else "pytest"
        cache_dir = Path(env["FREEHAND_HOME"]).parent / cache_name
        options.extend(["-o", f"cache_dir={cache_dir}"])
    if workers > 1 and not sharded:
        options.extend(["-n", str(workers), "--dist", "worksteal"])
    if measured:
        policy = config()["coverage"]
        _coverage_environment(env, scratch, policy["source"])
    # * Keep pytest tmp_path outside this Git checkout. Nested projects inherit the checkout's trust key.
    junit = "shard-{shard}.xml" if sharded else "junit.xml"
    command = [
        *UV,
        "pytest",
        "-q",
        *options,
        *targets,
        "--durations=20",
        "-o",
        "faulthandler_timeout=120",
        f"--junitxml={scratch}/{junit}",
    ]
    if sharded:
        command = [
            *UV,
            "python",
            ".github/scripts/ci.py",
            "parallel",
            "--shards",
            str(workers),
            "--",
            *command,
        ]
    if WINDOWS and workers > 1 and not sharded:
        if calibration is None and not browser:
            # * Let workers clean up passing tests' tmp_path directories to reduce serial cleanup at exit.
            command.extend(["-o", "tmp_path_retention_policy=failed"])
        # * xdist adds a worker directory to every tmp_path. A deep numbered
        # * pytest root can exceed Windows path limits in nested Git fixtures.
        with tempfile.TemporaryDirectory(prefix="fh-") as base:
            result = _invoke([*command, f"--basetemp={base}/t"], env=env)
    else:
        result = _invoke(command, env=env)
    details["pytest_exit_code"] = result.returncode
    metrics = {}
    errors = []
    try:
        counts = test_counts(scratch)
    except (OSError, ValueError, KeyError, ET.ParseError) as exc:
        errors.append(f"Missing or invalid pytest JUnit XML: {exc}")
    else:
        details["counts"] = counts
        metrics["browser_counts" if browser else "test_counts"] = counts
        if counts["failed"] or counts["total"] <= counts["skipped"]:
            errors.append(f"Incomplete pytest results: {counts}")
        if browser and counts["skipped"]:
            errors.append(f"Required browser tests skipped: {counts['skipped']}")
    if result.returncode:
        errors.append(f"pytest exited {result.returncode}")
    tests_failed = bool(errors)
    if measured:
        # * Even a failed test run can produce valuable coverage diagnostics.
        try:
            percent = _coverage_percent(env)
            details.update(
                policy=policy, percent_covered=percent, coverage_percent=percent
            )
        except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
            errors.append(f"Coverage reporting failed: {exc}")
    print(json.dumps(details))
    if errors:
        return outcome(
            " | ".join(errors),
            status="fail",
            details=details,
            metrics=metrics,
            rule="test_failed" if tests_failed else "check_failed",
        )
    if not measured:
        return outcome(
            f"{scope}, {counts['passed']} passed, {counts['skipped']} skipped, {workers} worker(s)",
            details=details,
            metrics=metrics,
        )
    floor, warn = policy["fail_percent"], policy["warn_percent"]
    status = "ok"
    if floor is not None and percent < floor:
        status = "fail"
    elif percent < warn:
        status = "warn"
    metrics["coverage"] = {"status": status, "lines_percent": percent}
    return outcome(
        f"{percent:.2f}% line coverage on {scope} (warn below {warn}%, floor {floor})",
        status=status,
        rule=f"below_{status}",
        details=details,
        metrics=metrics,
    )


def utc_now() -> datetime:
    """Read the audit exception clock through one seam that tests can replace."""
    return datetime.now(timezone.utc)


def evaluate_pip_audit(output: str, returncode: int, expected: set, now: datetime):
    """Verify a pip-audit report and permit only the dated Pillow advisory."""
    from packaging.utils import canonicalize_name
    from packaging.version import Version

    if returncode not in (0, 1):
        raise RuntimeError(f"pip-audit exited {returncode}")
    try:
        payload = json.loads(output)
    except json.JSONDecodeError as exc:
        raise ValueError("Invalid pip-audit JSON report") from exc
    if not isinstance(payload, dict) or not isinstance(
        payload.get("dependencies"), list
    ):
        raise ValueError("Invalid pip-audit JSON report")
    if "fixes" in payload and payload["fixes"] != []:
        raise RuntimeError("pip-audit report contains proposed fixes")
    audited = set()
    names = set()
    approved = 0
    for dependency in payload["dependencies"]:
        if not isinstance(dependency, dict):
            raise ValueError("Invalid pip-audit dependency entry")
        raw_name = dependency.get("name")
        if not isinstance(raw_name, str) or not raw_name:
            raise ValueError("Invalid pip-audit dependency name")
        name = canonicalize_name(raw_name)
        if name in names:
            raise ValueError(f"Duplicate audited dependency: {name}")
        names.add(name)
        raw_version = dependency.get("version")
        if not isinstance(raw_version, str):
            raise ValueError(f"Invalid audited version for {name}")
        version = Version(raw_version)
        if "skip_reason" in dependency:
            raise RuntimeError(f"Incomplete or vulnerable dependency: {name}")
        vulns = dependency.get("vulns")
        if not isinstance(vulns, list):
            raise RuntimeError(f"Incomplete or vulnerable dependency: {name}")
        for vuln in vulns:
            if not (
                isinstance(vuln, dict)
                and name == PIP_AUDIT_EXCEPTION_PACKAGE
                and raw_version == PIP_AUDIT_EXCEPTION_VERSION
                and vuln.get("id") == PIP_AUDIT_EXCEPTION_ID
                and vuln.get("aliases") == [PIP_AUDIT_EXCEPTION_ALIAS]
                and "fix_versions" in vuln
                and vuln["fix_versions"] == []
            ):
                detail = vuln.get("id") if isinstance(vuln, dict) else vuln
                raise RuntimeError(
                    f"Unapproved vulnerability for {name}=={raw_version}: {detail}"
                )
            approved += 1
        audited.add((name, version))
    if expected != audited:
        raise RuntimeError("pip-audit results do not match all applicable locked pins")
    if approved:
        if approved != 1:
            raise RuntimeError("Duplicate approved pip-audit advisory")
        if returncode != 1:
            raise RuntimeError("Vulnerable pip-audit report did not exit 1")
        if "fixes" not in payload:
            raise RuntimeError("pip-audit report omitted empty fixes")
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("pip-audit exception clock must be timezone-aware UTC")
        expires = PIP_AUDIT_EXCEPTION_DEADLINE.isoformat().replace("+00:00", "Z")
        if now >= PIP_AUDIT_EXCEPTION_DEADLINE:
            raise RuntimeError(
                f"{PIP_AUDIT_EXCEPTION_ID} for {PIP_AUDIT_EXCEPTION_PACKAGE}=="
                f"{PIP_AUDIT_EXCEPTION_VERSION} expired at {expires}"
            )
        return len(audited), {
            "package": PIP_AUDIT_EXCEPTION_PACKAGE,
            "version": PIP_AUDIT_EXCEPTION_VERSION,
            "id": PIP_AUDIT_EXCEPTION_ID,
            "alias": PIP_AUDIT_EXCEPTION_ALIAS,
            "expires_at_utc": expires,
        }
    if returncode != 0:
        raise RuntimeError(
            f"pip-audit exited {returncode} without an approved advisory"
        )
    return len(audited), None


def audit_python(scratch: Path) -> tuple[int, dict | None]:
    """Audit the locked environment installed for CI without a second dependency resolution."""
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
    from packaging.version import Version

    requirements = scratch / "requirements.txt"
    run(
        [
            "uv",
            "export",
            "--frozen",
            "--no-default-groups",
            "--extra",
            "dev",
            "--group",
            "ci",
            "--no-hashes",
            "--no-emit-project",
            "--no-header",
            "--no-annotate",
            "--output-file",
            requirements,
        ]
    )
    expected = set()
    for line in requirements.read_text(encoding="utf-8").splitlines():
        if line.strip():
            req = Requirement(line)
            if req.marker is None or req.marker.evaluate():
                (pin,) = req.specifier
                if pin.operator != "==":
                    raise ValueError(f"Unpinned requirement: {req.name}")
                expected.add((canonicalize_name(req.name), Version(pin.version)))
    if not expected:
        raise ValueError("No locked dependencies exported")
    result = _invoke(
        [
            *UV,
            "pip-audit",
            "--requirement",
            requirements,
            "--strict",
            "--no-deps",
            "--disable-pip",
            "--format",
            "json",
            "--desc",
            "off",
            "--cache-dir",
            scratch / "audit-cache",
        ],
        capture=True,
    )
    return evaluate_pip_audit(
        result.stdout.decode("utf-8"), result.returncode, expected, utc_now()
    )


def security(scratch: Path) -> dict:
    """Keep the project's npm exception policy and report both independent audit results."""
    errors = []
    try:
        # * Offline npm can return an empty success, and production mode omits development dependencies.
        npm_env = {
            key: value
            for key, value in os.environ.items()
            if not key.upper().startswith("NPM_CONFIG_") and key.upper() != "NODE_ENV"
        }
        npm_env.update(
            npm_config_offline="false",
            npm_config_production="false",
            NODE_ENV="development",
        )
        npm = run(
            [*UV, "python", "../.github/scripts/npm_audit.py"],
            cwd=DESKTOP,
            env=npm_env,
            capture=True,
        )
        if not npm.startswith("npm audit: no unreviewed advisories"):
            raise ValueError("Missing npm audit success result")
    except (OSError, RuntimeError, ValueError) as exc:
        errors.append(f"npm audit: {exc}")
    try:
        count, exception = audit_python(scratch)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        errors.append(f"pip-audit: {exc}")
    if errors:
        raise RuntimeError(" | ".join(errors))
    note = f"npm policy passed, {count} locked Python dependencies audited"
    if exception:
        return outcome(
            f"{note}; temporary exception {exception['package']}=="
            f"{exception['version']} {exception['id']} ({exception['alias']}) "
            f"until {exception['expires_at_utc']}",
            status="warn",
            rule="pip_audit_exception",
            details={"pip_audit_exception": exception},
        )
    return outcome(note)


def build() -> dict:
    """Require fresh, nonempty packages of both requested formats."""
    DIST.mkdir(parents=True, exist_ok=True)
    for pattern in ("*.whl", "*.tar.gz"):
        for path in DIST.glob(pattern):
            path.unlink()
    run(["uv", "build", "--out-dir", ".ci_cache/dist"])
    sizes = {}
    for pattern in ("*.whl", "*.tar.gz"):
        packages = [
            path
            for path in DIST.glob(pattern)
            if path.is_file() and path.stat().st_size
        ]
        if not packages:
            raise RuntimeError(f"uv build produced no nonempty {pattern} package")
        sizes.update({path.name: path.stat().st_size for path in packages})
    return outcome(
        "Wheel and source distribution built", metrics={"artifact_bytes": sizes}
    )


def launch() -> dict:
    """Never fall back to a globally installed FreeHand if the project CLI is missing."""
    cli = Path(executable("freehand"))
    if cli.parent != Path(sys.executable).parent:
        raise RuntimeError(
            "Missing project CLI. Run uv sync --locked --extra dev --group ci."
        )
    for option in ("--version", "--help"):
        run(
            [*UV, "freehand", option],
            env=dict(os.environ, UV_OFFLINE="1"),
            capture=True,
        )
    return outcome("Isolated project CLI --version and --help passed")


CHECKS = {
    "self-check": self_check,
    "fmt": fmt,
    "lint": lint,
    "line-limits": line_limits,
    "compile": compile_sources,
    "runtime-stdlib": runtime_stdlib,
    "desktop": desktop,
    "build": build,
    "launch": launch,
}


def execute(
    stage: str, workers: int, scratch: Path, calibration: str | None = None
) -> dict:
    """Dispatch one stage. Only the PowerShell orchestrator selects the pipeline."""
    if stage in {"test", "browser", "coverage"}:
        return suite(stage, workers, scratch, calibration)
    if stage == "security":
        return security(scratch)
    return CHECKS[stage]()


def main() -> int:
    """Provide single-stage execution and explicit maintenance operations."""
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--stage", choices=sorted({*CHECKS, "test", "coverage", "browser", "security"})
    )
    mode.add_argument(
        "--inventory",
        action="store_true",
        help="Collect the working-tree hash and tool inventory",
    )
    mode.add_argument(
        "--write-line-limits-baseline",
        action="store_true",
        help="Replace the line debt baseline",
    )
    parser.add_argument(
        "--result", type=Path, help="JSON output path for a stage or inventory"
    )
    parser.add_argument("--test-workers", type=int, choices=range(1, 65))
    parser.add_argument("--calibration", help=argparse.SUPPRESS)
    args = parser.parse_args()
    calibration = artifacts = None
    if args.calibration is not None:
        token = re.fullmatch(
            r"v1-([0-9a-f]{16})-([0-9a-f]{16})-(sharded|xdist-ord[01])",
            args.calibration,
        )
        if (
            not token
            or not WINDOWS
            or args.stage != "test"
            or (args.test_workers or 0) < 2
            or not args.result
            or not re.fullmatch(
                r"\.ci_cache/temp/[0-9a-f]{32}/test\.json", args.result.as_posix()
            )
        ):
            parser.error("Invalid calibration request")
        series, run_id, calibration = token.groups()
        expected = CACHE / "mc2b" / series / "pycache"
        if sys.dont_write_bytecode or sys.pycache_prefix != str(expected):
            parser.error("Inactive or mismatched calibration bytecode cache")
        artifacts = CACHE / "cal" / run_id
        args.result = ROOT / args.result
    if args.write_line_limits_baseline:
        write_baseline()
        return 0
    if args.result is None:
        parser.error("--result is required with --stage and --inventory")
    args.result = args.result.absolute()
    os.chdir(ROOT)
    os.environ["PYTHONUTF8"] = "1"
    os.environ["UV_PYTHON_DOWNLOADS"] = "never"
    temp = CACHE / "temp"
    temp.mkdir(parents=True, exist_ok=True)
    if args.inventory:
        with monitor():
            result = inventory()
    else:
        result = None
        try:
            if args.stage in {"test", "coverage", "browser", "launch"}:
                for key in (
                    "FREEHAND_AUTH_BASE",
                    "FREEHAND_SUBAGENT_ENVELOPE",
                    "FREEHAND_SESSION",
                    "OPENAI_API_KEY",
                    "ANTHROPIC_API_KEY",
                    "GITHUB_TOKEN",
                    "GH_TOKEN",
                    "COPILOT_GITHUB_TOKEN",
                ):
                    os.environ.pop(key, None)
            # * The orchestrator also owns this scratch space after a forced termination.
            parent = args.result.parent if args.result.parent.parent == temp else temp
            with tempfile.TemporaryDirectory(dir=parent) as directory:
                scratch = Path(directory)
                home = scratch / "home"
                home.mkdir()
                os.environ["FREEHAND_HOME"] = str(home)
                with monitor():
                    result = execute(
                        args.stage,
                        args.test_workers or 3,
                        artifacts or scratch,
                        calibration,
                    )
                if (
                    not calibration
                    and args.stage in {"test", "coverage"}
                    and result["status"] in {"ok", "warn"}
                ):
                    _record_durations(scratch)
        except Exception as exc:
            # * The protocol needs a structured failure as well as the diagnostic traceback.
            traceback.print_exc()
            if result is None:
                result = outcome(f"{type(exc).__name__}: {exc}", status="fail")
            else:
                error = f"{type(exc).__name__}: {exc}"
                metrics = dict(result.get("metrics") or {})
                metrics.pop("coverage", None)
                details = dict(result.get("details") or {})
                details["headless_error"] = error
                failure = outcome(
                    error, status="fail", details=details, metrics=metrics
                )
                failure["issues"] = [*(result.get("issues") or []), *failure["issues"]]
                failure["note"] = f"{result.get('note', 'Completed stage')} | {error}"
                result = failure
        result["name"] = args.stage
        for issue in result["issues"]:
            issue["tool"] = args.stage
        print(result["note"])
    args.result.parent.mkdir(parents=True, exist_ok=True)
    args.result.write_text(json.dumps(result, allow_nan=False), encoding="utf-8")
    return int(result.get("status") == "fail")


if __name__ == "__main__":
    sys.exit(main())
