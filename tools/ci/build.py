"""Execute a single FreeHand CI check, inventory probe or explicit baseline update."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import traceback
import xml.etree.ElementTree as ET

from inputs import (
    CACHE,
    LOCAL_TEST,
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
DESKTOP = ROOT / "desktop"
COVERAGE = CACHE / "coverage"
DIST = CACHE / "dist"
WINDOWS_TESTS = [
    "tests/test_windows_headless.py",
    "tests/test_windows_locks.py",
    "tests/test_daemon.py",
    "tests/test_auth.py",
    "tests/test_windows_command_shells.py",
    "tests/test_ci.py",
    "tests/test_release_workflows.py",
    "tests/test_brand_assets.py",
    "tests/test_harness_scripts.py",
]
WINDOWS_BROWSER = (
    "tests/test_web_daily.py::test_integrated_terminal_renders_real_shell_output"
)
# * test_ci's nested collection imports the POSIX-only fcntl module.
POSIX_MODULES = ("test_terminal_startup_cleanup",)
# * These Linux/macOS bundle fixtures create symlinks, unavailable on stock Windows.
BUNDLE_CASES = (
    "test_prepare_chrome_restores_app_bundle_and_preserves_resources_and_source",
    "test_prepare_chrome_leaves_native_paths_unchanged",
    "test_chrome_entrypoint_exports_prepared_path_before_browser_health_check",
)
PIP_AUDIT_EXCEPTION_DEADLINE = datetime(2026, 12, 29, 16, 36, tzinfo=timezone.utc)
PIP_AUDIT_EXCEPTION_PACKAGE = "pillow"
PIP_AUDIT_EXCEPTION_VERSION = "13.0.0"
PIP_AUDIT_EXCEPTION_ID = "CVE-2026-137940"
PIP_AUDIT_EXCEPTION_ALIAS = "GHSA-rr9w-vmjp-9cg9"


def _invoke(command, *, cwd=ROOT, env=None, capture=False, silent=False):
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
        raise RuntimeError("pyflakes must produce no output")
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


def self_check() -> dict:
    """Verify CI scripts and required tools independently of project source checks."""
    print(json.dumps(tools()))
    run(["uv", "lock", "--check", "--offline"])
    run(
        [
            executable("pwsh"),
            "-NoProfile",
            "-NonInteractive",
            "-File",
            "tools/ci/self_check.ps1",
        ]
    )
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
    run([*UV, "pyflakes", *owned], silent=True)
    return outcome("PowerShell, Python, toolchain and CI settings verified")


def fmt() -> dict:
    """Limit formatting policy to CI-owned Python."""
    owned = ci_python()
    run([*UV, "ruff", "format", "--check", *owned])
    return outcome(f"Formatting verified for {len(owned)} CI files")


def lint() -> dict:
    """Match the upstream lint contract, including silence on success."""
    run([*UV, "pyflakes", "src", "tests", ".github/scripts", "tools/ci"], silent=True)
    return outcome("pyflakes clean")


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
    targets = WINDOWS_TESTS.copy()
    if (ROOT / LOCAL_TEST).is_file():
        targets.append(LOCAL_TEST)
    details = {
        "targets": targets.copy(),
        "posix_collection_only": POSIX_MODULES,
        "linux_macos_symlink_fixtures": BUNDLE_CASES,
    }
    targets.extend(f"--deselect=tests/test_ci.py::{name}" for name in BUNDLE_CASES)
    return (
        "Windows headless + quality + harness + available CI contracts",
        targets,
        details,
    )


def test_counts(directory: Path, shards: int) -> dict:
    """Require real pytest results even when a launcher reports success."""
    total = failures = skipped = 0
    for index in range(1, shards + 1):
        root = ET.parse(directory / f"shard-{index}.xml").getroot()
        for suite in root.iter("testsuite"):
            total += int(suite.attrib["tests"])
            failures += int(suite.attrib["failures"]) + int(suite.attrib["errors"])
            skipped += int(suite.attrib["skipped"])
    if failures or total <= skipped:
        raise RuntimeError(
            f"Incomplete pytest results ({total=}, {failures=}, {skipped=})"
        )
    return {
        "total": total,
        "passed": total - skipped,
        "skipped": skipped,
        "failed": failures,
    }


def suite(stage: str, workers: int, scratch: Path) -> dict:
    """Use the same pytest targets and shard launcher for ordinary and measured tests."""
    browser = stage == "browser"
    measured = stage == "coverage"
    scope, targets, details = test_scope(browser)
    env = os.environ.copy()
    env.pop("PYTEST_ADDOPTS", None)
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
    elif WINDOWS:
        env["PYTEST_ADDOPTS"] = " ".join(
            f"--ignore=tests/{name}.py" for name in POSIX_MODULES
        )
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
    shards = 1 if WINDOWS and browser else workers
    details.update(scope=scope, shards=shards)
    print(json.dumps(details))
    command = [*UV]
    if measured:
        policy = config()["coverage"]
        COVERAGE.mkdir(parents=True, exist_ok=True)
        # * Unique prefixes prevent interrupted shards from contaminating a later combine.
        env["COVERAGE_FILE"] = str(COVERAGE / f".coverage-{scratch.name}")
        command.extend(
            ["coverage", "run", "--parallel-mode", "--source=" + policy["source"], "-m"]
        )
    # * Keep pytest tmp_path outside this Git checkout. Nested projects inherit the checkout's trust key.
    command.extend(
        [
            "pytest",
            "-q",
            *targets,
            "--durations=20",
            "-o",
            "faulthandler_timeout=120",
            f"--junitxml={scratch}/shard-{{shard}}.xml",
        ]
    )
    run(
        [
            *UV,
            "python",
            ".github/scripts/ci.py",
            "parallel",
            "--shards",
            str(shards),
            "--",
            *command,
        ],
        env=env,
    )
    counts = test_counts(scratch, shards)
    details["counts"] = counts
    if browser and counts["skipped"]:
        raise RuntimeError(f"Required browser tests skipped: {counts['skipped']}")
    note = f"{scope}, {counts['passed']} passed, {counts['skipped']} skipped, {shards} shard(s)"
    if not measured:
        return outcome(
            note,
            details=details,
            metrics={"browser_counts" if browser else "test_counts": counts},
        )
    path = COVERAGE / "coverage.json"
    run([*UV, "coverage", "combine"], env=env)
    run([*UV, "coverage", "json", "-o", path], env=env)
    run([*UV, "coverage", "report"], env=env)
    totals = read_json(path)["totals"]
    percent = totals["percent_covered"]
    if totals["num_statements"] <= 0 or not 0 <= percent <= 100:
        raise ValueError("Invalid coverage totals")
    floor, warn = policy["fail_percent"], policy["warn_percent"]
    status = "ok"
    if floor is not None and percent < floor:
        status = "fail"
    elif percent < warn:
        status = "warn"
    details.update(policy=policy, percent_covered=percent)
    Path(env["COVERAGE_FILE"]).unlink()
    return outcome(
        f"{percent:.2f}% line coverage on {scope} (warn below {warn}%, floor {floor})",
        status=status,
        rule=f"below_{status}",
        details=details,
        metrics={"coverage": {"status": status, "lines_percent": percent}},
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


def execute(stage: str, workers: int, scratch: Path) -> dict:
    """Dispatch one stage. Only the PowerShell orchestrator selects the pipeline."""
    if stage in {"test", "browser", "coverage"}:
        return suite(stage, workers, scratch)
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
    parser.add_argument("--test-workers", type=int, default=3, choices=range(1, 17))
    args = parser.parse_args()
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
                    result = execute(args.stage, args.test_workers, scratch)
        except Exception as exc:
            # * The protocol needs a structured failure as well as the diagnostic traceback.
            traceback.print_exc()
            result = outcome(f"{type(exc).__name__}: {exc}", status="fail")
        result["name"] = args.stage
        for issue in result["issues"]:
            issue["tool"] = args.stage
        print(result["note"])
    args.result.parent.mkdir(parents=True, exist_ok=True)
    args.result.write_text(json.dumps(result, allow_nan=False), encoding="utf-8")
    return int(result.get("status") == "fail")


if __name__ == "__main__":
    sys.exit(main())
