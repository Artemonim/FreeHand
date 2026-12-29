"""Local CI contracts: entry point, cache/trust, report, logs, cleanup, limits, timeout, coverage, security."""

from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import time
from contextlib import ExitStack
from types import SimpleNamespace

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version
from waiting import wait_until


ROOT = Path(__file__).resolve().parents[1]
PWSH = shutil.which("pwsh")
GIT = shutil.which("git")
NODE = shutil.which("node")
REAL_UV = shutil.which("uv")
WINDOWS = os.name == "nt"

STAGES = [
    "self-check",
    "fmt",
    "lint",
    "line-limits",
    "compile",
    "runtime-stdlib",
    "desktop",
    "test",
    "coverage",
    "browser",
    "security",
    "build",
    "launch",
    "archive",
    "e2e",
    "workspace-policy",
    "target-size",
]
FAST_ACTIVE = [
    "self-check",
    "fmt",
    "lint",
    "line-limits",
    "compile",
    "runtime-stdlib",
    "desktop",
    "test",
]
FAST_SKIPPED = [
    "coverage",
    "browser",
    "security",
    "build",
    "launch",
    "archive",
    "e2e",
    "workspace-policy",
    "target-size",
]
NPM_ENV_LOG_WHITELIST = {
    "NPM_CONFIG_INCLUDE",
    "NPM_CONFIG_OFFLINE",
    "NPM_CONFIG_PRODUCTION",
    "NODE_ENV",
}
HEARTBEAT_PATTERN = re.compile(
    r"\[heartbeat\] self-check alive t\+\d{2}:\d{2}:\d{2} last-out=\d+s pid=(\d+) "
)
LEAK_SENTINEL = "ciTestTokenSentinel9f3a2b7c"
LEAK_FRAGMENTS = (
    LEAK_SENTINEL,
    "secretpass",
    "tok123",
    "tok456",
    "k789",
    "sig0",
    "abcdef1234567890",
)
# * Minimal advisory shape measured from pip-audit 2.10.1, not a vulnerability claim.
PILLOW_AUDIT_ADVISORY = {
    "id": "CVE-2026-137940",
    "fix_versions": [],
    "aliases": ["GHSA-rr9w-vmjp-9cg9"],
}
PILLOW_AUDIT_NOW = datetime(2026, 12, 22, 16, 36, tzinfo=timezone.utc)
PILLOW_AUDIT_DEADLINE = datetime(2026, 12, 29, 16, 36, tzinfo=timezone.utc)


def _csharp_compiler():
    system = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    for framework in ("Framework64", "Framework"):
        candidate = system / "Microsoft.NET" / framework / "v4.0.30319" / "csc.exe"
        if candidate.is_file():
            return candidate
    return None


def _missing_ci_prereqs() -> list[str]:
    missing = []
    if not PWSH:
        missing.append("pwsh")
    if not GIT:
        missing.append("git")
    if not NODE:
        missing.append("node")
    if not REAL_UV:
        missing.append("uv")
    for name in (
        "ruff",
        "coverage",
        "pip-audit",
        "pyflakes",
        "pytest",
        "pytest-xdist",
        "packaging",
    ):
        try:
            importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            missing.append(name)
    if WINDOWS and _csharp_compiler() is None:
        missing.append("csc")
    return missing


CI_MISSING = _missing_ci_prereqs()
requires_pwsh = pytest.mark.skipif(not PWSH, reason="PowerShell 7 is not available")
requires_git = pytest.mark.skipif(not GIT, reason="git is not available")
requires_ci = pytest.mark.skipif(
    bool(CI_MISSING),
    reason="local CI prerequisites unavailable: " + ", ".join(CI_MISSING),
)
requires_windows_ci = pytest.mark.skipif(
    bool(CI_MISSING) or not WINDOWS,
    reason="Windows Bash cache identity requires Windows local CI prerequisites",
)

CIQ_SHIM = '''"""Run the real CI command without contacting the machine queue."""
import argparse
import os
import subprocess
import sys

parser = argparse.ArgumentParser(allow_abbrev=False)
parser.add_argument("command", choices=["exec"])
parser.add_argument("--project", required=True)
parser.add_argument("--root", required=True)
parser.add_argument("--label", required=True)
args = sys.argv[1:]
if "--" not in args:
    parser.error("missing command separator")
separator = args.index("--")
parser.parse_args(args[:separator])
child = args[separator + 1:]
if not child:
    parser.error("missing child command")
if log := os.environ.get("FAKE_CIQ_LOG"):
    import json
    from pathlib import Path

    with Path(log).open("a", encoding="utf-8") as stream:
        print(json.dumps(args), file=stream)
if code := os.environ.get("FAKE_CIQ_EXIT"):
    sys.exit(int(code))
os.environ["CI_QUEUE_WAIT_MS"] = os.environ.get("FAKE_CIQ_WAIT_MS", "0")
# * A windowless child needs explicit handles for the launcher's separate output pipes.
result = subprocess.run(
    child,
    stdin=subprocess.DEVNULL,
    stdout=sys.stdout,
    stderr=sys.stderr,
    creationflags=subprocess.CREATE_NO_WINDOW,
)
sys.exit(result.returncode)
'''


STAGE_HANDLE_HELPER = r"""import ctypes
import os
import sys
import time
from pathlib import Path

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.CreateFileW.restype = ctypes.c_void_p
k32.CreateFileW.argtypes = [
    ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
    ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
]
k32.CloseHandle.argtypes = [ctypes.c_void_p]
INVALID = ctypes.c_void_p(-1).value
out_path, mode, ready_str, stop_str = sys.argv[1:5]
ready = Path(ready_str)
stop = Path(stop_str)
# * Share 6 (Write|Delete, no Read) denies every GENERIC_READ open while letting live writer handles finish.
# * Share 7 (Read|Write|Delete) models a descendant still holding an inherited/shared write handle on .out.
share = 7 if mode == "shared" else 6
handle = None
deadline = time.monotonic() + 15
while time.monotonic() < deadline:
    candidate = k32.CreateFileW(out_path, 0x40000000, share, None, 3, 0x80, None)
    if candidate not in (None, INVALID):
        handle = candidate
        break
    time.sleep(0.01)
try:
    tmp_ready = ready.with_suffix(".tmp")
    tmp_ready.write_text(f"{os.getpid()}:{1 if handle is not None else 0}", encoding="utf-8")
    os.replace(tmp_ready, ready)
    if handle is not None:
        stop_deadline = time.monotonic() + 120
        while time.monotonic() < stop_deadline and not stop.exists():
            time.sleep(0.02)
finally:
    if handle is not None:
        k32.CloseHandle(handle)
"""


STAGE_HANDLE_SHIM = r"""STAGE_HANDLE_HELPER = __STAGE_HANDLE_HELPER_SOURCE__


def start_stage_helper(control, label, out_path, mode):
    import subprocess

    control.mkdir(parents=True, exist_ok=True)
    ready = control / ("ready-" + label + ".json")
    pending = ready.with_suffix(".pending")
    stop = control / ("stop-" + label)
    for path in (ready, pending, stop):
        path.unlink(missing_ok=True)
    signal = ready if mode == "shared" else pending
    # * No pipe inheritance: helper holds only its own .out handle and never blocks uv.exe pipes.
    subprocess.Popen(
        [sys.executable, "-c", STAGE_HANDLE_HELPER, str(out_path), mode, str(signal), str(stop)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        close_fds=True,
    )
    if mode == "deny_read":
        # * Only the launcher that owns this stdout can release it before checking the lock.
        request = Path(os.environ["FAKE_UV_DENY_REQUEST"])
        request.write_text(str(ready), encoding="utf-8")
    return ready
""".replace("__STAGE_HANDLE_HELPER_SOURCE__", repr(STAGE_HANDLE_HELPER))


UV_SHIM = '''"""Boundary uv shim: runs real production build.py and stubs only external tool responses."""
import json
import os
from pathlib import Path
import sys


# * Each probe starts a fresh interpreter. Keep build and subprocess imports off the version, lock and sync paths.
def run_tool(argv):
    import subprocess

    # * A windowless Windows child needs explicit handles for the caller's protocol streams.
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(argv, stdout=sys.stdout, stderr=sys.stderr, creationflags=flags).returncode


def log(argv):
    path = os.environ.get("FAKE_UV_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as stream:
            print(json.dumps(argv), file=stream)
    env_path = os.environ.get("FAKE_UV_ENV_LOG")
    if env_path:
        # * Whitelist safe execution context fields only; never dump arbitrary environment secrets.
        record = {
            "argv": argv,
            "uv_project_environment": os.environ.get("UV_PROJECT_ENVIRONMENT"),
            "freehand_home": os.environ.get("FREEHAND_HOME"),
        }
        with open(env_path, "a", encoding="utf-8") as stream:
            print(json.dumps(record), file=stream)


def tool(name):
    suffix = ".exe" if os.name == "nt" else ""
    sibling = Path(sys.executable).parent / (name + suffix)
    if sibling.is_file():
        return str(sibling)
    import shutil

    found = shutil.which(name)
    if found:
        return found
    raise SystemExit("fake uv: missing tool " + name)


def junit_path(args):
    for index, item in enumerate(args):
        if item.startswith("--junitxml="):
            return Path(item.split("=", 1)[1])
        if item == "--junitxml" and index + 1 < len(args):
            return Path(args[index + 1])
    raise SystemExit("fake uv: pytest without --junitxml")


def run_pytest(args):
    path = junit_path(args)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '<?xml version="1.0"?><testsuites><testsuite tests="1" failures="0" '
        'errors="0" skipped="0"/></testsuites>',
        encoding="utf-8",
    )
    print("1 passed in 0.01s")
    return 0


def run_coverage(args):
    if not args:
        raise SystemExit("fake uv: coverage without subcommand")
    command = args[0]
    if command == "run":
        coverage_file = os.environ.get("COVERAGE_FILE")
        if coverage_file:
            Path(coverage_file).parent.mkdir(parents=True, exist_ok=True)
            Path(coverage_file).write_text("fake coverage data", encoding="utf-8")
        return run_pytest(args)
    if command in ("combine", "report"):
        return 0
    if command == "json":
        output = None
        for index, item in enumerate(args):
            if item == "-o" and index + 1 < len(args):
                output = args[index + 1]
            elif item.startswith("-o") and len(item) > 2:
                output = item[2:]
        if output is None:
            raise SystemExit("fake uv: coverage json without -o")
        percent = float(os.environ.get("FAKE_UV_COVERAGE_PERCENT", "80"))
        statements = int(os.environ.get("FAKE_UV_COVERAGE_STATEMENTS", "100"))
        payload = {"totals": {"percent_covered": percent, "num_statements": statements}}
        Path(output).parent.mkdir(parents=True, exist_ok=True)
        Path(output).write_text(json.dumps(payload), encoding="utf-8")
        return 0
    raise SystemExit("fake uv: unsupported coverage command " + command)


__STAGE_HANDLE_SHIM__


def run_stage_handle_hook(build_args, kind):
    import time

    result_path = Path(build_args[build_args.index("--result") + 1])
    out_path = result_path.resolve().with_suffix(".out")
    label = os.environ["FAKE_UV_HANDLE_STAGE"]
    control = Path(os.environ["FAKE_UV_HANDLE_DIR"])

    rc = 0
    if kind in ("shared_ok", "deny_ok"):
        rc = run_build(build_args)
    elif kind == "deny_missing":
        print("stage output before failing without result", flush=True)
    else:
        raise SystemExit("unknown FAKE_UV_HANDLE_KIND " + kind)

    mode = "shared" if kind == "shared_ok" else "deny_read"
    ready = start_stage_helper(control, label, out_path, mode)
    if mode == "deny_read":
        return 7 if kind == "deny_missing" else rc

    deadline = time.monotonic() + 15
    text = ""
    while time.monotonic() < deadline:
        if ready.is_file():
            try:
                text = ready.read_text(encoding="utf-8")
            except OSError:
                text = ""
            if ":" in text:
                break
        time.sleep(0.02)
    pid, _, acquired = text.partition(":")
    if not pid.isdigit() or acquired != "1":
        raise SystemExit("handle helper failed to open " + str(out_path) + ": " + repr(text))
    print(os.environ["FAKE_UV_HANDLE_MARKER"], flush=True)
    return rc


def run_build(args):
    from datetime import datetime
    import runpy
    import traceback

    script = Path(args[0]).resolve()
    clock = os.environ.get("FAKE_UV_BUILD_CLOCK")
    saved_argv = sys.argv[:]
    saved_env = os.environ.copy()
    saved_cwd = os.getcwd()
    saved_path = sys.path[:]
    # * Each fixture repository supplies its own build dependencies.
    local_modules = ("inputs", "windows_headless", "duration_plugin", "coverage_plugin")
    saved_modules = {name: sys.modules[name] for name in local_modules if name in sys.modules}
    try:
        sys.argv = list(args)
        sys.path.insert(0, str(script.parent))
        for name in local_modules:
            sys.modules.pop(name, None)
        namespace = runpy.run_path(str(script))
        main = namespace.get("main")
        if not callable(main):
            return 0
        if clock:
            def fixed_now():
                return datetime.fromisoformat(clock)

            main.__globals__["utc_now"] = fixed_now
        return int(main() or 0)
    except SystemExit as exc:
        if isinstance(exc.code, int):
            return int(exc.code)
        return 0 if exc.code is None else 1
    except Exception:
        traceback.print_exc()
        return 1
    finally:
        sys.argv[:] = saved_argv
        os.environ.clear()
        os.environ.update(saved_env)
        os.chdir(saved_cwd)
        sys.path[:] = saved_path
        for name in local_modules:
            sys.modules.pop(name, None)
        sys.modules.update(saved_modules)


def run_pip_audit(args):
    mode = os.environ.get("FAKE_UV_PIP_AUDIT_MODE", "ok")
    if mode == "network":
        print("pip-audit: network failure", file=sys.stderr)
        return 1
    requirement = None
    for index, item in enumerate(args):
        if item == "--requirement" and index + 1 < len(args):
            requirement = args[index + 1]
    if requirement is None:
        raise SystemExit("fake uv: pip-audit without --requirement")
    text = Path(requirement).read_text(encoding="utf-8")
    capture = os.environ.get("FAKE_UV_AUDIT_REQUIREMENTS")
    if capture:
        Path(capture).write_text(text, encoding="utf-8")
    report = os.environ.get("FAKE_UV_PIP_AUDIT_REPORT")
    if report:
        sys.stdout.write(Path(report).read_text(encoding="utf-8"))
        return int(os.environ.get("FAKE_UV_PIP_AUDIT_EXIT", "0"))
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
    dependencies = []
    for line in text.splitlines():
        if not line.strip():
            continue
        req = Requirement(line)
        if req.marker is not None and not req.marker.evaluate():
            continue
        (pin,) = req.specifier
        dependencies.append(
            {"name": canonicalize_name(req.name), "version": pin.version, "vulns": []}
        )
    if mode == "skip":
        dependencies[0]["skip_reason"] = "network unavailable"
    if mode == "drop":
        dependencies = dependencies[:-1]
    print(json.dumps({"dependencies": dependencies}))
    return 0


def record_processes(pidfile, pids):
    path = Path(pidfile)
    if os.name == "nt":
        sys.path.insert(0, str(Path.cwd() / "tools/ci"))
        from windows_headless import Win32Desktop

        desktop = Win32Desktop()
        pids["created"] = {name: desktop.created(pid) for name, pid in pids.items()}
        if "launcher" in pids:
            inventory = json.loads(path.read_text(encoding="utf-8"))
            pids["inventory"] = inventory["inventory"]
            pids["created"]["inventory"] = inventory["created"]["inventory"]
    path.write_text(json.dumps(pids), encoding="utf-8")


def main():
    launcher = os.environ.pop("FAKE_UV_LAUNCHER_PID", None)
    pidfile = os.environ.get("FAKE_UV_PIDFILE")
    argv = sys.argv[1:]
    log(argv)
    # * Inventory and the stage use separate uv processes but share the self-check heartbeat label.
    if os.name == "nt" and pidfile and "--inventory" in argv:
        record_processes(pidfile, {"inventory": int(launcher)})
    stage = None
    if "--stage" in argv:
        position = argv.index("--stage")
        if position + 1 < len(argv):
            stage = argv[position + 1]
    leak = os.environ.get("FAKE_UV_LEAK_STAGE")
    if leak and stage == leak:
        print("benign-redaction-marker")
        print("env-token=" + os.environ.get("CI_TEST_TOKEN", ""))
        print(
            "registry https://user:secretpass@registry.invalid/x"
            "?access_token=tok123&token=tok456&key=k789&signature=sig0"
        )
        print("Authorization: Bearer abcdef1234567890", file=sys.stderr)
        return 1
    hang = os.environ.get("FAKE_UV_HANG_STAGE")
    if hang and stage == hang:
        import subprocess

        seconds = os.environ.get("FAKE_UV_HANG_SEC", "120")
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(" + seconds + ")"],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if pidfile:
            pids = {"shim": os.getpid(), "child": child.pid}
            if os.name == "nt":
                pids["launcher"] = int(launcher)
            record_processes(pidfile, pids)
        child.wait()
    snapshot = os.environ.get("FAKE_UV_REPORT_SNAPSHOT")
    if snapshot and "--stage" in argv:
        report = Path.cwd() / ".ci_cache" / "report.json"
        if report.is_file():
            Path(snapshot).write_text(
                report.read_text(encoding="utf-8"), encoding="utf-8"
            )
    if argv == ["--version"]:
        print("uv 0.13.5")
        return 0
    if argv[:1] == ["export"]:
        real_uv = os.environ.get("FAKE_REAL_UV")
        if not real_uv:
            raise SystemExit("fake uv: FAKE_REAL_UV is not set")
        return run_tool([real_uv, *argv])
    if argv[:1] == ["build"]:
        mode = os.environ.get("FAKE_UV_BUILD_MODE", "ok")
        out_dir = None
        for index, item in enumerate(argv):
            if item == "--out-dir" and index + 1 < len(argv):
                out_dir = argv[index + 1]
            elif item.startswith("--out-dir="):
                out_dir = item.split("=", 1)[1]
        if out_dir is None:
            raise SystemExit("fake uv: build without --out-dir")
        target = Path(out_dir)
        target.mkdir(parents=True, exist_ok=True)
        if mode == "ok":
            (target / "fake_pkg-1.0.0-py3-none-any.whl").write_bytes(b"wheel")
            (target / "fake_pkg-1.0.0.tar.gz").write_bytes(b"sdist")
        elif mode == "empty":
            (target / "fake_pkg-1.0.0-py3-none-any.whl").write_bytes(b"")
            (target / "fake_pkg-1.0.0.tar.gz").write_bytes(b"")
        elif mode != "missing":
            raise SystemExit("fake uv: unknown build mode " + mode)
        return 0
    if argv[:2] == ["lock", "--check"]:
        return 0
    # * Only --check validates drift; a mutating sync leaves a marker for the stale-environment test.
    if argv[:1] == ["sync"]:
        if "--check" not in argv:
            marker = os.environ.get("FAKE_UV_SYNC_WRITE_MARKER")
            if marker:
                Path(marker).write_text("sync without --check", encoding="utf-8")
            return 0
        if os.environ.get("FAKE_UV_SYNC_CHECK_STALE") == "1":
            print("fake uv: environment is out of sync", file=sys.stderr)
            return 1
        return 0
    if argv == ["run", "--no-sync", "python", "-I", "-S", ".github/scripts/check_runtime.py"]:
        return 0
    if argv[:3] == ["run", "--no-sync", "python"]:
        rest = argv[3:]
        if rest[:2] == ["-u", "tools/ci/build.py"]:
            kind = os.environ.get("FAKE_UV_HANDLE_KIND")
            handle_stage = os.environ.get("FAKE_UV_HANDLE_STAGE")
            if kind and handle_stage and "--stage" in rest:
                if rest[rest.index("--stage") + 1] == handle_stage:
                    return run_stage_handle_hook(rest[1:], kind)
            return run_build(rest[1:])
        if rest[:2] in (["-m", "py_compile"], ["-m", "compileall"]):
            return run_tool([sys.executable, *rest])
        if rest[:1] in (
            ["../.github/scripts/npm_audit.py"],
            [".github/scripts/ci.py"],
            ["-c"],
        ):
            return run_tool([sys.executable, *rest])
        raise SystemExit("fake uv: unsupported python run " + json.dumps(rest))
    if argv[:3] == ["run", "--no-sync", "pyflakes"]:
        return run_tool([tool("pyflakes"), *argv[3:]])
    if argv[:3] == ["run", "--no-sync", "ruff"]:
        return run_tool([tool("ruff"), *argv[3:]])
    if argv[:3] == ["run", "--no-sync", "pytest"]:
        return run_pytest(argv[3:])
    if argv[:3] == ["run", "--no-sync", "coverage"]:
        return run_coverage(argv[3:])
    if argv[:3] == ["run", "--no-sync", "pip-audit"]:
        return run_pip_audit(argv[3:])
    if argv[:3] == ["run", "--no-sync", "freehand"]:
        mode = os.environ.get("FAKE_UV_LAUNCH_MODE", "ok")
        if mode == "fail":
            print("fake uv: freehand launch failure", file=sys.stderr)
            return 1
        if mode == "empty":
            return 0
        if mode != "ok":
            raise SystemExit("fake uv: unknown launch mode " + mode)
        if argv[3:] == ["--version"]:
            print("freehand 0.0.0")
        elif argv[3:] == ["--help"]:
            print("Usage: freehand [options]")
        else:
            print(
                "fake uv: unsupported freehand arguments " + json.dumps(argv[3:]),
                file=sys.stderr,
            )
            return 97
        return 0
    print("fake uv: unsupported arguments " + json.dumps(argv), file=sys.stderr)
    return 97


if __name__ == "__main__":
    sys.exit(main())
'''.replace("__STAGE_HANDLE_SHIM__", STAGE_HANDLE_SHIM)

NPM_SHIM = '''"""Boundary npm shim for local CI contract tests."""
import os
import sys

SAFE_ENV_KEYS = {
    "NPM_CONFIG_INCLUDE",
    "NPM_CONFIG_OFFLINE",
    "NPM_CONFIG_PRODUCTION",
    "NODE_ENV",
}
PACKAGES = (
    "app-builder-lib",
    "electron",
    "electron-builder",
    "electron-updater",
    "semver",
)


def log(args):
    path = os.environ.get("FAKE_NPM_LOG")
    env_path = os.environ.get("FAKE_NPM_ENV_LOG")
    if not path and not env_path:
        return
    import json

    if path:
        with open(path, "a", encoding="utf-8") as stream:
            print(json.dumps(args), file=stream)
    if env_path:
        record = {
            "args": args,
            "env": {
                key: value
                for key, value in os.environ.items()
                if key.upper() in SAFE_ENV_KEYS
            },
        }
        with open(env_path, "a", encoding="utf-8") as stream:
            print(json.dumps(record), file=stream)


def unsafe_audit_env():
    env = {key.upper(): value for key, value in os.environ.items()}
    return (
        env.get("NPM_CONFIG_OFFLINE", "").strip().lower() == "true"
        or env.get("NODE_ENV", "").strip().lower() == "production"
    )


def install_node_modules():
    import json
    from pathlib import Path
    import shutil

    modules = Path("node_modules")
    if modules.exists():
        shutil.rmtree(modules)
    if os.environ.get("FAKE_NPM_CI_MODE") == "fail":
        print("npm ci: simulated install failure", file=sys.stderr)
        return 1
    modules.mkdir(parents=True)
    packages = {"": {"name": "fixture-desktop"}}
    for name in PACKAGES:
        directory = modules / name
        directory.mkdir(parents=True)
        package = {"name": name, "version": "1.0.0"}
        (directory / "package.json").write_text(
            json.dumps(package, indent=2) + "\\n", encoding="utf-8"
        )
        packages["node_modules/" + name] = package
    payload = {
        "name": "fixture-desktop",
        "lockfileVersion": 3,
        "requires": True,
        "packages": packages,
    }
    (modules / ".package-lock.json").write_text(
        json.dumps(payload, indent=2) + "\\n", encoding="utf-8"
    )
    return 0


def main():
    args = sys.argv[1:]
    log(args)
    if args == ["--version"]:
        print("11.5.2")
        return 0
    if args == ["ci"]:
        return install_node_modules()
    if len(args) >= 2 and args[0] == "run" and args[1] in (
        "test:build-deps",
        "test:updates",
    ):
        print("> " + args[1])
        return 0
    import json

    if args[:2] == ["audit", "--json"]:
        # * Offline and production npm audit runs can return an empty success; model that failure mode.
        if unsafe_audit_env():
            print(json.dumps({"auditReportVersion": 2, "vulnerabilities": {}}))
            return 0
        mode = os.environ.get("FAKE_NPM_MODE", "ok")
        if mode == "netfail":
            print("network down", file=sys.stderr)
            return 1
        if mode == "advisory":
            report = {
                "vulnerabilities": {
                    "tar": {
                        "severity": "high",
                        "via": [
                            {
                                "name": "tar",
                                "severity": "high",
                                "url": "https://github.com/advisories/GHSA-xxxx-yyyy-zzzz",
                            }
                        ],
                    }
                }
            }
            print(json.dumps(report))
            return 1
        print(json.dumps({"auditReportVersion": 2, "vulnerabilities": {}}))
        return 0
    print("fake npm: unsupported arguments " + json.dumps(args), file=sys.stderr)
    return 97


if __name__ == "__main__":
    sys.exit(main())
'''

# * The x64 .NET Framework launcher can duplicate redirected stdout before Main. That extra reader
# * survives closing STD_OUTPUT_HANDLE and blocks the deny-read helper. Only uv needs the x86 launcher.
UV_LAUNCHER_PLATFORM = "/platform:x86"

LAUNCHER_TEMPLATE = """using System;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;

public static class FakeToolLauncher
{
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern IntPtr GetStdHandle(int id);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool CloseHandle(IntPtr handle);

    private static void ConfirmDenyRead(string request)
    {
        string ready = File.ReadAllText(request);
        string pending = Path.ChangeExtension(ready, ".pending");
        // * PowerShell's redirected stdout includes read access, incompatible with the helper's share mode.
        const int StdOutputHandle = -11;
        if (!CloseHandle(GetStdHandle(StdOutputHandle)))
            throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());

        Stopwatch timer = Stopwatch.StartNew();
        while (!File.Exists(pending))
        {
            if (timer.Elapsed.TotalSeconds >= 15) throw new TimeoutException(pending);
            System.Threading.Thread.Sleep(20);
        }
        string result = File.ReadAllText(pending);
        // * The Windows venv redirector has a different PID from the interpreter holding the handle.
        string[] fields = result.Split(':');
        int pid;
        if (fields.Length != 2 || !int.TryParse(fields[0], out pid) || pid <= 0 || fields[1] != "1")
            throw new IOException("Handle helper failed: " + result);
        // * A late acquisition after launcher exit must never satisfy the report-side check.
        File.Move(pending, ready);
    }

    private static string Quote(string value)
    {
        if (value.Length == 0) return "\\"\\"";
        bool simple = true;
        foreach (char c in value)
        {
            if (c == ' ' || c == '\\t' || c == '"') { simple = false; break; }
        }
        if (simple) return value;
        StringBuilder builder = new StringBuilder("\\"");
        int slashes = 0;
        foreach (char c in value)
        {
            if (c == '\\\\') { slashes++; continue; }
            if (c == '"')
            {
                builder.Append('\\\\', slashes * 2 + 1);
                builder.Append('"');
                slashes = 0;
                continue;
            }
            if (slashes > 0) { builder.Append('\\\\', slashes); slashes = 0; }
            builder.Append(c);
        }
        if (slashes > 0) builder.Append('\\\\', slashes * 2);
        builder.Append('"');
        return builder.ToString();
    }

    public static int Main(string[] args)
    {
        ProcessStartInfo info = new ProcessStartInfo();
        info.FileName = __PYTHON__;
        StringBuilder builder = new StringBuilder();
        builder.Append(Quote(__SHIM__));
        foreach (string arg in args)
        {
            builder.Append(' ').Append(Quote(arg));
        }
        info.Arguments = builder.ToString();
        info.UseShellExecute = false;
        info.CreateNoWindow = true;
        info.RedirectStandardOutput = true;
        info.RedirectStandardError = true;
        if (Environment.GetEnvironmentVariable("FAKE_UV_PIDFILE") != null)
        {
            // * A venv redirector can sit between the heartbeat process and the Python shim.
            using (Process launcher = Process.GetCurrentProcess())
                info.EnvironmentVariables["FAKE_UV_LAUNCHER_PID"] = launcher.Id.ToString();
        }
        string control = Environment.GetEnvironmentVariable("FAKE_UV_HANDLE_DIR")
            ?? Environment.GetEnvironmentVariable("CAL_FAKE_HANDLE_DIR");
        string request = null;
        if (control != null)
        {
            // * Nested launchers must never consume another stage's request.
            request = Path.Combine(control, Guid.NewGuid().ToString("N") + ".request");
            info.EnvironmentVariables["FAKE_UV_DENY_REQUEST"] = request;
        }
        using (Process process = Process.Start(info))
        {
            // * Drain both pipes concurrently without decoding or mixing protocol bytes.
            var output = process.StandardOutput.BaseStream.CopyToAsync(Console.OpenStandardOutput());
            var error = process.StandardError.BaseStream.CopyToAsync(Console.OpenStandardError());
            System.Threading.Tasks.Task.WaitAll(output, error);
            process.WaitForExit();
            if (request != null && File.Exists(request))
            {
                try { ConfirmDenyRead(request); }
                catch (Exception ex)
                {
                    Console.Error.WriteLine("Deny-read handshake failed: " + ex.Message);
                    return 98;
                }
            }
            return process.ExitCode;
        }
    }
}
"""

FAKE_PSD1 = """@{
    ModuleVersion = '1.25.0'
    RootModule = 'PSScriptAnalyzer.psm1'
    FunctionsToExport = @('Invoke-ScriptAnalyzer')
}
"""

FAKE_PSM1 = """function Invoke-ScriptAnalyzer {
    [CmdletBinding()]
    param([string]$Path, [string]$Settings, [string[]]$Severity)
    return @()
}
"""


def _launcher_source(python: str, shim: str) -> str:
    return LAUNCHER_TEMPLATE.replace("__PYTHON__", json.dumps(python)).replace(
        "__SHIM__", json.dumps(shim)
    )


@pytest.fixture(scope="module")
def ci_shims(tmp_path_factory):
    directory = tmp_path_factory.mktemp("ci-shims")
    uv_shim = directory / "uv_shim.py"
    uv_shim.write_text(UV_SHIM, encoding="utf-8")
    npm_shim = directory / "npm_shim.py"
    npm_shim.write_text(NPM_SHIM, encoding="utf-8")
    psmodule = directory / "psmodules/PSScriptAnalyzer/1.25.0"
    psmodule.mkdir(parents=True)
    (psmodule / "PSScriptAnalyzer.psd1").write_text(FAKE_PSD1, encoding="utf-8")
    (psmodule / "PSScriptAnalyzer.psm1").write_text(FAKE_PSM1, encoding="utf-8")
    psmodules = directory / "psmodules"
    if WINDOWS:
        ciq_shim = directory / "ciq_shim.py"
        ciq_shim.write_text(CIQ_SHIM, encoding="utf-8")
        compiler = _csharp_compiler()
        assert compiler is not None
        ciq_directory = directory / "ciq-bin"
        ciq_directory.mkdir()
        for tool, shim, out_dir in (
            ("uv", uv_shim, directory),
            ("ciq", ciq_shim, ciq_directory),
        ):
            source = directory / f"{tool}.cs"
            source.write_text(
                _launcher_source(sys.executable, str(shim)), encoding="utf-8"
            )
            result = subprocess.run(
                [
                    str(compiler),
                    "/nologo",
                    "/target:exe",
                    UV_LAUNCHER_PLATFORM if tool == "uv" else "/platform:anycpu",
                    f"/out:{out_dir / (tool + '.exe')}",
                    source.name,
                ],
                cwd=directory,
                env=_clean_env(),
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert result.returncode == 0, result.stdout + result.stderr
        npm = directory / "npm.cmd"
        # * Keep the .cmd file ASCII: cmd expands the interpreter from env and the shim from its folder.
        npm.write_text(
            "@echo off\r\n"
            '"%FAKE_NPM_PYTHON%" "%~dp0npm_shim.py" %*\r\n'
            "exit /b %ERRORLEVEL%\r\n",
            encoding="ascii",
        )
        return {
            "dir": directory,
            "uv": directory / "uv.exe",
            "ciq": ciq_directory / "ciq.exe",
            "npm": npm,
            "psmodules": psmodules,
        }
    uv = directory / "uv"
    uv.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{uv_shim}" "$@"\n', encoding="utf-8"
    )
    uv.chmod(0o755)
    npm = directory / "npm"
    npm.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{npm_shim}" "$@"\n', encoding="utf-8"
    )
    npm.chmod(0o755)
    return {"dir": directory, "uv": uv, "npm": npm, "psmodules": psmodules}


def _clean_env() -> dict[str, str]:
    """Keep checkout overrides and the parent CI lease out of fixture processes."""
    env = os.environ.copy()
    for key in list(env):
        upper = key.upper()
        if upper.startswith(("GIT_CONFIG_", "CI_QUEUE_", "FAKE_CIQ_")) or upper in {
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_INDEX_FILE",
            "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES",
            "GIT_COMMON_DIR",
        }:
            env.pop(key)
    env["CI_QUEUE_TEST_SESSION"] = "1"
    # * Without CI_QUEUE_AUTH_TOKEN_FILE, a real client rejects this endpoint before profile lookup or network I/O.
    env["CI_QUEUE_ENDPOINT"] = "127.0.0.1:1"
    return env


def _copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _default_config() -> dict:
    return {
        "schema_version": 1,
        "line_limit": 120,
        "line_baseline_file": ".ci/line_limits_baseline.json",
        "coverage": {
            "source": "src/freehand",
            "warn_percent": 75.0,
            "fail_percent": None,
        },
    }


def _make_fixture(
    tmp_path: Path,
    *,
    config: dict | None = None,
    baseline: dict | None = None,
    lock: bool = False,
    project_environment: bool = True,
) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    for relative in (
        "ci.ps1",
        "PSScriptAnalyzerSettings.psd1",
        "tools/ci/build.ps1",
        "tools/ci/build.py",
        "tools/ci/coverage_plugin.py",
        "tools/ci/duration_plugin.py",
        "tools/ci/inputs.py",
        "tools/ci/pre_commit_ci_guard.py",
        "tools/ci/windows_headless.py",
        "tools/ci/self_check.ps1",
        ".vscode/settings.json",
        ".github/scripts/ci.py",
        ".github/scripts/npm_audit.py",
    ):
        _copy(ROOT / relative, root / relative)
    if lock:
        for relative in ("pyproject.toml", "uv.lock", "src/freehand/__init__.py"):
            _copy(ROOT / relative, root / relative)
    _write_json(root / ".ci/config.json", config or _default_config())
    _write_json(
        root / ".ci/line_limits_baseline.json",
        baseline or {"schema_version": 1, "limit": 120, "files": {}},
    )
    (root / "src").mkdir(exist_ok=True)
    (root / "tests").mkdir(exist_ok=True)
    desktop = root / "desktop"
    desktop.mkdir()
    _write_json(
        desktop / "package.json",
        {
            "name": "fixture-desktop",
            "private": True,
            "scripts": {
                "test:build-deps": "node -e ''",
                "test:updates": "node -e ''",
            },
        },
    )
    _write_json(
        desktop / "package-lock.json",
        {
            "name": "fixture-desktop",
            "lockfileVersion": 3,
            "packages": {"": {"name": "fixture-desktop"}},
        },
    )
    if project_environment:
        _write_fake_project_environment(root / ".ci_cache/venv313")
    result = subprocess.run(
        [GIT, "init", "-q"], cwd=root, env=_clean_env(), capture_output=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
    return root


def _make_fake_bash(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    return path


def _write_fake_project_environment(directory: Path) -> None:
    python = directory / ("Scripts/python.exe" if WINDOWS else "bin/python")
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text("stub\n", encoding="utf-8")
    if not WINDOWS:
        python.chmod(0o755)


def _set_env(env: dict[str, str], name: str, value: str | None) -> None:
    for key in [key for key in env if key.upper() == name.upper()]:
        env.pop(key)
    if value is not None:
        env[name] = value


def _read_uv_env_log(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def _read_npm_env_log(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def _normalized_env(record: dict) -> dict[str, str]:
    return {key.upper(): value for key, value in record["env"].items()}


def _base_env(shims: dict, bash: Path, **extra: str) -> dict[str, str]:
    env = _clean_env()
    for key in list(env):
        upper = key.upper()
        if upper.startswith("NPM_CONFIG_") or upper == "NODE_ENV":
            env.pop(key)
    path_key = next((key for key in env if key.upper() == "PATH"), "PATH")
    path_entries = [str(shims["dir"])]
    if "ciq" in shims:
        # * Keep uv/npm shims ahead of a ciq directory that may also contain host tool binaries.
        path_entries.append(str(Path(shims["ciq"]).parent))
    path_entries.append(env.get(path_key, ""))
    env[path_key] = os.pathsep.join(path_entries)
    module_key = next(
        (key for key in env if key.upper() == "PSMODULEPATH"), "PSModulePath"
    )
    env[module_key] = str(shims["psmodules"]) + os.pathsep + env.get(module_key, "")
    env["FREEHAND_BASH"] = str(bash)
    _set_env(env, "UV_PROJECT_ENVIRONMENT", None)
    env["UV_OFFLINE"] = "1"
    env["FAKE_REAL_UV"] = REAL_UV or ""
    env["FAKE_NPM_PYTHON"] = sys.executable
    env["PYTHONUTF8"] = "1"
    for key in (
        "FAKE_UV_LOG",
        "FAKE_UV_ENV_LOG",
        "FAKE_UV_HANG_STAGE",
        "FAKE_UV_HANG_SEC",
        "FAKE_UV_PIDFILE",
        "FAKE_UV_LAUNCHER_PID",
        "FAKE_UV_LEAK_STAGE",
        "FAKE_UV_BUILD_MODE",
        "FAKE_UV_LAUNCH_MODE",
        "FAKE_UV_REPORT_SNAPSHOT",
        "FAKE_UV_COVERAGE_PERCENT",
        "FAKE_UV_COVERAGE_STATEMENTS",
        "FAKE_UV_PIP_AUDIT_MODE",
        "FAKE_UV_PIP_AUDIT_REPORT",
        "FAKE_UV_PIP_AUDIT_EXIT",
        "FAKE_UV_AUDIT_REQUIREMENTS",
        "FAKE_UV_BUILD_CLOCK",
        "FAKE_UV_SYNC_CHECK_STALE",
        "FAKE_UV_SYNC_WRITE_MARKER",
        "FAKE_UV_HANDLE_KIND",
        "FAKE_UV_HANDLE_STAGE",
        "FAKE_UV_HANDLE_DIR",
        "FAKE_UV_HANDLE_MARKER",
        "FAKE_NPM_LOG",
        "FAKE_NPM_ENV_LOG",
        "FAKE_NPM_MODE",
        "FAKE_NPM_CI_MODE",
        "FREEHAND_TEST_MSYS2",
        "FREEHAND_TEST_WIN_BASH",
    ):
        env.pop(key, None)
    env.update(extra)
    return env


def _run_ci(root: Path, env: dict[str, str], *args: str, timeout: int = 180):
    return subprocess.run(
        [PWSH, "-NoProfile", "-NonInteractive", "-File", str(root / "ci.ps1"), *args],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _run_build_stage(
    root: Path,
    tmp_path: Path,
    stage: str,
    env: dict[str, str],
    *,
    extra: tuple[str, ...] = (),
    timeout: int = 120,
):
    result_path = tmp_path / f"result-{stage}.json"
    result_path.unlink(missing_ok=True)
    command = [
        sys.executable,
        str(root / "tools/ci/build.py"),
        "--stage",
        stage,
        "--result",
        str(result_path),
        *extra,
    ]
    result = subprocess.run(
        command,
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    data = json.loads(result_path.read_text(encoding="utf-8"))
    return result, data


def _load_report(root: Path) -> dict:
    return json.loads((root / ".ci_cache/report.json").read_text(encoding="utf-8"))


def _stages(report: dict) -> dict[str, dict]:
    return {stage["name"]: stage for stage in report["stages"]}


def _validate_report(report: dict) -> None:
    """Validate the published AE2 v1 report shape and stage coverage."""
    assert report["schema_version"] == 1
    started = _parse_utc(report["started_at_utc"])
    finished = _parse_utc(report["finished_at_utc"])
    assert finished >= started
    assert type(report["duration_ms"]) is int and report["duration_ms"] >= 0
    assert report["status"] in ("ok", "warn", "fail")
    assert report["profile"] in ("Full", "Fast")
    ci = report["ci"]
    assert isinstance(ci, dict)
    assert ci["passed"] is (report["status"] != "fail")
    assert isinstance(ci["flags"], dict)
    assert ci["head"] is None or isinstance(ci["head"], str)
    assert isinstance(ci["dirty"], bool)
    assert [stage["name"] for stage in report["stages"]] == STAGES
    for stage in report["stages"]:
        assert stage["status"] in ("ok", "warn", "fail", "cached", "skip")
        assert isinstance(stage["note"], str) and stage["note"].strip()
        assert type(stage["duration_ms"]) is int and stage["duration_ms"] >= 0
        assert isinstance(stage.get("details", {}), dict)
    issues = report["issues"]
    assert isinstance(issues, list)
    for issue in issues:
        assert isinstance(issue["language"], str) and issue["language"]
        assert isinstance(issue["tool"], str) and issue["tool"]
        assert isinstance(issue["rule"], str) and issue["rule"]
        assert type(issue["count"]) is int and issue["count"] >= 1
        if "message" in issue:
            assert isinstance(issue["message"], str)
    assert isinstance(report["metrics"], dict)
    if "coverage" in report["metrics"]:
        metric = report["metrics"]["coverage"]
        assert metric["status"] in ("ok", "warn", "fail")
        assert type(metric["lines_percent"]) in (int, float)
        assert 0 <= metric["lines_percent"] <= 100


def _parse_utc(value: str) -> datetime:
    """Normalize PowerShell round-trip UTC text to microsecond precision."""
    text = value[:-1] if value.endswith("Z") else value
    if "." in text:
        head, fraction = text.split(".", 1)
        text = head + "." + fraction[:6]
    return datetime.fromisoformat(text + "+00:00")


def _uv_stage_count(log_path: Path, stage: str) -> int:
    if not log_path.is_file():
        return 0
    count = 0
    for line in log_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        argv = json.loads(line)
        if "--stage" in argv:
            position = argv.index("--stage")
            if position + 1 < len(argv) and argv[position + 1] == stage:
                count += 1
    return count


def _npm_audit_count(log_path: Path) -> int:
    if not log_path.is_file():
        return 0
    count = 0
    for line in log_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        if json.loads(line)[:2] == ["audit", "--json"]:
            count += 1
    return count


def _npm_ci_count(log_path: Path) -> int:
    if not log_path.is_file():
        return 0
    count = 0
    for line in log_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        if json.loads(line) == ["ci"]:
            count += 1
    return count


def _process_alive(pid: int, created: int | None) -> bool:
    if WINDOWS:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        open_process.restype = ctypes.c_void_p
        wait = kernel32.WaitForSingleObject
        wait.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        wait.restype = ctypes.c_uint32
        close = kernel32.CloseHandle
        close.argtypes = [ctypes.c_void_p]
        # * Add PROCESS_QUERY_LIMITED_INFORMATION to SYNCHRONIZE only for recorded lifetimes.
        access = 0x00100000 | (0x1000 if created is not None else 0)
        handle = open_process(access, 0, int(pid))
        if not handle:
            error = ctypes.get_last_error()
            # * ERROR_INVALID_PARAMETER means this PID no longer exists.
            if error == 87:
                return False
            raise ctypes.WinError(error)
        try:
            # * Windows can recycle the PID before CI finishes. Query and wait on the same handle.
            if created is not None:
                get_times = kernel32.GetProcessTimes
                timestamp = ctypes.POINTER(ctypes.c_uint64)
                get_times.argtypes = [ctypes.c_void_p] + [timestamp] * 4
                times = [ctypes.c_uint64() for _ in range(4)]
                if not get_times(handle, *(ctypes.byref(value) for value in times)):
                    raise ctypes.WinError(ctypes.get_last_error())
                if times[0].value != created:
                    return False
            result = wait(handle, 0)
            if result == 0xFFFFFFFF:
                raise ctypes.WinError(ctypes.get_last_error())
            return result != 0
        finally:
            close(handle)
    stat = Path(f"/proc/{pid}/stat")
    try:
        fields = stat.read_text(encoding="utf-8").split()
        if len(fields) > 2 and fields[2] == "Z":
            return False
    except OSError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_process_gone(pid: int, created: int | None, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _process_alive(pid, created):
            return
        time.sleep(0.05)
    assert not _process_alive(pid, created), f"process {pid} survived stage timeout"


def _wait_stage_processes(pids: dict, heartbeat_pids: set[int] | None = None) -> None:
    if WINDOWS:
        # * Keep lifetimes separate even if Windows recycles the inventory PID for the stage.
        for name in ("shim", "child", "launcher", "inventory"):
            pid = pids[name]
            created = pids["created"][name]
            assert type(pid) is int and pid > 0, (name, pid)
            assert type(created) is int and created > 0, (name, pid, created)
            _wait_process_gone(pid, created)
        if heartbeat_pids is not None:
            assert pids["launcher"] in heartbeat_pids
            assert heartbeat_pids <= {pids["inventory"], pids["launcher"]}
        return
    for name in ("shim", "child"):
        _wait_process_gone(pids[name], None)
    for pid in heartbeat_pids or ():
        _wait_process_gone(pid, None)


def _applicable_pins(path: Path) -> set[tuple[str, Version]]:
    pins = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        requirement = Requirement(line)
        if requirement.marker is not None and not requirement.marker.evaluate():
            continue
        (pin,) = requirement.specifier
        assert pin.operator == "==", line
        pins.add((canonicalize_name(requirement.name), Version(pin.version)))
    return pins


def _export_locked_requirements(root: Path, env: dict[str, str], output: Path) -> None:
    result = subprocess.run(
        [
            REAL_UV,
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
            str(output),
        ],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def _write_pillow_audit_report(
    path: Path, requirements: Path, *, fix_versions: list[str] | None = None
) -> None:
    pins = sorted(_applicable_pins(requirements), key=lambda pin: (pin[0], str(pin[1])))
    dependencies = [
        {"name": name, "version": str(version), "vulns": []} for name, version in pins
    ]
    pillow = [item for item in dependencies if item["name"] == "pillow"]
    assert len(pillow) == 1
    assert pillow[0]["version"] == "13.0.0"
    advisory = copy.deepcopy(PILLOW_AUDIT_ADVISORY)
    if fix_versions is not None:
        advisory["fix_versions"] = list(fix_versions)
    pillow[0]["vulns"] = [advisory]
    payload = {"dependencies": dependencies, "fixes": []}
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")


def _pillow_security_env(
    root: Path,
    tmp_path: Path,
    ci_shims: dict,
    moment: datetime,
    *,
    fix_versions: list[str] | None = None,
) -> tuple[dict[str, str], Path, Path, Path]:
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    uv_log = tmp_path / "uv-log.jsonl"
    captured = tmp_path / "audited-requirements.txt"
    oracle = tmp_path / "oracle-requirements.txt"
    env = _base_env(
        ci_shims,
        bash,
        FAKE_UV_LOG=str(uv_log),
        FAKE_UV_AUDIT_REQUIREMENTS=str(captured),
    )
    _export_locked_requirements(root, env, oracle)
    audit_report = tmp_path / "pip-audit-report.json"
    _write_pillow_audit_report(audit_report, oracle, fix_versions=fix_versions)
    env.update(
        FAKE_UV_PIP_AUDIT_REPORT=str(audit_report),
        FAKE_UV_PIP_AUDIT_EXIT="1",
        FAKE_UV_BUILD_CLOCK=moment.isoformat(),
    )
    return env, uv_log, captured, oracle


def _uv_pip_audit_calls(path: Path) -> list[list[str]]:
    if not path.is_file():
        return []
    calls = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        argv = json.loads(line)
        if argv[:3] == ["run", "--no-sync", "pip-audit"]:
            calls.append(argv)
    return calls


def _approved_pillow_unit_report() -> dict:
    return {
        "dependencies": [
            {
                "name": "pillow",
                "version": "13.0.0",
                "vulns": [copy.deepcopy(PILLOW_AUDIT_ADVISORY)],
            },
            {"name": "example", "version": "1.0", "vulns": []},
        ],
        "fixes": [],
    }


def _approved_pillow_unit_pins() -> set[tuple[str, Version]]:
    return {("pillow", Version("13.0.0")), ("example", Version("1.0"))}


@pytest.fixture
def ci_build_module(monkeypatch):
    tools = ROOT / "tools" / "ci"
    monkeypatch.syspath_prepend(str(tools))
    for name in ("inputs", "windows_headless"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    name = "_freehand_local_ci_build_under_test"
    spec = importlib.util.spec_from_file_location(name, tools / "build.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


@requires_pwsh
def test_ci_help_flags_exit_zero_without_running_stages(tmp_path):
    script = tmp_path / "ci.ps1"
    _copy(ROOT / "ci.ps1", script)
    env = _clean_env()
    _set_env(env, "UV_PROJECT_ENVIRONMENT", None)
    for flag in ("-Help", "-h", "-?"):
        result = subprocess.run(
            [PWSH, "-NoProfile", "-NonInteractive", "-File", str(script), flag],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        for option in (
            "-Fast",
            "-SkipLaunch",
            "-SkipBrowser",
            "-SkipCoverage",
            "-SkipSecurity",
            "-SkipBuild",
            "-NoCache",
            "-ForceAll",
            "-Clean",
            "-TestWorkers",
            "-HeartbeatSec",
            "-StageTimeoutSec",
            "-Help",
        ):
            assert option in result.stdout
        for token in (
            "UV_PROJECT_ENVIRONMENT",
            ".ci_cache/venv313",
            "uv sync --locked --extra dev --group ci --python 3.13",
        ):
            assert token in result.stdout, (flag, token)
        assert not (tmp_path / ".ci_cache").exists()
        assert not (tmp_path / ".enforcer").exists()


@requires_ci
def test_ci_uses_existing_cached_environment_when_project_environment_unset(
    tmp_path, ci_shims
):
    """The wrapper selects .ci_cache/venv313 when UV_PROJECT_ENVIRONMENT is absent."""
    root = _make_fixture(tmp_path)
    cached = root / ".ci_cache/venv313"
    _write_fake_project_environment(cached)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    uv_env_log = tmp_path / "uv-env-log.jsonl"
    env = _base_env(ci_shims, bash, FAKE_UV_ENV_LOG=str(uv_env_log))
    _set_env(env, "UV_PROJECT_ENVIRONMENT", None)
    result = _run_ci(root, env, "-Fast", "-SkipLaunch")
    assert result.returncode == 0, result.stdout + result.stderr
    records = _read_uv_env_log(uv_env_log)
    assert records
    expected = cached.resolve()
    for record in records:
        actual = record["uv_project_environment"]
        assert actual, record
        assert Path(actual).resolve() == expected, record


@requires_ci
def test_ci_preserves_explicit_project_environment_over_cached_default(
    tmp_path, ci_shims
):
    """An explicit UV_PROJECT_ENVIRONMENT wins even when .ci_cache/venv313 exists."""
    root = _make_fixture(tmp_path)
    cached = root / ".ci_cache/venv313"
    _write_fake_project_environment(cached)
    explicit = tmp_path / "explicit-venv"
    _write_fake_project_environment(explicit)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    uv_env_log = tmp_path / "uv-env-log.jsonl"
    env = _base_env(ci_shims, bash, FAKE_UV_ENV_LOG=str(uv_env_log))
    _set_env(env, "UV_PROJECT_ENVIRONMENT", str(explicit))
    result = _run_ci(root, env, "-Fast", "-SkipLaunch")
    assert result.returncode == 0, result.stdout + result.stderr
    records = _read_uv_env_log(uv_env_log)
    assert records
    expected = explicit.resolve()
    cached_path = cached.resolve()
    for record in records:
        actual = record["uv_project_environment"]
        assert actual, record
        assert Path(actual).resolve() == expected, record
        assert Path(actual).resolve() != cached_path, record


@requires_ci
def test_ci_missing_environment_fails_before_stages_with_setup_instructions(
    tmp_path, ci_shims
):
    root = _make_fixture(tmp_path, project_environment=False)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    uv_log = tmp_path / "uv-log.jsonl"
    uv_env_log = tmp_path / "uv-env-log.jsonl"
    env = _base_env(
        ci_shims,
        bash,
        FAKE_UV_LOG=str(uv_log),
        FAKE_UV_ENV_LOG=str(uv_env_log),
    )
    _set_env(env, "UV_PROJECT_ENVIRONMENT", None)
    result = _run_ci(root, env, "-Fast", "-SkipLaunch")
    assert result.returncode == 1, result.stdout + result.stderr
    for token in (
        "UV_PROJECT_ENVIRONMENT",
        ".ci_cache/venv313",
        "uv sync --locked --extra dev --group ci --python 3.13",
    ):
        assert token in result.stderr, (token, result.stderr)
    assert not (root / ".ci_cache").exists()
    assert not (root / ".enforcer").exists()
    assert _read_uv_env_log(uv_env_log) == []
    assert not uv_log.exists() or uv_log.read_text(encoding="utf-8") == ""


@requires_pwsh
def test_ci_rejects_invalid_duplicate_positional_and_harness_arguments(tmp_path):
    script = tmp_path / "ci.ps1"
    _copy(ROOT / "ci.ps1", script)
    cases = [
        ["-Unknown"],
        ["positional"],
        ["-Fast", "-Fast"],
        ["-TestWorkers"],
        ["-TestWorkers", "-1"],
        ["-TestWorkers", "abc"],
        ["-TestWorkers", "65"],
        ["-HeartbeatSec", "0"],
        ["-StageTimeoutSec", "-1"],
        ["-Action", "status"],
        ["-DryRun"],
        ["-NoRestart"],
        ["-Force"],
    ]
    for args in cases:
        result = subprocess.run(
            [PWSH, "-NoProfile", "-NonInteractive", "-File", str(script), *args],
            cwd=tmp_path,
            env=_clean_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        assert result.returncode == 2, (args, result.stdout, result.stderr)
        assert not (tmp_path / ".ci_cache").exists(), args
        assert not (tmp_path / ".enforcer").exists(), args


@requires_git
def test_line_limits_baseline_allows_moves_and_deletions_but_not_duplicates(tmp_path):
    long_line = "value = '" + "x" * 130 + "'"
    digest = hashlib.sha256(long_line.encode("utf-8")).hexdigest()
    baseline = {
        "schema_version": 1,
        "limit": 120,
        "files": {"pkg/sample.py": {digest: 1}},
    }
    root = _make_fixture(tmp_path, baseline=baseline)
    sample = root / "pkg/sample.py"
    sample.parent.mkdir(parents=True, exist_ok=True)
    baseline_path = root / ".ci/line_limits_baseline.json"
    baseline_bytes = baseline_path.read_bytes()
    env = _clean_env()

    sample.write_text("pass\n" + long_line + "\n", encoding="utf-8")
    result, data = _run_build_stage(root, tmp_path, "line-limits", env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert data["status"] == "ok" and data["issues"] == []

    sample.write_text("\n" * 12 + long_line + "\n", encoding="utf-8")
    result, data = _run_build_stage(root, tmp_path, "line-limits", env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert data["status"] == "ok"

    sample.write_text("pass\n", encoding="utf-8")
    result, data = _run_build_stage(root, tmp_path, "line-limits", env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert data["status"] == "ok"

    sample.write_text(long_line + "\n" + long_line + "\n", encoding="utf-8")
    result, data = _run_build_stage(root, tmp_path, "line-limits", env)
    assert result.returncode == 1
    assert data["status"] == "fail"
    assert data["issues"][0]["rule"] == "line_too_long"
    assert data["issues"][0]["count"] == 1
    assert baseline_path.read_bytes() == baseline_bytes


@requires_git
def test_line_limits_boundary_is_over_120_and_changed_long_line_fails(tmp_path):
    old_line = "old = '" + "a" * 120 + "'"
    digest = hashlib.sha256(old_line.encode("utf-8")).hexdigest()
    baseline = {
        "schema_version": 1,
        "limit": 120,
        "files": {"pkg/sample.py": {digest: 1}},
    }
    root = _make_fixture(tmp_path, baseline=baseline)
    sample = root / "pkg/sample.py"
    sample.parent.mkdir(parents=True, exist_ok=True)
    baseline_path = root / ".ci/line_limits_baseline.json"
    baseline_bytes = baseline_path.read_bytes()
    env = _clean_env()

    exact_120 = "v = '" + "b" * 114 + "'"
    assert len(exact_120) == 120
    sample.write_text(exact_120 + "\n", encoding="utf-8")
    result, data = _run_build_stage(root, tmp_path, "line-limits", env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert data["status"] == "ok"

    sample.write_text(exact_120 + "x\n", encoding="utf-8")
    result, data = _run_build_stage(root, tmp_path, "line-limits", env)
    assert result.returncode == 1
    assert data["status"] == "fail"
    assert data["issues"][0]["rule"] == "line_too_long"

    sample.write_text(old_line + "\n", encoding="utf-8")
    result, data = _run_build_stage(root, tmp_path, "line-limits", env)
    assert result.returncode == 0, result.stdout + result.stderr

    changed = "new = '" + "c" * 120 + "'"
    sample.write_text(changed + "\n", encoding="utf-8")
    result, data = _run_build_stage(root, tmp_path, "line-limits", env)
    assert result.returncode == 1
    assert data["status"] == "fail"
    assert data["issues"][0]["rule"] == "line_too_long"
    assert data["issues"][0]["count"] == 1
    assert baseline_path.read_bytes() == baseline_bytes


@requires_ci
def test_fast_run_report_cache_enforcer_logs_clean_whitelist_and_atomic_publish(
    tmp_path, ci_shims
):
    root = _make_fixture(tmp_path)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    uv_log = tmp_path / "uv-log.jsonl"
    env = _base_env(ci_shims, bash, FAKE_UV_LOG=str(uv_log))

    enforcer = root / ".enforcer"
    enforcer.mkdir()
    stats = enforcer / "Enforcer_stats.log"
    sentinel = "sentinel | prior | ok | duration_ms=1 | issues=0 | coverage=n/a | stages=old=ok"
    stats.write_text(sentinel + "\n", encoding="utf-8")
    (enforcer / "Enforcer_last_check.log").write_text("old report", encoding="utf-8")
    cache = root / ".ci_cache"
    for relative in (
        "logs/stale.log",
        "dist/stale.whl",
        "coverage/stale.json",
        "pycache/stale.pyc",
        "temp/stale.txt",
        "coverage.trusted",
        "desktop_modules.sha256",
    ):
        path = cache / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("stale", encoding="utf-8")
    unrelated = cache / "unrelated.txt"
    unrelated.write_text("keep", encoding="utf-8")

    first = _run_ci(
        root,
        env,
        "-Fast",
        "-SkipLaunch",
        "-Clean",
        "-TestWorkers",
        "2",
        "-HeartbeatSec",
        "30",
        "-StageTimeoutSec",
        "120",
    )
    assert first.returncode == 0, first.stdout + first.stderr
    report = _load_report(root)
    _validate_report(report)
    assert report["status"] == "ok"
    assert report["profile"] == "Fast"
    assert report["ci"]["passed"] is True
    flags = report["ci"]["flags"]
    assert flags["Fast"] is True and flags["SkipLaunch"] is True
    assert flags["Clean"] is True and flags["TestWorkers"] == 2
    assert flags["HeartbeatSec"] == 30 and flags["StageTimeoutSec"] == 120
    stages = _stages(report)
    assert [stages[name]["status"] for name in FAST_ACTIVE] == ["ok"] * len(FAST_ACTIVE)
    assert [stages[name]["status"] for name in FAST_SKIPPED] == ["skip"] * len(
        FAST_SKIPPED
    )
    counts = report["metrics"]["test_counts"]
    assert counts["failed"] == 0 and counts["passed"] == counts["total"] > 0
    assert stats.read_text(encoding="utf-8").splitlines()[0] == sentinel
    assert not (cache / "logs/stale.log").exists()
    assert not (cache / "dist/stale.whl").exists()
    assert not (cache / "coverage/stale.json").exists()
    assert not (cache / "pycache/stale.pyc").exists()
    assert not (cache / "temp/stale.txt").exists()
    assert not (cache / "coverage.trusted").exists()
    assert unrelated.read_text(encoding="utf-8") == "keep"
    assert (
        json.loads((enforcer / "Enforcer_last_check.log").read_text(encoding="utf-8"))
        == report
    )
    lines_after_first = stats.read_text(encoding="utf-8").splitlines()
    assert len(lines_after_first) == 2
    assert lines_after_first[1].startswith(report["finished_at_utc"])

    second = _run_ci(root, env, "-Fast", "-SkipLaunch", "-TestWorkers", "2")
    assert second.returncode == 0, second.stdout + second.stderr
    report2 = _load_report(root)
    _validate_report(report2)
    stages2 = _stages(report2)
    assert [stages2[name]["status"] for name in FAST_ACTIVE] == ["cached"] * len(
        FAST_ACTIVE
    )
    lines_after_second = stats.read_text(encoding="utf-8").splitlines()
    assert len(lines_after_second) == 3
    assert lines_after_second[0] == sentinel
    assert lines_after_second[1] == lines_after_first[1]
    assert "| Fast | ok |" in lines_after_second[2]

    published = root / ".ci_cache/report.json"
    previous = published.read_text(encoding="utf-8")
    previous_stat = published.stat()
    snapshot = tmp_path / "report-during-stage.json"
    env_snapshot = dict(env, FAKE_UV_REPORT_SNAPSHOT=str(snapshot))
    (root / "notes.txt").write_text("changed test inputs\n", encoding="utf-8")
    third = _run_ci(root, env_snapshot, "-Fast", "-SkipLaunch", "-TestWorkers", "2")
    assert third.returncode == 0, third.stdout + third.stderr
    assert snapshot.read_text(encoding="utf-8") == previous
    report3 = _load_report(root)
    _validate_report(report3)
    stages3 = _stages(report3)
    assert stages3["test"]["status"] == "ok"
    assert stages3["self-check"]["status"] == "cached"
    # * An in-place rewrite also changes the JSON, but leaves readers on the same file.
    assert published.read_text(encoding="utf-8") != previous
    assert not os.path.samestat(previous_stat, published.stat())
    assert not list((root / ".ci_cache").glob(".report.*.tmp"))


@requires_ci
def test_cached_environment_drift_fails_without_implicit_sync(tmp_path, ci_shims):
    """A cached ok must not hide a locked environment that no longer matches."""
    root = _make_fixture(tmp_path, lock=True)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    uv_log = tmp_path / "uv-log.jsonl"
    write_marker = tmp_path / "implicit-sync.txt"
    args = ("-Fast", "-SkipLaunch")
    synced_env = _base_env(ci_shims, bash, FAKE_UV_LOG=str(uv_log))
    first = _run_ci(root, synced_env, *args)
    assert first.returncode == 0, first.stdout + first.stderr
    first_report = _load_report(root)
    _validate_report(first_report)
    assert first_report["status"] == "ok"
    assert _stages(first_report)["self-check"]["status"] == "ok"
    assert (root / ".ci_cache/self-check.trusted").is_file()

    stale_env = _base_env(
        ci_shims,
        bash,
        FAKE_UV_LOG=str(uv_log),
        FAKE_UV_SYNC_CHECK_STALE="1",
        FAKE_UV_SYNC_WRITE_MARKER=str(write_marker),
    )
    stale = _run_ci(root, stale_env, *args)
    assert stale.returncode == 1, stale.stdout + stale.stderr
    assert not write_marker.exists(), (
        "CI ran a mutating sync instead of rejecting drift"
    )
    stale_report = _load_report(root)
    _validate_report(stale_report)
    assert stale_report["status"] == "fail" and stale_report["ci"]["passed"] is False
    stages = _stages(stale_report)
    assert stages["self-check"]["status"] == "fail"
    assert stages["fmt"]["status"] == "skip"
    assert "self-check" in stages["fmt"]["note"]
    assert not (root / ".ci_cache/self-check.trusted").exists()


@requires_ci
def test_warn_stage_is_not_trusted_and_reexecutes(tmp_path, ci_shims):
    root = _make_fixture(tmp_path)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    uv_log = tmp_path / "uv-log.jsonl"
    env = _base_env(
        ci_shims,
        bash,
        FAKE_UV_LOG=str(uv_log),
        FAKE_UV_COVERAGE_PERCENT="50.0",
    )
    args = ("-SkipLaunch", "-SkipBrowser", "-SkipBuild", "-SkipSecurity")
    first = _run_ci(root, env, *args)
    assert first.returncode == 0, first.stdout + first.stderr
    report = _load_report(root)
    _validate_report(report)
    assert report["status"] == "warn" and report["ci"]["passed"] is True
    stages = _stages(report)
    assert stages["coverage"]["status"] == "warn"
    assert report["metrics"]["coverage"] == {"status": "warn", "lines_percent": 50.0}
    assert [(issue["rule"], issue["tool"]) for issue in report["issues"]] == [
        ("below_warn", "coverage")
    ]
    assert not (root / ".ci_cache/coverage.trusted").exists()
    assert not (root / ".ci_cache/coverage.sha256").exists()

    second = _run_ci(root, env, *args)
    assert second.returncode == 0, second.stdout + second.stderr
    report2 = _load_report(root)
    assert report2["status"] == "warn"
    assert _stages(report2)["coverage"]["status"] == "warn"
    assert _uv_stage_count(uv_log, "coverage") == 2


@requires_ci
def test_fail_stage_stops_pipeline_and_is_not_trusted(tmp_path, ci_shims):
    root = _make_fixture(tmp_path)
    long_line = "X = '" + "z" * 120 + "'"
    (root / "src/sample.py").write_text(long_line + "\n", encoding="utf-8")
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    uv_log = tmp_path / "uv-log.jsonl"
    env = _base_env(ci_shims, bash, FAKE_UV_LOG=str(uv_log))

    first = _run_ci(root, env, "-Fast", "-SkipLaunch")
    assert first.returncode == 1
    report = _load_report(root)
    _validate_report(report)
    assert report["status"] == "fail" and report["ci"]["passed"] is False
    stages = _stages(report)
    assert stages["line-limits"]["status"] == "fail"
    assert stages["compile"]["status"] == "skip"
    assert "line-limits" in stages["compile"]["note"]
    assert report["issues"][0]["rule"] == "line_too_long"
    assert report["issues"][0]["tool"] == "line-limits"
    assert not (root / ".ci_cache/line-limits.trusted").exists()
    assert not (root / ".ci_cache/line-limits.sha256").exists()

    second = _run_ci(root, env, "-Fast", "-SkipLaunch")
    assert second.returncode == 1
    report2 = _load_report(root)
    assert report2["status"] == "fail"
    assert _stages(report2)["line-limits"]["status"] == "fail"
    assert _stages(report2)["self-check"]["status"] == "cached"
    assert _uv_stage_count(uv_log, "line-limits") == 2


@requires_ci
def test_coverage_thresholds_and_success_boundaries(tmp_path, ci_shims):
    root = _make_fixture(tmp_path)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    config = _default_config()
    path = root / ".ci/config.json"
    cases = [
        (80.0, 75.0, None, 100, "ok", 0, []),
        (75.0, 75.0, None, 100, "ok", 0, []),
        (74.99, 75.0, None, 100, "warn", 0, ["below_warn"]),
        (60.0, 75.0, 60.0, 100, "warn", 0, ["below_warn"]),
        (59.99, 75.0, 60.0, 100, "fail", 1, ["below_fail"]),
        (80.0, 75.0, None, 0, "fail", 1, ["check_failed"]),
    ]
    for percent, warn, floor, statements, status, code, rules in cases:
        config["coverage"] = {
            "source": "src/freehand",
            "warn_percent": warn,
            "fail_percent": floor,
        }
        _write_json(path, config)
        env = _base_env(
            ci_shims,
            bash,
            FAKE_UV_COVERAGE_PERCENT=str(percent),
            FAKE_UV_COVERAGE_STATEMENTS=str(statements),
        )
        result, data = _run_build_stage(
            root, tmp_path, "coverage", env, extra=("--test-workers", "1")
        )
        assert result.returncode == code, result.stdout + result.stderr
        assert data["status"] == status
        assert [issue["rule"] for issue in data["issues"]] == rules
        if status != "fail":
            assert data["metrics"]["coverage"] == {
                "status": status,
                "lines_percent": percent,
            }


@requires_ci
def test_security_audits_locked_dev_and_ci_pins(tmp_path, ci_shims):
    root = _make_fixture(tmp_path, lock=True)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    captured = tmp_path / "audited-requirements.txt"
    env = _base_env(ci_shims, bash, FAKE_UV_AUDIT_REQUIREMENTS=str(captured))
    result, data = _run_build_stage(root, tmp_path, "security", env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert data["status"] == "ok"
    oracle = tmp_path / "oracle-requirements.txt"
    oracle_result = subprocess.run(
        [
            REAL_UV,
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
            str(oracle),
        ],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert oracle_result.returncode == 0, oracle_result.stdout + oracle_result.stderr
    expected = _applicable_pins(oracle)
    assert expected, "oracle export produced no pins"
    audited = _applicable_pins(captured)
    assert audited, "pip-audit received no pins"
    missing = expected - audited
    assert not missing, f"security audit omitted locked dev/ci pins: {sorted(missing)}"


@requires_ci
def test_security_pillow_exception_report_is_visible_and_never_cached(
    tmp_path, ci_shims
):
    root = _make_fixture(tmp_path, lock=True)
    just_before = PILLOW_AUDIT_DEADLINE - timedelta(microseconds=1)
    env, uv_log, captured, oracle = _pillow_security_env(
        root, tmp_path, ci_shims, just_before
    )
    args = ("-SkipLaunch", "-SkipBrowser", "-SkipBuild", "-SkipCoverage")

    first = _run_ci(root, env, *args)
    assert first.returncode == 0, first.stdout + first.stderr
    report = _load_report(root)
    _validate_report(report)
    assert report["status"] == "warn" and report["ci"]["passed"] is True
    stage = _stages(report)["security"]
    assert stage["status"] == "warn"
    expected_exception = {
        "package": "pillow",
        "version": "13.0.0",
        "id": "CVE-2026-137940",
        "alias": "GHSA-rr9w-vmjp-9cg9",
        "expires_at_utc": "2026-12-29T16:36:00Z",
    }
    assert stage["details"]["pip_audit_exception"] == expected_exception
    assert [
        (issue["rule"], issue["tool"], issue["count"]) for issue in report["issues"]
    ] == [("pip_audit_exception", "security", 1)]
    visible = (
        "pillow",
        "13.0.0",
        "CVE-2026-137940",
        "GHSA-rr9w-vmjp-9cg9",
        "2026-12-29T16:36:00Z",
    )
    for value in visible:
        assert value in stage["note"]
    assert "[warn] security" in first.stdout
    security_log = (root / ".ci_cache/logs/security_last.log").read_text(
        encoding="utf-8"
    )
    for value in visible:
        assert value in security_log

    cache = root / ".ci_cache"
    for extension in ("trusted", "sha256", "meta.json"):
        assert not (cache / f"security.{extension}").exists()
    assert _applicable_pins(captured) == _applicable_pins(oracle)
    calls = _uv_pip_audit_calls(uv_log)
    assert len(calls) == 1
    call = calls[0]
    assert not any(
        argument == "--ignore" or argument.startswith("--ignore=") for argument in call
    )
    assert not any(
        argument == "--ignore-vuln" or argument.startswith("--ignore-vuln=")
        for argument in call
    )
    assert call.count("--requirement") == 1
    assert call.count("--cache-dir") == 1
    assert "--strict" in call and "--no-deps" in call and "--disable-pip" in call
    assert call[call.index("--format") + 1] == "json"
    first_cache = Path(call[call.index("--cache-dir") + 1])
    assert first_cache.name == "audit-cache"

    second = _run_ci(root, env, *args)
    assert second.returncode == 0, second.stdout + second.stderr
    report2 = _load_report(root)
    _validate_report(report2)
    assert report2["status"] == "warn"
    stage2 = _stages(report2)["security"]
    assert stage2["status"] == "warn"
    assert stage2["details"]["pip_audit_exception"] == expected_exception
    for extension in ("trusted", "sha256", "meta.json"):
        assert not (cache / f"security.{extension}").exists()
    assert _applicable_pins(captured) == _applicable_pins(oracle)
    calls = _uv_pip_audit_calls(uv_log)
    assert len(calls) == 2
    second_call = calls[1]
    second_cache = Path(second_call[second_call.index("--cache-dir") + 1])
    assert first_cache != second_cache
    assert first_cache.parent != second_cache.parent
    assert _uv_stage_count(uv_log, "security") == 2


@requires_ci
@pytest.mark.parametrize(
    ("moment", "fix_versions"),
    [
        (PILLOW_AUDIT_DEADLINE, None),
        (datetime(2027, 12, 22, 16, 36, tzinfo=timezone.utc), None),
        (PILLOW_AUDIT_NOW, ["13.0.1"]),
    ],
    ids=("at_deadline", "after_deadline", "published_fix_before_deadline"),
)
def test_security_pillow_exception_fail_closed_for_deadline_and_published_fix(
    tmp_path, ci_shims, moment, fix_versions
):
    root = _make_fixture(tmp_path, lock=True)
    env, uv_log, _, _ = _pillow_security_env(
        root, tmp_path, ci_shims, moment, fix_versions=fix_versions
    )
    args = ("-SkipLaunch", "-SkipBrowser", "-SkipBuild", "-SkipCoverage")
    result = _run_ci(root, env, *args)
    assert result.returncode == 1, result.stdout + result.stderr
    report = _load_report(root)
    _validate_report(report)
    assert report["status"] == "fail" and report["ci"]["passed"] is False
    stage = _stages(report)["security"]
    assert stage["status"] == "fail"
    assert "CVE-2026-137940" in stage["note"]
    assert any(issue["tool"] == "security" for issue in report["issues"])
    for extension in ("trusted", "sha256", "meta.json"):
        assert not (root / f".ci_cache/security.{extension}").exists()
    assert len(_uv_pip_audit_calls(uv_log)) == 1


@pytest.mark.parametrize(
    "case",
    [
        "second_advisory",
        "canonical_duplicate",
        "duplicate_advisory",
        "package_mismatch",
        "version_mismatch",
        "id_mismatch",
        "alias_mismatch",
        "missing_aliases",
        "extra_alias",
        "missing_fix_versions",
        "missing_fixes",
        "nonempty_fixes",
        "wrong_success_exit",
        "wrong_error_exit",
        "clean_report_exit_one",
        "missing_pin",
        "unexpected_pin",
        "pin_version_mismatch",
        "skip_reason",
        "missing_vulns",
        "malformed_json",
        "wrong_schema",
    ],
)
def test_pillow_exception_dense_fail_closed_matrix(ci_build_module, case):
    payload = _approved_pillow_unit_report()
    expected = _approved_pillow_unit_pins()
    returncode = 1
    output = None
    vulnerability = payload["dependencies"][0]["vulns"][0]
    if case == "second_advisory":
        payload["dependencies"][1]["vulns"].append(
            {"id": "CVE-2026-999999", "fix_versions": [], "aliases": []}
        )
    elif case == "canonical_duplicate":
        duplicate = copy.deepcopy(payload["dependencies"][0])
        duplicate["name"] = "Pillow"
        duplicate["vulns"] = []
        payload["dependencies"].append(duplicate)
    elif case == "duplicate_advisory":
        payload["dependencies"][0]["vulns"].append(copy.deepcopy(vulnerability))
    elif case == "package_mismatch":
        payload["dependencies"][0]["name"] = "pillow-fork"
        expected = {("pillow-fork", Version("13.0.0")), ("example", Version("1.0"))}
    elif case == "version_mismatch":
        payload["dependencies"][0]["version"] = "13.0.1"
        expected = {("pillow", Version("13.0.1")), ("example", Version("1.0"))}
    elif case == "id_mismatch":
        vulnerability["id"] = "CVE-2026-000000"
    elif case == "alias_mismatch":
        vulnerability["aliases"] = ["GHSA-xxxx-xxxx-xxxx"]
    elif case == "missing_aliases":
        del vulnerability["aliases"]
    elif case == "extra_alias":
        vulnerability["aliases"].append("GHSA-aaaa-bbbb-cccc")
    elif case == "missing_fix_versions":
        del vulnerability["fix_versions"]
    elif case == "missing_fixes":
        del payload["fixes"]
    elif case == "nonempty_fixes":
        payload["fixes"] = [{"name": "pillow", "version": "13.0.1"}]
    elif case == "wrong_success_exit":
        returncode = 0
    elif case == "wrong_error_exit":
        returncode = 2
    elif case == "clean_report_exit_one":
        for dependency in payload["dependencies"]:
            dependency["vulns"] = []
    elif case == "missing_pin":
        payload["dependencies"].pop()
    elif case == "unexpected_pin":
        payload["dependencies"].append({"name": "extra", "version": "1.0", "vulns": []})
    elif case == "pin_version_mismatch":
        payload["dependencies"][1]["version"] = "1.0.1"
    elif case == "skip_reason":
        payload["dependencies"][1]["skip_reason"] = "network unavailable"
    elif case == "missing_vulns":
        del payload["dependencies"][1]["vulns"]
    elif case == "malformed_json":
        output = '{"dependencies":['
    elif case == "wrong_schema":
        output = "[]"
    else:
        raise AssertionError(f"Unhandled audit matrix case: {case}")
    if output is None:
        output = json.dumps(payload)

    with pytest.raises((RuntimeError, ValueError, KeyError, TypeError)):
        ci_build_module.evaluate_pip_audit(
            output, returncode, expected, PILLOW_AUDIT_NOW
        )


@requires_ci
def test_security_stage_fails_on_network_or_incomplete_audits(tmp_path, ci_shims):
    root = _make_fixture(tmp_path, lock=True)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    cases = [
        ("netfail", "ok"),
        ("ok", "network"),
        ("ok", "skip"),
        ("ok", "drop"),
    ]
    for npm_mode, audit_mode in cases:
        env = _base_env(
            ci_shims,
            bash,
            FAKE_NPM_MODE=npm_mode,
            FAKE_UV_PIP_AUDIT_MODE=audit_mode,
        )
        result, data = _run_build_stage(root, tmp_path, "security", env)
        assert result.returncode == 1, (
            npm_mode,
            audit_mode,
            result.stdout,
            result.stderr,
        )
        assert data["status"] == "fail"
        note = data["note"]
        if npm_mode != "ok":
            assert "npm audit" in note
        else:
            assert "pip-audit" in note


@requires_ci
def test_security_failure_is_not_trusted_and_pipeline_stops(tmp_path, ci_shims):
    root = _make_fixture(tmp_path, lock=True)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    npm_log = tmp_path / "npm-log.jsonl"
    env = _base_env(
        ci_shims,
        bash,
        FAKE_NPM_LOG=str(npm_log),
        FAKE_NPM_MODE="netfail",
        FAKE_UV_COVERAGE_PERCENT="80.0",
    )
    args = ("-SkipLaunch", "-SkipBrowser")
    first = _run_ci(root, env, *args)
    assert first.returncode == 1
    report = _load_report(root)
    _validate_report(report)
    assert report["status"] == "fail" and report["ci"]["passed"] is False
    stages = _stages(report)
    assert stages["security"]["status"] == "fail"
    assert stages["build"]["status"] == "skip"
    assert "security" in stages["build"]["note"]
    assert any(issue["tool"] == "security" for issue in report["issues"])
    assert not (root / ".ci_cache/security.trusted").exists()
    assert not (root / ".ci_cache/security.sha256").exists()
    assert _npm_audit_count(npm_log) == 1

    second = _run_ci(root, env, *args)
    assert second.returncode == 1
    report2 = _load_report(root)
    assert report2["status"] == "fail"
    assert _stages(report2)["security"]["status"] == "fail"
    assert _stages(report2)["test"]["status"] == "skip"
    assert _stages(report2)["coverage"]["status"] == "cached"
    assert _npm_audit_count(npm_log) == 2


@requires_ci
def test_manual_cache_overrides_revoke_preexisting_trust(tmp_path, ci_shims):
    """A requested repeat audit must not reuse an earlier success or leave it trusted on failure."""
    root = _make_fixture(tmp_path, lock=True)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    npm_log = tmp_path / "npm-log.jsonl"
    uv_log = tmp_path / "uv-log.jsonl"
    env = _base_env(ci_shims, bash, FAKE_NPM_LOG=str(npm_log), FAKE_UV_LOG=str(uv_log))
    args = ("-SkipLaunch", "-SkipBrowser", "-SkipBuild")
    cache = root / ".ci_cache"

    first = _run_ci(root, env, *args)
    assert first.returncode == 0, first.stdout + first.stderr
    first_report = _load_report(root)
    _validate_report(first_report)
    assert _stages(first_report)["security"]["status"] == "ok"
    assert (cache / "security.trusted").is_file()
    assert _uv_stage_count(uv_log, "coverage") == 1

    unavailable = dict(env, FAKE_NPM_MODE="netfail")
    second = _run_ci(root, unavailable, *args, "-NoCache")
    assert second.returncode == 1, second.stdout + second.stderr
    second_report = _load_report(root)
    _validate_report(second_report)
    stages = _stages(second_report)
    assert stages["test"]["status"] == "skip"
    assert _uv_stage_count(uv_log, "coverage") == 2
    assert stages["security"]["status"] == "fail"
    assert not (cache / "security.trusted").exists()
    assert _npm_audit_count(npm_log) == 2

    # * ForceAll clears existing trust even for a stage that this run explicitly skips.
    assert stages["coverage"]["status"] == "ok"
    assert (cache / "coverage.trusted").is_file()
    third = _run_ci(root, env, *args, "-ForceAll", "-SkipCoverage", "-SkipSecurity")
    assert third.returncode == 0, third.stdout + third.stderr
    third_report = _load_report(root)
    _validate_report(third_report)
    stages = _stages(third_report)
    assert stages["test"]["status"] == "ok"
    assert stages["coverage"]["status"] == "skip"
    assert not (cache / "coverage.trusted").exists()
    assert not (cache / "coverage.sha256").exists()


@requires_windows_ci
def test_windows_test_cache_key_includes_bash_selection_and_test_env(
    tmp_path, ci_shims
):
    root = _make_fixture(tmp_path)
    bash_a = _make_fake_bash(tmp_path / "bash-a/bash.exe")
    bash_b = _make_fake_bash(tmp_path / "bash-b/bash.exe")
    uv_log = tmp_path / "uv-log.jsonl"
    env_a = _base_env(ci_shims, bash_a, FAKE_UV_LOG=str(uv_log))
    args = ("-Fast", "-SkipLaunch")

    first = _run_ci(root, env_a, *args)
    assert first.returncode == 0, first.stdout + first.stderr
    assert _stages(_load_report(root))["test"]["status"] == "ok"

    second = _run_ci(root, env_a, *args)
    assert second.returncode == 0, second.stdout + second.stderr
    assert _stages(_load_report(root))["test"]["status"] == "cached"

    env_b = _base_env(ci_shims, bash_b, FAKE_UV_LOG=str(uv_log))
    third = _run_ci(root, env_b, *args)
    assert third.returncode == 0, third.stdout + third.stderr
    assert _stages(_load_report(root))["test"]["status"] == "ok"

    env_msys2 = _base_env(
        ci_shims,
        bash_b,
        FAKE_UV_LOG=str(uv_log),
        FREEHAND_TEST_MSYS2="1",
    )
    fourth = _run_ci(root, env_msys2, *args)
    assert fourth.returncode == 0, fourth.stdout + fourth.stderr
    assert _stages(_load_report(root))["test"]["status"] == "ok"

    env_win_bash = _base_env(
        ci_shims,
        bash_b,
        FAKE_UV_LOG=str(uv_log),
        FREEHAND_TEST_MSYS2="1",
        FREEHAND_TEST_WIN_BASH="1",
    )
    fifth = _run_ci(root, env_win_bash, *args)
    assert fifth.returncode == 0, fifth.stdout + fifth.stderr
    assert _stages(_load_report(root))["test"]["status"] == "ok"
    assert _uv_stage_count(uv_log, "test") == 4


@requires_ci
def test_stage_timeout_kills_process_tree_and_writes_report(tmp_path, ci_shims):
    root = _make_fixture(tmp_path)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    pidfile = tmp_path / "pids.json"
    env = _base_env(
        ci_shims,
        bash,
        FAKE_UV_HANG_STAGE="self-check",
        FAKE_UV_PIDFILE=str(pidfile),
    )
    started = time.monotonic()
    result = _run_ci(root, env, "-Fast", "-SkipLaunch", "-StageTimeoutSec", "15")
    elapsed = time.monotonic() - started
    assert result.returncode == 1
    assert elapsed < 45
    assert pidfile.is_file()
    pids = json.loads(pidfile.read_text(encoding="utf-8"))
    assert isinstance(pids["shim"], int) and isinstance(pids["child"], int)
    _wait_stage_processes(pids)
    report = _load_report(root)
    _validate_report(report)
    assert report["status"] == "fail"
    stages = _stages(report)
    assert stages["self-check"]["status"] == "fail"
    assert stages["fmt"]["status"] == "skip"
    assert "self-check" in stages["fmt"]["note"]
    assert not (root / ".ci_cache/self-check.trusted").exists()
    assert (root / ".ci_cache/logs/self-check_last.log").is_file()


@requires_ci
def test_ci_explicit_missing_project_environment_fails_before_clean_or_stages(
    tmp_path, ci_shims
):
    root = _make_fixture(tmp_path)
    _write_fake_project_environment(root / ".ci_cache/venv313")
    sentinel = root / ".ci_cache/keep.marker"
    sentinel.write_text("keep", encoding="utf-8")
    missing = tmp_path / "missing-venv"
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    uv_log = tmp_path / "uv-log.jsonl"
    uv_env_log = tmp_path / "uv-env-log.jsonl"
    env = _base_env(
        ci_shims,
        bash,
        FAKE_UV_LOG=str(uv_log),
        FAKE_UV_ENV_LOG=str(uv_env_log),
    )
    _set_env(env, "UV_PROJECT_ENVIRONMENT", str(missing))
    result = _run_ci(root, env, "-Fast", "-SkipLaunch", "-Clean")
    assert result.returncode == 1, result.stdout + result.stderr
    assert str(missing) in result.stderr
    for token in (
        "UV_PROJECT_ENVIRONMENT",
        ".ci_cache/venv313",
        "uv sync --locked --extra dev --group ci --python 3.13",
    ):
        assert token in result.stderr, (token, result.stderr)
    assert sentinel.read_text(encoding="utf-8") == "keep"
    assert not (root / ".enforcer").exists()
    assert _read_uv_env_log(uv_env_log) == []
    assert not uv_log.exists() or uv_log.read_text(encoding="utf-8") == ""


@requires_ci
def test_base_env_strips_inherited_npm_config_and_node_env(
    tmp_path, ci_shims, monkeypatch
):
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    monkeypatch.setenv("NPM_CONFIG_USERCONFIG", str(tmp_path / "npmrc"))
    monkeypatch.setenv(
        "NPM_CONFIG_REGISTRY", "https://user:password@registry.invalid/npm/"
    )
    monkeypatch.setenv("NPM_CONFIG_OFFLINE", "true")
    monkeypatch.setenv("NODE_ENV", "production")
    env = _base_env(ci_shims, bash)
    leaked = [
        key
        for key in env
        if key.upper().startswith("NPM_CONFIG_") or key.upper() == "NODE_ENV"
    ]
    assert leaked == []


@requires_ci
def test_npm_env_log_records_only_whitelisted_safe_keys(tmp_path, ci_shims):
    root = _make_fixture(tmp_path)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    npm_env_log = tmp_path / "npm-env-log.jsonl"
    env = _base_env(
        ci_shims,
        bash,
        FAKE_NPM_ENV_LOG=str(npm_env_log),
        NODE_ENV="production",
    )
    _set_env(env, "npm_config_offline", "true")
    _set_env(env, "npm_config_production", "true")
    _set_env(env, "npm_config_userconfig", str(tmp_path / "userconfig-marker"))
    _set_env(env, "npm_config_registry", "https://user:password@registry.invalid/npm/")
    result, data = _run_build_stage(root, tmp_path, "desktop", env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert data["status"] == "ok"
    raw = npm_env_log.read_text(encoding="utf-8")
    assert "userconfig-marker" not in raw
    assert "registry.invalid" not in raw
    records = _read_npm_env_log(npm_env_log)
    assert records
    for record in records:
        keys = {key.upper() for key in record["env"]}
        assert keys <= NPM_ENV_LOG_WHITELIST, keys
    ci_records = [record for record in records if record["args"] == ["ci"]]
    assert ci_records
    received = _normalized_env(ci_records[0])
    assert received["NPM_CONFIG_INCLUDE"] == "dev"
    assert received["NPM_CONFIG_OFFLINE"] == "true"
    assert received["NPM_CONFIG_PRODUCTION"] == "true"
    assert received["NODE_ENV"] == "production"


@requires_ci
def test_security_stage_clears_inherited_npm_environment(tmp_path, ci_shims):
    root = _make_fixture(tmp_path, lock=True)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    npm_env_log = tmp_path / "npm-env-log.jsonl"
    env = _base_env(
        ci_shims,
        bash,
        FAKE_NPM_ENV_LOG=str(npm_env_log),
        NODE_ENV="production",
    )
    _set_env(env, "npm_config_offline", "true")
    _set_env(env, "npm_config_production", "true")
    _set_env(env, "npm_config_omit", "dev")
    result, data = _run_build_stage(root, tmp_path, "security", env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert data["status"] == "ok"
    audits = [
        record
        for record in _read_npm_env_log(npm_env_log)
        if record["args"][:2] == ["audit", "--json"]
    ]
    assert audits
    received = _normalized_env(audits[0])
    assert received["NPM_CONFIG_OFFLINE"] == "false"
    assert received["NPM_CONFIG_PRODUCTION"] == "false"
    assert received["NODE_ENV"] == "development"
    assert "NPM_CONFIG_OMIT" not in received


@requires_ci
def test_security_stage_does_not_trust_offline_or_production_npm_audit(
    tmp_path, ci_shims
):
    root = _make_fixture(tmp_path, lock=True)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    npm_env_log = tmp_path / "npm-env-log.jsonl"
    env = _base_env(
        ci_shims,
        bash,
        FAKE_NPM_ENV_LOG=str(npm_env_log),
        FAKE_NPM_MODE="netfail",
        NODE_ENV="production",
    )
    _set_env(env, "npm_config_offline", "true")
    _set_env(env, "npm_config_production", "true")
    _set_env(env, "npm_config_omit", "dev")
    result, data = _run_build_stage(root, tmp_path, "security", env)
    assert result.returncode == 1, result.stdout + result.stderr
    assert data["status"] == "fail"
    assert "npm audit" in data["note"]
    audits = [
        record
        for record in _read_npm_env_log(npm_env_log)
        if record["args"][:2] == ["audit", "--json"]
    ]
    assert audits
    received = _normalized_env(audits[0])
    assert received["NPM_CONFIG_OFFLINE"] == "false"
    assert received["NODE_ENV"] == "development"


@requires_ci
def test_desktop_install_marker_controls_cache_and_recovers_after_loss(
    tmp_path, ci_shims
):
    root = _make_fixture(tmp_path)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    npm_log = tmp_path / "npm-log.jsonl"
    npm_env_log = tmp_path / "npm-env-log.jsonl"
    env = _base_env(
        ci_shims,
        bash,
        FAKE_NPM_LOG=str(npm_log),
        FAKE_NPM_ENV_LOG=str(npm_env_log),
    )
    desktop = root / "desktop"
    lock = desktop / "package-lock.json"
    digest = hashlib.sha256(lock.read_bytes()).hexdigest()
    hidden = desktop / "node_modules/.package-lock.json"
    marker = desktop / "node_modules/.ci-install.sha256"
    stamp = root / ".ci_cache/desktop_modules.sha256"
    tree_stamp = root / ".ci_cache/desktop_tree.sha256"
    args = ("-Fast", "-SkipLaunch", "-TestWorkers", "1")

    def assert_markers():
        tree_digest = hashlib.sha256(hidden.read_bytes()).hexdigest()
        assert marker.read_text(encoding="ascii").strip() == digest
        assert stamp.read_text(encoding="ascii").strip() == digest
        assert tree_stamp.read_text(encoding="ascii").strip() == tree_digest
        payload = json.loads(hidden.read_text(encoding="utf-8"))
        for name in payload["packages"]:
            if name:
                assert (desktop / name).is_dir(), name

    first = _run_ci(root, env, *args)
    assert first.returncode == 0, first.stdout + first.stderr
    assert _stages(_load_report(root))["desktop"]["status"] == "ok"
    assert_markers()
    assert _npm_ci_count(npm_log) == 1
    ci_envs = [
        record for record in _read_npm_env_log(npm_env_log) if record["args"] == ["ci"]
    ]
    assert ci_envs
    assert _normalized_env(ci_envs[-1]).get("NPM_CONFIG_INCLUDE") == "dev"

    second = _run_ci(root, env, *args)
    assert second.returncode == 0, second.stdout + second.stderr
    assert _stages(_load_report(root))["desktop"]["status"] == "cached"
    assert _npm_ci_count(npm_log) == 1

    marker.unlink()
    third = _run_ci(root, env, *args)
    assert third.returncode == 0, third.stdout + third.stderr
    assert _stages(_load_report(root))["desktop"]["status"] == "ok"
    assert _npm_ci_count(npm_log) == 2
    assert_markers()

    # * npm prune --omit=dev can drop a package while both lock files and all stamps stay intact.
    shutil.rmtree(desktop / "node_modules/electron")
    pruned = _run_ci(root, env, *args)
    assert pruned.returncode == 0, pruned.stdout + pruned.stderr
    assert _stages(_load_report(root))["desktop"]["status"] == "ok"
    assert _npm_ci_count(npm_log) == 3
    assert (desktop / "node_modules/electron").is_dir()
    assert_markers()

    # * A tampered hidden lock is not trusted even when every stamp digest matches its original value.
    hidden.write_text('{"lockfileVersion": 3, "packages": {}}', encoding="utf-8")
    tampered = _run_ci(root, env, *args)
    assert tampered.returncode == 0, tampered.stdout + tampered.stderr
    assert _stages(_load_report(root))["desktop"]["status"] == "ok"
    expected_ci = 4
    assert _npm_ci_count(npm_log) == expected_ci
    assert_markers()

    for path in (stamp, marker, tree_stamp):
        path.write_text("0" * 64, encoding="ascii")
        result, data = _run_build_stage(root, tmp_path, "desktop", env)
        assert result.returncode == 0, result.stdout + result.stderr
        assert data["status"] == "ok"
        expected_ci += 1
        assert _npm_ci_count(npm_log) == expected_ci
        assert_markers()

    cleaned = _run_ci(root, env, *args, "-Clean")
    assert cleaned.returncode == 0, cleaned.stdout + cleaned.stderr
    assert _stages(_load_report(root))["desktop"]["status"] == "ok"
    expected_ci += 1
    assert _npm_ci_count(npm_log) == expected_ci
    assert_markers()

    # * -Clean drops both external stamps before the pipeline; a failure before desktop leaves them gone.
    (root / "src/sample.py").write_text("X = '" + "z" * 120 + "'\n", encoding="utf-8")
    stopped = _run_ci(root, env, *args, "-Clean")
    assert stopped.returncode == 1, stopped.stdout + stopped.stderr
    stages = _stages(_load_report(root))
    assert stages["line-limits"]["status"] == "fail"
    assert stages["desktop"]["status"] == "skip"
    assert not stamp.exists()
    assert not tree_stamp.exists()


@requires_ci
def test_failed_desktop_install_leaves_no_install_markers(tmp_path, ci_shims):
    root = _make_fixture(tmp_path)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    npm_log = tmp_path / "npm-log.jsonl"
    desktop = root / "desktop"
    hidden = desktop / "node_modules/.package-lock.json"
    markers = (
        desktop / "node_modules/.ci-install.sha256",
        root / ".ci_cache/desktop_modules.sha256",
        root / ".ci_cache/desktop_tree.sha256",
    )
    env = _base_env(ci_shims, bash, FAKE_NPM_LOG=str(npm_log))
    first, data = _run_build_stage(root, tmp_path, "desktop", env)
    assert first.returncode == 0, first.stdout + first.stderr
    assert data["status"] == "ok"
    assert all(marker.is_file() for marker in markers)
    assert hidden.is_file()
    assert _npm_ci_count(npm_log) == 1

    lock = desktop / "package-lock.json"
    payload = json.loads(lock.read_text(encoding="utf-8"))
    payload["packages"][""]["version"] = "1.0.1"
    _write_json(lock, payload)
    failing_env = _base_env(
        ci_shims,
        bash,
        FAKE_NPM_LOG=str(npm_log),
        FAKE_NPM_CI_MODE="fail",
    )
    result, data = _run_build_stage(root, tmp_path, "desktop", failing_env)
    assert result.returncode == 1, result.stdout + result.stderr
    assert data["status"] == "fail"
    assert not any(marker.exists() for marker in markers)
    assert not hidden.exists()
    assert not (desktop / "node_modules/electron").exists()
    assert _npm_ci_count(npm_log) == 2


@requires_ci
def test_heartbeat_progress_and_stage_timeout_fails_without_survivors(
    tmp_path, ci_shims
):
    root = _make_fixture(tmp_path)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    pidfile = tmp_path / "pids.json"
    env = _base_env(
        ci_shims,
        bash,
        FAKE_UV_HANG_STAGE="self-check",
        FAKE_UV_PIDFILE=str(pidfile),
    )
    started = time.monotonic()
    result = _run_ci(
        root,
        env,
        "-Fast",
        "-SkipLaunch",
        "-HeartbeatSec",
        "1",
        "-StageTimeoutSec",
        "5",
    )
    elapsed = time.monotonic() - started
    combined = result.stdout + result.stderr
    assert result.returncode == 1, combined
    assert 5 <= elapsed < 45, combined
    assert "[heartbeat] self-check alive t+" in combined
    assert "last-out=" in combined
    heartbeat_pids = {int(pid) for pid in HEARTBEAT_PATTERN.findall(combined)}
    heartbeat_lines = [line for line in combined.splitlines() if "heartbeat" in line]
    assert heartbeat_pids, "\n".join(heartbeat_lines)
    assert pidfile.is_file()
    pids = json.loads(pidfile.read_text(encoding="utf-8"))
    assert isinstance(pids["shim"], int) and isinstance(pids["child"], int)
    _wait_stage_processes(pids, heartbeat_pids)
    if not WINDOWS:
        assert pids["shim"] in heartbeat_pids
    report = _load_report(root)
    _validate_report(report)
    assert report["status"] == "fail" and report["ci"]["passed"] is False
    stages = _stages(report)
    assert stages["self-check"]["status"] == "fail"
    assert "timeout" in stages["self-check"]["note"].lower()
    assert stages["fmt"]["status"] == "skip"
    assert "self-check" in stages["fmt"]["note"]
    assert not (root / ".ci_cache/self-check.trusted").exists()
    assert (root / ".ci_cache/logs/self-check_last.log").is_file()


@requires_ci
def test_heartbeat_with_disabled_stage_timeout_lets_slow_stage_complete(
    tmp_path, ci_shims
):
    root = _make_fixture(tmp_path)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    pidfile = tmp_path / "pids.json"
    env = _base_env(
        ci_shims,
        bash,
        FAKE_UV_HANG_STAGE="self-check",
        FAKE_UV_HANG_SEC="3",
        FAKE_UV_PIDFILE=str(pidfile),
    )
    result = _run_ci(
        root,
        env,
        "-Fast",
        "-SkipLaunch",
        "-HeartbeatSec",
        "1",
        "-StageTimeoutSec",
        "0",
    )
    combined = result.stdout + result.stderr
    assert result.returncode == 0, combined
    assert "[heartbeat] self-check alive t+" in combined
    pids = json.loads(pidfile.read_text(encoding="utf-8"))
    heartbeat_pids = {int(pid) for pid in HEARTBEAT_PATTERN.findall(combined)}
    _wait_stage_processes(pids, heartbeat_pids)
    report = _load_report(root)
    _validate_report(report)
    assert report["status"] == "ok"
    assert _stages(report)["self-check"]["status"] == "ok"


@requires_ci
def test_stage_failure_redacts_secrets_in_logs_report_enforcer_and_console(
    tmp_path, ci_shims
):
    root = _make_fixture(tmp_path)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    env = _base_env(
        ci_shims,
        bash,
        CI_TEST_TOKEN=LEAK_SENTINEL,
        FAKE_UV_LEAK_STAGE="fmt",
    )
    result = _run_ci(root, env, "-Fast", "-SkipLaunch")
    combined = result.stdout + result.stderr
    assert result.returncode == 1, combined
    outputs = {
        "stage log": (root / ".ci_cache/logs/fmt_last.log").read_text(encoding="utf-8"),
        "report": (root / ".ci_cache/report.json").read_text(encoding="utf-8"),
        "enforcer": (root / ".enforcer/Enforcer_last_check.log").read_text(
            encoding="utf-8"
        ),
        "console": combined,
    }
    for name, text in outputs.items():
        for fragment in LEAK_FRAGMENTS:
            assert fragment not in text, (name, fragment)
    stage_log = outputs["stage log"]
    assert "benign-redaction-marker" in stage_log
    assert "registry.invalid" in stage_log
    assert "env-token=" in stage_log
    assert "Bearer" in stage_log
    report = _load_report(root)
    _validate_report(report)
    assert report["status"] == "fail" and report["ci"]["passed"] is False
    stages = _stages(report)
    assert stages["fmt"]["status"] == "fail"
    assert not (root / ".ci_cache/fmt.trusted").exists()


@requires_ci
def test_freehand_home_isolation_keeps_operator_home_untouched_and_cleans_temp(
    tmp_path, ci_shims
):
    root = _make_fixture(tmp_path)
    operator_home = tmp_path / "operator-freehand"
    operator_home.mkdir()
    operator_file = operator_home / "settings.json"
    operator_file.write_text('{"owner": "operator"}\n', encoding="utf-8")
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    uv_env_log = tmp_path / "uv-env-log.jsonl"
    env = _base_env(ci_shims, bash, FAKE_UV_ENV_LOG=str(uv_env_log))
    _set_env(env, "FREEHAND_HOME", str(operator_home))
    result = _run_ci(root, env, "-Fast", "-SkipLaunch")
    assert result.returncode == 0, result.stdout + result.stderr
    records = _read_uv_env_log(uv_env_log)
    assert records
    assert [record for record in records if "--stage" in record["argv"]]
    run_temp = (root / ".ci_cache/temp").resolve()
    operator = operator_home.resolve()
    for record in records:
        home = record["freehand_home"]
        if "--stage" in record["argv"]:
            assert home, record
        if home is not None:
            resolved = Path(home).resolve()
            assert resolved != operator, record
            assert run_temp in resolved.parents, record
    assert operator_file.read_text(encoding="utf-8") == '{"owner": "operator"}\n'
    assert sorted(path.name for path in operator_home.iterdir()) == ["settings.json"]
    temp_dir = root / ".ci_cache/temp"
    assert not temp_dir.exists() or list(temp_dir.iterdir()) == []


@requires_ci
@pytest.mark.parametrize(
    ("mode", "status", "code"),
    [("ok", "ok", 0), ("missing", "fail", 1), ("empty", "fail", 1)],
)
def test_build_stage_requires_nonempty_wheel_and_sdist(
    tmp_path, ci_shims, mode, status, code
):
    root = _make_fixture(tmp_path)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    env = _base_env(ci_shims, bash, FAKE_UV_BUILD_MODE=mode)
    result = _run_ci(
        root,
        env,
        "-SkipLaunch",
        "-SkipBrowser",
        "-SkipCoverage",
        "-SkipSecurity",
    )
    combined = result.stdout + result.stderr
    assert result.returncode == code, combined
    report = _load_report(root)
    _validate_report(report)
    stages = _stages(report)
    assert report["profile"] == "Full"
    assert stages["build"]["status"] == status
    if status == "ok":
        assert report["status"] == "ok"
        artifacts = report["metrics"]["artifact_bytes"]
        assert any(name.endswith(".whl") for name in artifacts)
        assert any(name.endswith(".tar.gz") for name in artifacts)
        assert all(size > 0 for size in artifacts.values())
        assert (root / ".ci_cache/build.trusted").is_file()
    else:
        assert report["status"] == "fail" and report["ci"]["passed"] is False
        assert not (root / ".ci_cache/build.trusted").exists()


@requires_ci
@pytest.mark.parametrize(
    ("mode", "status", "code"),
    [("ok", "ok", 0), ("empty", "fail", 1), ("fail", "fail", 1)],
)
def test_launch_stage_requires_output_from_version_and_help(
    tmp_path, ci_shims, mode, status, code
):
    root = _make_fixture(tmp_path)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    uv_log = tmp_path / "uv-log.jsonl"
    env = _base_env(ci_shims, bash, FAKE_UV_LAUNCH_MODE=mode, FAKE_UV_LOG=str(uv_log))
    result = _run_ci(root, env, "-Fast")
    combined = result.stdout + result.stderr
    assert result.returncode == code, combined
    report = _load_report(root)
    _validate_report(report)
    stages = _stages(report)
    assert stages["launch"]["status"] == status
    record = uv_log.read_text(encoding="utf-8").splitlines()
    invocations = [json.loads(line) for line in record if line.strip()]
    assert ["run", "--no-sync", "freehand", "--version"] in invocations
    if status == "ok":
        assert report["status"] == "ok"
        assert ["run", "--no-sync", "freehand", "--help"] in invocations
        assert (root / ".ci_cache/launch.trusted").is_file()
    else:
        assert report["status"] == "fail" and report["ci"]["passed"] is False
        assert not (root / ".ci_cache/launch.trusted").exists()


STAMP_EXTENSIONS = ("sha256", "trusted", "meta.json")


def _stamp_bytes(prefix: Path) -> dict[str, bytes]:
    return {ext: Path(f"{prefix}.{ext}").read_bytes() for ext in STAMP_EXTENSIONS}


def _write_trusted_meta(prefix: Path, key: str, meta: dict) -> None:
    """Write a caller-signed metadata cache entry using build.ps1's UTF-8 key+meta digest."""
    meta_text = json.dumps(meta, ensure_ascii=False, indent=1)
    trust = hashlib.sha256((key + meta_text).encode("utf-8")).hexdigest()
    Path(f"{prefix}.meta.json").write_bytes(meta_text.encode("utf-8"))
    Path(f"{prefix}.trusted").write_bytes(trust.encode("ascii"))


@requires_ci
def test_full_scope_reports_profile_and_skip_flags(tmp_path, ci_shims):
    root = _make_fixture(tmp_path, lock=True)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    uv_log = tmp_path / "uv-log.jsonl"
    env = _base_env(
        ci_shims,
        bash,
        FAKE_UV_LOG=str(uv_log),
        FAKE_UV_COVERAGE_PERCENT="80",
        FREEHAND_CHROME=sys.executable,
    )
    common = ("-SkipLaunch", "-TestWorkers", "1")

    fast = _run_ci(root, env, "-Fast", *common)
    assert fast.returncode == 0, fast.stdout + fast.stderr
    report = _load_report(root)
    _validate_report(report)
    assert report["profile"] == "Fast" and report["status"] == "ok"
    assert report["ci"]["passed"] is True and report["ci"]["full_scope"] is False
    stages = _stages(report)
    assert stages["test"]["status"] == "ok"
    for name in ("coverage", "browser", "security", "build", "launch"):
        assert stages[name]["status"] == "skip"
    assert "coverage" not in report["metrics"]

    warn_env = dict(env, FAKE_UV_COVERAGE_PERCENT="60")
    warn = _run_ci(root, warn_env, *common)
    assert warn.returncode == 0, warn.stdout + warn.stderr
    report = _load_report(root)
    _validate_report(report)
    assert report["profile"] == "Full" and report["status"] == "warn"
    assert report["ci"]["passed"] is True and report["ci"]["full_scope"] is True
    stages = _stages(report)
    assert stages["coverage"]["status"] == "warn"
    for name in ("browser", "security", "build"):
        assert stages[name]["status"] == "ok"
    assert report["metrics"]["coverage"]["status"] == "warn"

    full = _run_ci(root, env, *common)
    assert full.returncode == 0, full.stdout + full.stderr
    report = _load_report(root)
    _validate_report(report)
    assert report["profile"] == "Full" and report["status"] == "ok"
    assert report["ci"]["passed"] is True and report["ci"]["full_scope"] is True
    assert report["ci"]["flags"]["SkipLaunch"] is True
    stages = _stages(report)
    assert stages["test"]["status"] == "skip"
    assert stages["launch"]["status"] == "skip"
    assert stages["coverage"]["status"] == "ok"
    for name in ("browser", "security", "build"):
        assert stages[name]["status"] in ("ok", "cached")
    assert report["metrics"]["coverage"]["status"] == "ok"

    for flag in ("-SkipCoverage", "-SkipBrowser", "-SkipSecurity", "-SkipBuild"):
        result = _run_ci(root, env, *common, flag)
        assert result.returncode == 0, result.stdout + result.stderr
        report = _load_report(root)
        _validate_report(report)
        assert report["status"] == "ok" and report["profile"] == "Full"
        assert report["ci"]["passed"] is True and report["ci"]["full_scope"] is False
        assert report["ci"]["flags"][flag[1:]] is True
        stages = _stages(report)
        assert stages[flag[len("-Skip") :].lower()]["status"] == "skip"
        if flag == "-SkipCoverage":
            assert stages["test"]["status"] == "ok"


@requires_ci
def test_separate_test_fast_and_full_stamps_never_clobber(tmp_path, ci_shims):
    root = _make_fixture(tmp_path)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    uv_log = tmp_path / "uv-log.jsonl"
    env = _base_env(
        ci_shims,
        bash,
        FAKE_UV_LOG=str(uv_log),
        FAKE_UV_COVERAGE_PERCENT="80",
    )
    cache = root / ".ci_cache"
    fast_prefix = cache / "test-fast"
    full_prefix = cache / "test"
    cov_prefix = cache / "coverage"
    common = ("-SkipLaunch", "-TestWorkers", "1")

    first = _run_ci(root, env, "-Fast", *common)
    assert first.returncode == 0, first.stdout + first.stderr
    assert _stages(_load_report(root))["test"]["status"] == "ok"
    fast_stamps = _stamp_bytes(fast_prefix)
    for ext in STAMP_EXTENSIONS:
        assert not Path(f"{full_prefix}.{ext}").exists()
        assert not Path(f"{cov_prefix}.{ext}").exists()

    full_test = _run_ci(
        root,
        env,
        *common,
        "-SkipBrowser",
        "-SkipBuild",
        "-SkipSecurity",
        "-SkipCoverage",
    )
    assert full_test.returncode == 0, full_test.stdout + full_test.stderr
    assert _stages(_load_report(root))["test"]["status"] == "ok"
    full_stamps = _stamp_bytes(full_prefix)
    assert full_stamps["sha256"] != fast_stamps["sha256"]
    assert full_stamps["trusted"] != fast_stamps["trusted"]
    assert _stamp_bytes(fast_prefix) == fast_stamps
    assert _uv_stage_count(uv_log, "test") == 2

    fast_cached = _run_ci(root, env, "-Fast", *common)
    assert fast_cached.returncode == 0, fast_cached.stdout + fast_cached.stderr
    assert _stages(_load_report(root))["test"]["status"] == "cached"
    assert _uv_stage_count(uv_log, "test") == 2
    assert _stamp_bytes(full_prefix) == full_stamps
    assert _stamp_bytes(fast_prefix) == fast_stamps

    measured = _run_ci(
        root,
        env,
        *common,
        "-SkipBrowser",
        "-SkipBuild",
        "-SkipSecurity",
    )
    assert measured.returncode == 0, measured.stdout + measured.stderr
    stages = _stages(_load_report(root))
    assert stages["test"]["status"] == "skip"
    assert stages["coverage"]["status"] == "ok"
    assert _stamp_bytes(full_prefix) == full_stamps
    assert _stamp_bytes(fast_prefix) == fast_stamps
    assert _uv_stage_count(uv_log, "test") == 2
    for ext in STAMP_EXTENSIONS:
        assert Path(f"{cov_prefix}.{ext}").is_file()

    cleaned = _run_ci(root, env, "-Fast", "-Clean", *common)
    assert cleaned.returncode == 0, cleaned.stdout + cleaned.stderr
    stages = _stages(_load_report(root))
    assert stages["test"]["status"] == "ok"
    assert stages["coverage"]["status"] == "skip"
    assert _uv_stage_count(uv_log, "test") == 3
    for ext in STAMP_EXTENSIONS:
        assert Path(f"{fast_prefix}.{ext}").is_file()
        assert not Path(f"{full_prefix}.{ext}").exists()
        assert not Path(f"{cov_prefix}.{ext}").exists()


@requires_ci
def test_trusted_test_and_coverage_cache_require_full_scope(tmp_path, ci_shims):
    root = _make_fixture(tmp_path)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    uv_log = tmp_path / "uv-log.jsonl"
    env = _base_env(
        ci_shims,
        bash,
        FAKE_UV_LOG=str(uv_log),
        FAKE_UV_COVERAGE_PERCENT="80",
    )
    cache = root / ".ci_cache"

    def assert_full_scope_cache(
        stage: str, prefix_name: str, base_args: tuple[str, ...]
    ) -> None:
        prefix = cache / prefix_name
        key = Path(f"{prefix}.sha256").read_text(encoding="utf-8")
        meta_path = Path(f"{prefix}.meta.json")
        clean_meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert clean_meta["details"]["cache_scope"] == "full"

        # * Control: a valid caller-computed signature with full scope replays from cache.
        _write_trusted_meta(prefix, key, clean_meta)
        control = _run_ci(root, env, *base_args)
        assert control.returncode == 0, control.stdout + control.stderr
        assert _stages(_load_report(root))[stage]["status"] == "cached"
        assert _uv_stage_count(uv_log, stage) == 1

        for mode in ("partial", "missing"):
            meta = copy.deepcopy(clean_meta)
            if mode == "partial":
                meta["details"]["cache_scope"] = "partial"
            else:
                del meta["details"]["cache_scope"]
            _write_trusted_meta(prefix, key, meta)
            assert Path(f"{prefix}.sha256").read_text(encoding="utf-8") == key
            before = _uv_stage_count(uv_log, stage)
            rerun = _run_ci(root, env, *base_args)
            assert rerun.returncode == 0, rerun.stdout + rerun.stderr
            stage_report = _stages(_load_report(root))[stage]
            assert stage_report["status"] == "ok"
            assert stage_report["details"]["cache_scope"] == "full"
            assert _uv_stage_count(uv_log, stage) == before + 1

    fast_args = ("-Fast", "-SkipLaunch", "-TestWorkers", "1")
    fast = _run_ci(root, env, *fast_args)
    assert fast.returncode == 0, fast.stdout + fast.stderr
    fast_stage = _stages(_load_report(root))["test"]
    assert fast_stage["status"] == "ok"
    assert fast_stage["details"]["cache_scope"] == "full"
    assert_full_scope_cache("test", "test-fast", fast_args)

    cov_args = (
        "-SkipLaunch",
        "-SkipBrowser",
        "-SkipSecurity",
        "-SkipBuild",
        "-TestWorkers",
        "1",
    )
    measured = _run_ci(root, env, *cov_args)
    assert measured.returncode == 0, measured.stdout + measured.stderr
    measured_stages = _stages(_load_report(root))
    assert measured_stages["test"]["status"] == "skip"
    assert measured_stages["coverage"]["status"] == "ok"
    assert measured_stages["coverage"]["details"]["cache_scope"] == "full"
    assert_full_scope_cache("coverage", "coverage", cov_args)


@requires_ci
def test_coverage_stage_reports_and_replays_test_counts(tmp_path, ci_shims):
    root = _make_fixture(tmp_path)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    uv_log = tmp_path / "uv-log.jsonl"
    env = _base_env(
        ci_shims,
        bash,
        FAKE_UV_LOG=str(uv_log),
        FAKE_UV_COVERAGE_PERCENT="80",
    )
    args = (
        "-SkipLaunch",
        "-SkipBrowser",
        "-SkipSecurity",
        "-SkipBuild",
        "-TestWorkers",
        "1",
    )

    first = _run_ci(root, env, *args)
    assert first.returncode == 0, first.stdout + first.stderr
    report1 = _load_report(root)
    _validate_report(report1)
    assert report1["status"] == "ok" and report1["ci"]["passed"] is True
    stages1 = _stages(report1)
    assert stages1["test"]["status"] == "skip"
    assert stages1["coverage"]["status"] == "ok"
    assert report1["metrics"]["coverage"]["status"] == "ok"
    details = stages1["coverage"]["details"]
    assert details["cache_scope"] == "full"
    counts = report1["metrics"]["test_counts"]
    assert counts == details["counts"]
    assert counts["failed"] == 0 and counts["passed"] == counts["total"] > 0

    second = _run_ci(root, env, *args)
    assert second.returncode == 0, second.stdout + second.stderr
    report2 = _load_report(root)
    _validate_report(report2)
    stages2 = _stages(report2)
    assert stages2["test"]["status"] == "skip"
    assert stages2["coverage"]["status"] == "cached"
    assert report2["metrics"]["test_counts"] == counts
    assert report2["metrics"]["coverage"] == report1["metrics"]["coverage"]
    assert _uv_stage_count(uv_log, "coverage") == 1


def _mc2_load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # * Execute without registering in sys.modules so xdist workers never share or leak module state.
    spec.loader.exec_module(module)
    return module


def _mc2_duration_module():
    return _mc2_load_module(
        "_mc2_duration_plugin_under_test",
        ROOT / "tools" / "ci" / "duration_plugin.py",
    )


def _mc2_write_junit(
    path: Path,
    *,
    tests: int,
    failures: int = 0,
    errors: int = 0,
    skipped: int = 0,
) -> None:
    cases = []
    for index in range(tests):
        child = "<skipped/>" if index < skipped else ""
        cases.append(f'<testcase name="t{index}">{child}</testcase>')
    xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<testsuites><testsuite name="s" tests="{tests}" failures="{failures}" '
        f'errors="{errors}" skipped="{skipped}">{"".join(cases)}</testsuite></testsuites>'
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(xml, encoding="utf-8")


def _mc2_uv_entries(log_path: Path, offset: int = 0) -> list[list[str]]:
    if not log_path.is_file():
        return []
    lines = [
        line
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return [json.loads(line) for line in lines[offset:]]


def test_duration_history_window_median_subtract_and_prune(tmp_path):
    mod = _mc2_duration_module()
    cache = tmp_path / "cache"
    cache.mkdir()
    report_path = tmp_path / "report.json"
    samples_file = cache / "test_duration_samples.json"
    durations_file = cache / "test_durations.json"

    node_a = "tests/test_a.py::test_alpha"
    node_b = "tests/test_b.py::test_beta"
    node_c = "tests/test_c.py::test_gamma"
    ghost = "tests/ghost.py::test_ghost"

    # * Elapsed, startup, retained samples and lower median. Run six evicts the clamped first sample.
    observations_a = [
        (2.0, 5.0, [0.0], 0.0),
        (2.25, 1.0, [0.0, 1.25], 0.0),
        (4.75, 1.0, [0.0, 1.25, 3.75], 1.25),
        (11.5, 1.0, [0.0, 1.25, 3.75, 10.5], 1.25),
        (3.5, 1.0, [0.0, 1.25, 3.75, 10.5, 2.5], 2.5),
        (9.0, 1.0, [1.25, 3.75, 10.5, 2.5, 8.0], 3.75),
    ]
    for run_index, (seconds, startup, expected_a, median_a) in enumerate(
        observations_a, start=1
    ):
        timings = {node_a: seconds}
        # * Ghost appears only in starts, never in durations; B appears in first three runs.
        starts = {node_a: startup, ghost: 42.0}
        has_b = run_index <= 3
        if has_b:
            b_seconds, b_startup = [(4.0, 1.5), (5.0, None), (3.0, 1.0)][run_index - 1]
            timings[node_b] = b_seconds
            if b_startup is not None:
                starts[node_b] = b_startup
        report_path.write_text(
            json.dumps({"durations": timings, "worker_start_setup": starts}),
            encoding="utf-8",
        )
        mod.update_history(cache, report_path, full=True)

        samples_doc = json.loads(samples_file.read_text(encoding="utf-8"))
        durations_doc = json.loads(durations_file.read_text(encoding="utf-8"))
        assert set(samples_doc) == {"format", "version", "samples"}
        assert samples_doc["format"] == "freehand-test-duration-samples"
        assert type(samples_doc["version"]) is int and samples_doc["version"] == 1
        assert set(durations_doc) == {"format", "version", "durations"}
        assert durations_doc["format"] == "freehand-test-durations"
        assert type(durations_doc["version"]) is int and durations_doc["version"] == 1

        assert ghost not in samples_doc["samples"]
        assert ghost not in durations_doc["durations"]
        assert samples_doc["samples"][node_a] == expected_a
        assert durations_doc["durations"][node_a] == median_a

        if run_index == 3:
            assert samples_doc["samples"][node_b] == [2.5, 5.0, 2.0]
            assert durations_doc["durations"][node_b] == 2.5
        if run_index == 6:
            assert node_b not in samples_doc["samples"]
            assert node_b not in durations_doc["durations"]
        if not has_b:
            assert node_b not in samples_doc["samples"]

    # * Re-seed B, then a partial (full=False) merge keeps B's history while updating A and adding C.
    report_path.write_text(
        json.dumps(
            {
                "durations": {node_a: 6.0, node_b: 4.0},
                "worker_start_setup": {node_a: 1.0, node_b: 1.0},
            }
        ),
        encoding="utf-8",
    )
    mod.update_history(cache, report_path, full=True)
    assert json.loads(samples_file.read_text(encoding="utf-8"))["samples"] == {
        node_a: [3.75, 10.5, 2.5, 8.0, 5.0],
        node_b: [3.0],
    }

    report_path.write_text(
        json.dumps(
            {
                "durations": {node_a: 11.0, node_c: 6.5},
                "worker_start_setup": {node_a: 1.0},
            }
        ),
        encoding="utf-8",
    )
    mod.update_history(cache, report_path, full=False)
    samples_doc = json.loads(samples_file.read_text(encoding="utf-8"))["samples"]
    durations_doc = json.loads(durations_file.read_text(encoding="utf-8"))["durations"]
    assert samples_doc == {
        node_a: [10.5, 2.5, 8.0, 5.0, 10.0],
        node_b: [3.0],
        node_c: [6.5],
    }
    assert durations_doc == {node_a: 8.0, node_b: 3.0, node_c: 6.5}

    # * Empty timings or non-dict worker_start_setup return without touching existing caches.
    unchanged = (samples_file.read_bytes(), durations_file.read_bytes())
    for bad_payload in (
        {"durations": {}, "worker_start_setup": {}},
        {"durations": {node_a: 5.0}, "worker_start_setup": []},
        {"durations": {node_a: 5.0}, "worker_start_setup": None},
        {"durations": {node_a: 5.0}, "worker_start_setup": "bad"},
    ):
        report_path.write_text(json.dumps(bad_payload), encoding="utf-8")
        mod.update_history(cache, report_path, full=True)
        assert (samples_file.read_bytes(), durations_file.read_bytes()) == unchanged


def test_duration_history_fails_safe_on_invalid_or_unreadable(
    tmp_path, monkeypatch, ci_build_module
):
    monkeypatch.delitem(sys.modules, "duration_plugin", raising=False)
    mod = _mc2_duration_module()
    cache = tmp_path / "cache"
    cache.mkdir()
    durations_file = cache / "test_durations.json"
    samples_file = cache / "test_duration_samples.json"
    report_path = tmp_path / "durations_report.json"

    dur_schema = "freehand-test-durations"
    samp_schema = "freehand-test-duration-samples"

    def doc(schema: str, version=1, values=None, key_override=None):
        key = key_override or ("durations" if schema == dur_schema else "samples")
        payload = {
            "format": schema,
            "version": version,
            key: {} if values is None else values,
        }
        return json.dumps(payload)

    invalid_durations = [
        ("broken-json", "{bad"),
        ("empty", ""),
        ("root-list", "[]"),
        ("root-null", "null"),
        ("root-string", '"text"'),
        (
            "wrong-format",
            json.dumps({"format": "other", "version": 1, "durations": {}}),
        ),
        ("missing-format", json.dumps({"version": 1, "durations": {}})),
        ("version-2", doc(dur_schema, version=2)),
        ("version-0", doc(dur_schema, version=0)),
        ("version-true", doc(dur_schema, version=True)),
        ("version-str", doc(dur_schema, version="1")),
        ("version-float", doc(dur_schema, version=1.0)),
        ("version-missing", json.dumps({"format": dur_schema, "durations": {}})),
        ("values-list", doc(dur_schema, values=[])),
        (
            "values-null",
            json.dumps({"format": dur_schema, "version": 1, "durations": None}),
        ),
        ("negative", doc(dur_schema, values={"n": -1})),
        ("negative-float", doc(dur_schema, values={"n": -0.01})),
        ("bool-true", doc(dur_schema, values={"n": True})),
        ("bool-false", doc(dur_schema, values={"n": False})),
        ("string-value", doc(dur_schema, values={"n": "1"})),
        ("null-value", doc(dur_schema, values={"n": None})),
        ("list-value", doc(dur_schema, values={"n": [1]})),
        ("one-bad-poisons-all", doc(dur_schema, values={"ok": 1.5, "bad": -1})),
        (
            "nan",
            '{"format":"freehand-test-durations","version":1,"durations":{"n":NaN}}',
        ),
        (
            "infinity",
            '{"format":"freehand-test-durations","version":1,"durations":{"n":Infinity}}',
        ),
    ]
    for label, raw in invalid_durations:
        durations_file.write_text(raw, encoding="utf-8")
        assert mod._read(durations_file, dur_schema) == {}, (label, "durations")

    invalid_samples = [
        ("broken-json", "{bad"),
        ("root-list", "[1]"),
        ("root-null", "null"),
        ("wrong-format", json.dumps({"format": "other", "version": 1, "samples": {}})),
        ("version-2", doc(samp_schema, version=2)),
        ("version-true", doc(samp_schema, version=True)),
        ("version-str", doc(samp_schema, version="1")),
        ("version-float", doc(samp_schema, version=1.0)),
        ("version-missing", json.dumps({"format": samp_schema, "samples": {}})),
        ("samples-list-root-value", doc(samp_schema, values=[])),
        ("samples-string-root-value", doc(samp_schema, values="x")),
        ("len-0", doc(samp_schema, values={"n": []})),
        ("len-6", doc(samp_schema, values={"n": [1, 2, 3, 4, 5, 6]})),
        ("negative-item", doc(samp_schema, values={"n": [-1]})),
        ("bool-item", doc(samp_schema, values={"n": [True]})),
        ("string-item", doc(samp_schema, values={"n": ["1"]})),
        ("null-item", doc(samp_schema, values={"n": [None]})),
        ("scalar-instead-of-list", doc(samp_schema, values={"n": 1.5})),
        (
            "one-bad-list-poisons-all",
            doc(samp_schema, values={"ok": [1.0], "bad": [1, 2, 3, 4, 5, 6]}),
        ),
        (
            "nan-in-list",
            '{"format":"freehand-test-duration-samples","version":1,"samples":{"n":[NaN]}}',
        ),
    ]
    for label, raw in invalid_samples:
        samples_file.write_text(raw, encoding="utf-8")
        assert mod._read(samples_file, samp_schema) == {}, (label, "samples")

    # * Boundary valid values are accepted so validation is not blanket-rejecting everything.
    durations_file.write_text(
        doc(dur_schema, values={"zero": 0, "floatzero": 0.0, "v": 12.5}),
        encoding="utf-8",
    )
    samples_file.write_text(
        doc(samp_schema, values={"a": [0], "b": [1, 2, 3, 4, 5]}), encoding="utf-8"
    )
    assert mod._read(durations_file, dur_schema) == {
        "zero": 0,
        "floatzero": 0.0,
        "v": 12.5,
    }
    assert mod._read(samples_file, samp_schema) == {"a": [0], "b": [1, 2, 3, 4, 5]}
    missing = cache / "does_not_exist.json"
    assert mod._read(missing, dur_schema) == {}

    # * Recovery from corrupt files: corrupt samples discarded, corrupt durations rebuilt from samples.
    durations_file.write_text("{corrupt", encoding="utf-8")
    samples_file.write_text("[1, 2]", encoding="utf-8")
    report_path.write_text(
        json.dumps(
            {
                "durations": {"tests/a.py::t": 3.0, "tests/b.py::t": 4.0},
                "worker_start_setup": {"tests/a.py::t": 1.0},
            }
        ),
        encoding="utf-8",
    )
    mod.update_history(cache, report_path, full=False)
    assert json.loads(durations_file.read_text(encoding="utf-8")) == {
        "format": "freehand-test-durations",
        "version": 1,
        "durations": {"tests/a.py::t": 2.0, "tests/b.py::t": 4.0},
    }
    assert json.loads(samples_file.read_text(encoding="utf-8"))["samples"] == {
        "tests/a.py::t": [2.0],
        "tests/b.py::t": [4.0],
    }

    # * Corrupt derived durations file does not discard valid samples history on merge.
    durations_file.write_text("{corrupt-again", encoding="utf-8")
    report_path.write_text(
        json.dumps({"durations": {"tests/c.py::t": 6.0}, "worker_start_setup": {}}),
        encoding="utf-8",
    )
    mod.update_history(cache, report_path, full=False)
    rebuilt = json.loads(durations_file.read_text(encoding="utf-8"))["durations"]
    assert rebuilt == {"tests/a.py::t": 2.0, "tests/b.py::t": 4.0, "tests/c.py::t": 6.0}

    # * Unreadable (PermissionError) files must propagate from update_history and block ALL writes,
    # * while build._record_durations swallows the error and leaves bytes untouched.
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "durations_report.json").write_text(
        json.dumps({"durations": {"tests/a.py::t": 99.0}, "worker_start_setup": {}}),
        encoding="utf-8",
    )
    before_bytes = (durations_file.read_bytes(), samples_file.read_bytes())
    real_read_text = Path.read_text
    for target in (samples_file, durations_file):

        def deny_target(self, *args, _target=target, **kwargs):
            if self == _target:
                raise PermissionError(13, "Permission denied", str(self))
            return real_read_text(self, *args, **kwargs)

        with monkeypatch.context() as patcher:
            patcher.setattr(ci_build_module, "CACHE", cache)
            patcher.setattr(Path, "read_text", deny_target)
            with pytest.raises(PermissionError):
                mod.update_history(cache, report_path, full=False)
            assert ci_build_module._record_durations(scratch) is None
        assert (durations_file.read_bytes(), samples_file.read_bytes()) == before_bytes


def test_duration_order_keeps_worksteal_capacity_and_contracts():
    from types import SimpleNamespace

    mod = _mc2_duration_module()

    def make_items(count: int, per_module: int = 4):
        return [
            SimpleNamespace(nodeid=f"tests/test_{i // per_module}.py::test_{i}")
            for i in range(count)
        ]

    base_items = make_items(6)
    fake_history = {item.nodeid: 2.0 for item in base_items}

    # * Hook guards: serial controller (no workerinput), non-worksteal, <2 workers, empty history.
    guard_configs = [
        SimpleNamespace(),
        SimpleNamespace(
            workerinput={
                "ci_durations": fake_history,
                "ci_dist": "load",
                "workercount": 4,
            }
        ),
        SimpleNamespace(
            workerinput={
                "ci_durations": fake_history,
                "ci_dist": "no",
                "workercount": 4,
            }
        ),
        SimpleNamespace(
            workerinput={
                "ci_durations": fake_history,
                "ci_dist": "worksteal",
                "workercount": 1,
            }
        ),
        SimpleNamespace(
            workerinput={
                "ci_durations": fake_history,
                "ci_dist": "worksteal",
                "workercount": 0,
            }
        ),
        SimpleNamespace(
            workerinput={
                "ci_durations": {},
                "ci_dist": "worksteal",
                "workercount": 4,
            }
        ),
        # * Malformed history raises inside _order; hook must catch and leave items intact.
        SimpleNamespace(
            workerinput={"ci_durations": 123, "ci_dist": "worksteal", "workercount": 4}
        ),
        SimpleNamespace(
            workerinput={
                "ci_durations": {item.nodeid: "bad" for item in base_items},
                "ci_dist": "worksteal",
                "workercount": 4,
            }
        ),
    ]
    for cfg in guard_configs:
        items = list(base_items)
        ref = list(items)
        mod.pytest_collection_modifyitems(cfg, items)
        assert items == ref and all(a is b for a, b in zip(items, ref))

    # * Empty history returns the exact same list object unchanged from _order.
    assert mod._order(base_items, {}, 3) is base_items

    # * Bijection, object identity preservation, non-mutation, and determinism across shapes.
    for n_items, workers in [
        (4, 1),
        (3, 8),
        (10, 3),
        (200, 16),
        (4, 4),
        (1, 8),
        (0, 3),
    ]:
        items = make_items(n_items)
        nodes = [item.nodeid for item in items]
        ids = [id(item) for item in items]
        history = {nid: float((idx * 37) % 13) + 0.5 for idx, nid in enumerate(nodes)}
        out = mod._order(items, history, workers)
        out_repeat = mod._order(list(items), history, workers)
        assert len(out) == n_items
        assert sorted(x.nodeid for x in out) == sorted(nodes)
        assert sorted(id(x) for x in out) == sorted(ids)
        assert [x.nodeid for x in items] == nodes
        assert [x.nodeid for x in out] == [x.nodeid for x in out_repeat]

    # * Spec-derived worksteal capacity + LPT example:
    # * total=3, workers=2 -> chunk capacities remaining//2=1 then 2//1=2 -> [1, 2].
    # * heavy item (20s) fills chunk 0; light items (1s each, total 2 <= fair share 11) fill chunk 1 in order.
    light0 = SimpleNamespace(nodeid="tests/light.py::test_0")
    light1 = SimpleNamespace(nodeid="tests/light.py::test_1")
    heavy0 = SimpleNamespace(nodeid="tests/heavy.py::test_0")
    items = [light0, light1, heavy0]
    history = {light0.nodeid: 1.0, light1.nodeid: 1.0, heavy0.nodeid: 20.0}

    ordered = mod._order(items, history, 2)
    assert [ordered[:1], ordered[1:]] == [[heavy0], [light0, light1]]

    # * Two differently weighted modules per bin: heavier module precedes lighter inside its chunk.
    # * Original order [m2(2), h2(8), m1(3), h1(10)] -> LPT into capacity [2, 2] gives chunks [h1, m2] and [h2, m1].
    nids = ["tests/m2.py::t", "tests/h2.py::t", "tests/m1.py::t", "tests/h1.py::t"]
    weights4 = [2.0, 8.0, 3.0, 10.0]
    items4 = [SimpleNamespace(nodeid=nid) for nid in nids]
    history4 = dict(zip(nids, weights4))
    ordered4 = mod._order(items4, history4, 2)
    expected4 = [nids[3], nids[0], nids[1], nids[2]]
    assert [x.nodeid for x in ordered4] == expected4
    chunk0, chunk1 = ordered4[:2], ordered4[2:]
    assert [x.nodeid for x in chunk0] == [nids[3], nids[0]]
    assert [x.nodeid for x in chunk1] == [nids[1], nids[2]]

    # * Through the real hook entry point with workerinput on worksteal >=2 workers.
    hook_items = [light0, light1, heavy0]
    mod.pytest_collection_modifyitems(
        SimpleNamespace(
            workerinput={
                "ci_durations": history,
                "ci_dist": "worksteal",
                "workercount": 2,
            }
        ),
        hook_items,
    )
    assert [x.nodeid for x in hook_items] == [
        heavy0.nodeid,
        light0.nodeid,
        light1.nodeid,
    ]


def test_duration_options_probe_failure_and_bad_report_do_not_fail_ci(
    tmp_path, monkeypatch, ci_build_module
):
    build = ci_build_module
    monkeypatch.delitem(sys.modules, "duration_plugin", raising=False)
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setattr(build, "CACHE", cache)
    monkeypatch.delenv("FREEHAND_CI_DURATION_ORDERING", raising=False)
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    duration_keys = (
        "FREEHAND_CI_DURATION_REPORT",
        "FREEHAND_CI_DURATION_HISTORY",
        "FREEHAND_CI_DURATION_ORDERING",
    )

    # * Probe rc=4 -> no plugin options and no duration env vars injected.
    def invoke_rc4(command, **kwargs):
        return subprocess.CompletedProcess(command, 4, stdout=b"", stderr=b"")

    monkeypatch.setattr(build, "_invoke", invoke_rc4)
    env = {}
    assert build._duration_options(env, scratch) == []
    assert all(key not in env for key in duration_keys)

    # * Probe timeout / OSError -> caught, returns [], no env mutation.
    for exc in (
        subprocess.TimeoutExpired(["uv", "pytest"], 60),
        OSError("spawn failed"),
    ):

        def invoke_raise(command, _exc=exc, **kwargs):
            raise _exc

        monkeypatch.setattr(build, "_invoke", invoke_raise)
        env = {}
        assert build._duration_options(env, scratch) == []
        assert all(key not in env for key in duration_keys)

    # * Probe rc=0 -> options and env reflect feature flag default and host override.
    monkeypatch.setattr(
        build,
        "_invoke",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 0, b"", b""),
    )
    monkeypatch.setattr(build, "DURATION_ORDERING_ENABLED", False)
    env = {}
    assert build._duration_options(env, scratch) == ["-p", "duration_plugin"]
    assert env["FREEHAND_CI_DURATION_REPORT"] == str(scratch / "durations_report.json")
    assert env["FREEHAND_CI_DURATION_HISTORY"] == str(cache / "test_durations.json")
    assert env["FREEHAND_CI_DURATION_ORDERING"] == "0"

    monkeypatch.setattr(build, "DURATION_ORDERING_ENABLED", True)
    env = {}
    assert build._duration_options(env, scratch) == ["-p", "duration_plugin"]
    assert env["FREEHAND_CI_DURATION_ORDERING"] == "1"

    monkeypatch.setenv("FREEHAND_CI_DURATION_ORDERING", "1")
    monkeypatch.setattr(build, "DURATION_ORDERING_ENABLED", False)
    env = {}
    assert build._duration_options(env, scratch) == ["-p", "duration_plugin"]
    assert env["FREEHAND_CI_DURATION_ORDERING"] == "1"

    monkeypatch.setenv("FREEHAND_CI_DURATION_ORDERING", "0")
    monkeypatch.setattr(build, "DURATION_ORDERING_ENABLED", True)
    env = {}
    assert build._duration_options(env, scratch) == ["-p", "duration_plugin"]
    assert env["FREEHAND_CI_DURATION_ORDERING"] == "0"

    # * _record_durations: missing report is a no-op and creates no history files.
    empty_scratch = tmp_path / "empty-scratch"
    empty_scratch.mkdir()
    assert build._record_durations(empty_scratch) is None
    assert not (cache / "test_durations.json").exists()
    assert not (cache / "test_duration_samples.json").exists()

    # * Seed valid history, then feed bad reports: never raises and never alters existing history.
    valid_report = empty_scratch / "durations_report.json"
    valid_report.write_text(
        json.dumps({"durations": {"tests/a.py::t": 2.5}, "worker_start_setup": {}}),
        encoding="utf-8",
    )
    assert build._record_durations(empty_scratch) is None
    durations_path = cache / "test_durations.json"
    samples_path = cache / "test_duration_samples.json"
    assert durations_path.is_file() and samples_path.is_file()
    snapshot = (durations_path.read_bytes(), samples_path.read_bytes())

    bad_reports = [
        "{not valid json",
        json.dumps({"worker_start_setup": {}}),
        json.dumps({"durations": {"tests/a.py::t": 1.0}, "worker_start_setup": []}),
        json.dumps({"durations": {"tests/a.py::t": -3}, "worker_start_setup": {}}),
        json.dumps({"durations": [], "worker_start_setup": {}}),
    ]
    for raw in bad_reports:
        valid_report.write_text(raw, encoding="utf-8")
        assert build._record_durations(empty_scratch) is None
        assert (durations_path.read_bytes(), samples_path.read_bytes()) == snapshot

    # * Valid report after failures still records normally.
    valid_report.write_text(
        json.dumps({"durations": {"tests/z.py::t": 1.5}, "worker_start_setup": {}}),
        encoding="utf-8",
    )
    assert build._record_durations(empty_scratch) is None
    updated = json.loads(durations_path.read_text(encoding="utf-8"))["durations"]
    assert updated.get("tests/z.py::t") == 1.5


def test_suite_metrics_and_counts_failure_matrix(
    tmp_path, monkeypatch, ci_build_module
):
    build = ci_build_module
    monkeypatch.delitem(sys.modules, "duration_plugin", raising=False)
    monkeypatch.setattr(build, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(build, "COVERAGE", tmp_path / "cov-out")
    monkeypatch.setattr(
        build,
        "config",
        lambda: {
            "line_limit": 120,
            "coverage": {
                "source": "src/freehand",
                "warn_percent": 75.0,
                "fail_percent": 60.0,
            },
        },
    )
    # * Avoid SetConsoleCtrlHandler mutation on the shared xdist worker process.
    if WINDOWS:
        monkeypatch.setattr(
            "freehand.runtime.winprocess.enable_cli_interrupt", lambda: None
        )

    def run_case(
        label: str,
        stage: str,
        *,
        pytest_rc: int,
        junit=None,
        coverage_percent: float = 80.0,
        workers: int = 2,
    ):
        scratch = tmp_path / label
        scratch.mkdir()
        pytest_commands = []

        def fake_run(command, **kwargs):
            args = [str(part) for part in command]
            if "coverage" in args and "json" in args:
                out = Path(args[args.index("-o") + 1])
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(
                    json.dumps(
                        {
                            "totals": {
                                "percent_covered": coverage_percent,
                                "num_statements": 100,
                            }
                        }
                    ),
                    encoding="utf-8",
                )
            return ""

        def fake_invoke(command, **kwargs):
            args = [str(part) for part in command]
            junit_args = [
                a.split("=", 1)[1] for a in args if a.startswith("--junitxml=")
            ]
            if "--version" in args:
                # * Probe leaves probe.xml on disk: must never be read as suite JUnit.
                for target in junit_args:
                    _mc2_write_junit(Path(target), tests=1)
                return subprocess.CompletedProcess(command, 0, b"", b"")
            pytest_commands.append(args)
            for target in junit_args:
                target_path = Path(target)
                if junit is not None:
                    _mc2_write_junit(target_path, **junit)
                elif target_path.exists():
                    target_path.unlink()
            return subprocess.CompletedProcess(command, pytest_rc, b"", b"")

        monkeypatch.setattr(build, "run", fake_run)
        monkeypatch.setattr(build, "_invoke", fake_invoke)
        result = build.suite(stage, workers=workers, scratch=scratch)
        assert len(pytest_commands) == 1, label
        cmd = pytest_commands[0]
        assert not any(a == "--shard" or a.startswith("--shard=") for a in cmd), label
        if workers > 1:
            assert "-n" in cmd and cmd[cmd.index("-n") + 1] == str(workers), label
            assert "--dist" in cmd and cmd[cmd.index("--dist") + 1] == "worksteal", (
                label
            )
        return result

    # * (a) Passing xdist run with skips -> exact passed/failed/skipped counts and runner details.
    ok = run_case(
        "case-a",
        "test",
        pytest_rc=0,
        junit={"tests": 3, "failures": 0, "errors": 0, "skipped": 1},
    )
    assert ok["status"] == "ok"
    assert ok["metrics"]["test_counts"] == {
        "total": 3,
        "passed": 2,
        "failed": 0,
        "skipped": 1,
    }
    assert ok["details"]["counts"] == ok["metrics"]["test_counts"]
    assert ok["details"]["workers"] == 2
    assert ok["details"]["runner"] == "pytest-xdist"
    assert ok["details"]["cache_scope"] == "full"

    # * (b) Failing pytest exit + failures/errors in JUnit -> counted failed, never counted passed.
    failed = run_case(
        "case-b",
        "test",
        pytest_rc=1,
        junit={"tests": 3, "failures": 1, "errors": 0, "skipped": 0},
    )
    assert failed["status"] == "fail"
    assert failed["metrics"]["test_counts"] == {
        "total": 3,
        "passed": 2,
        "failed": 1,
        "skipped": 0,
    }
    assert "coverage" not in failed["metrics"]

    both_bad = run_case(
        "case-b2",
        "test",
        pytest_rc=1,
        junit={"tests": 4, "failures": 1, "errors": 1, "skipped": 1},
    )
    assert both_bad["status"] == "fail"
    assert both_bad["metrics"]["test_counts"] == {
        "total": 4,
        "passed": 1,
        "failed": 2,
        "skipped": 1,
    }

    # * (c) pytest rc=0 but no JUnit result file (probe.xml present) -> fail mentioning JUnit.
    missing_junit = run_case("case-c", "test", pytest_rc=0, junit=None)
    assert missing_junit["status"] == "fail"
    assert "junit" in missing_junit["note"].lower()
    assert "test_counts" not in missing_junit["metrics"]

    # * (d) Coverage run failing tests omits metrics.coverage but keeps counts and percent details.
    cov_failed = run_case(
        "case-d",
        "coverage",
        pytest_rc=1,
        junit={"tests": 3, "failures": 1, "errors": 0, "skipped": 0},
        coverage_percent=80.0,
    )
    assert cov_failed["status"] == "fail"
    assert cov_failed["metrics"]["test_counts"]["failed"] == 1
    assert "coverage" not in cov_failed["metrics"]
    assert cov_failed["details"]["coverage_percent"] == 80.0
    assert cov_failed["details"]["percent_covered"] == 80.0
    assert (build.COVERAGE / "coverage.json").is_file()

    # * Threshold boundaries on passing tests: warn and floor-fail both publish metrics.coverage.
    warn = run_case(
        "case-e-warn",
        "coverage",
        pytest_rc=0,
        junit={"tests": 3, "failures": 0, "errors": 0, "skipped": 0},
        coverage_percent=74.99,
    )
    assert warn["status"] == "warn"
    assert warn["metrics"]["coverage"] == {"status": "warn", "lines_percent": 74.99}
    assert warn["metrics"]["test_counts"]["failed"] == 0

    floor_fail = run_case(
        "case-e-fail",
        "coverage",
        pytest_rc=0,
        junit={"tests": 3, "failures": 0, "errors": 0, "skipped": 0},
        coverage_percent=59.99,
    )
    assert floor_fail["status"] == "fail"
    assert floor_fail["metrics"]["coverage"] == {
        "status": "fail",
        "lines_percent": 59.99,
    }
    assert floor_fail["metrics"]["test_counts"]["failed"] == 0


@requires_ci
def test_coverage_threshold_fail_and_warn_publish_metrics(tmp_path, ci_shims):
    root = _make_fixture(tmp_path)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    config = _default_config()
    config["coverage"] = {
        "source": "src/freehand",
        "warn_percent": 75.0,
        "fail_percent": 60.0,
    }
    _write_json(root / ".ci/config.json", config)

    env_fail = _base_env(
        ci_shims,
        bash,
        FAKE_UV_COVERAGE_PERCENT="59.99",
        FAKE_UV_COVERAGE_STATEMENTS="100",
    )
    result_fail, data_fail = _run_build_stage(
        root, tmp_path, "coverage", env_fail, extra=("--test-workers", "1")
    )
    assert result_fail.returncode == 1, result_fail.stdout + result_fail.stderr
    assert data_fail["status"] == "fail"
    assert data_fail["metrics"]["coverage"] == {
        "status": "fail",
        "lines_percent": 59.99,
    }
    assert data_fail["metrics"]["test_counts"]["failed"] == 0
    assert [issue["rule"] for issue in data_fail["issues"]] == ["below_fail"]

    env_warn = _base_env(
        ci_shims,
        bash,
        FAKE_UV_COVERAGE_PERCENT="74.99",
        FAKE_UV_COVERAGE_STATEMENTS="100",
    )
    result_warn, data_warn = _run_build_stage(
        root, tmp_path, "coverage", env_warn, extra=("--test-workers", "1")
    )
    assert result_warn.returncode == 0, result_warn.stdout + result_warn.stderr
    assert data_warn["status"] == "warn"
    assert data_warn["metrics"]["coverage"] == {
        "status": "warn",
        "lines_percent": 74.99,
    }
    assert data_warn["metrics"]["test_counts"]["failed"] == 0


@pytest.mark.parametrize("scenario", ["after_execute", "before_result"])
def test_monitor_failure_after_execute_preserves_result(
    tmp_path, monkeypatch, ci_build_module, scenario
):
    import contextlib

    build = ci_build_module
    monkeypatch.delitem(sys.modules, "duration_plugin", raising=False)
    result_json = tmp_path / "out" / "result.json"
    config_path = tmp_path / ".ci/config.json"
    _write_json(config_path, _default_config())
    monkeypatch.setattr(sys.modules["inputs"], "CONFIG", config_path)
    monkeypatch.setattr(build, "CACHE", tmp_path / ".ci_cache")
    monkeypatch.setattr(build, "COVERAGE", tmp_path / "coverage")
    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.chdir(build.ROOT)
    monkeypatch.setattr(
        sys, "argv", ["build.py", "--stage", "coverage", "--result", str(result_json)]
    )
    if WINDOWS:
        monkeypatch.setattr(
            "freehand.runtime.winprocess.enable_cli_interrupt", lambda: None
        )

    @contextlib.contextmanager
    def monitor():
        yield
        if scenario == "after_execute":
            raise RuntimeError("WINDOW_GUARD_FAILURE")

    duration_node = "tests/test_timing.py::test_sample"
    duration_reports = []

    def run_process(args, **kwargs):
        if "pytest" in args and "--version" not in args:
            if scenario == "before_result":
                raise OSError("PYTEST_START_FAILURE")
            for arg in args:
                if arg.startswith("--junitxml="):
                    _mc2_write_junit(Path(arg.split("=", 1)[1]), tests=3)
            report_env = kwargs["env"].get("FREEHAND_CI_DURATION_REPORT")
            assert report_env, "pytest environment lacks FREEHAND_CI_DURATION_REPORT"
            report_path = Path(report_env)
            report_path.write_text(
                json.dumps(
                    {
                        "durations": {duration_node: 6.25},
                        "worker_start_setup": {duration_node: 1.25},
                    }
                ),
                encoding="utf-8",
            )
            duration_reports.append(report_path)
        if "coverage" in args and "json" in args:
            _write_json(
                Path(args[args.index("-o") + 1]),
                {"totals": {"percent_covered": 50.0, "num_statements": 100}},
            )
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(build, "monitor", monitor)
    monkeypatch.setattr(subprocess, "run", run_process)
    assert build.main() == 1
    data = json.loads(result_json.read_text(encoding="utf-8"))
    assert data["status"] == "fail" and data["name"] == "coverage"
    if scenario == "after_execute":
        assert data["metrics"]["test_counts"] == {
            "total": 3,
            "passed": 3,
            "failed": 0,
            "skipped": 0,
        }
        assert "coverage" not in data["metrics"]
        assert "WINDOW_GUARD_FAILURE" in data["details"]["headless_error"]
        assert data["details"]["cache_scope"] == "full"
        assert data["details"]["coverage_percent"] == 50.0
        assert sorted(issue["rule"] for issue in data["issues"]) == [
            "below_warn",
            "check_failed",
        ]
    else:
        assert data["metrics"] == {}
        assert data["details"] == {}
        assert len(data["issues"]) >= 1
        assert "PYTEST_START_FAILURE" in data["note"]

    for issue in data["issues"]:
        assert isinstance(issue["language"], str) and issue["language"]
        assert issue["tool"] == "coverage"
        assert isinstance(issue["rule"], str) and issue["rule"]
        assert type(issue["count"]) is int and issue["count"] >= 1

    if scenario != "after_execute":
        return

    assert len(duration_reports) == 1
    durations_path = build.CACHE / "test_durations.json"
    samples_path = build.CACHE / "test_duration_samples.json"
    assert not durations_path.exists() and not samples_path.exists()

    seeded_samples = [1.0, 2.0, 3.0]
    _write_json(
        samples_path,
        {
            "format": "freehand-test-duration-samples",
            "version": 1,
            "samples": {duration_node: seeded_samples},
        },
    )
    _write_json(
        durations_path,
        {
            "format": "freehand-test-durations",
            "version": 1,
            "durations": {duration_node: 2.0},
        },
    )
    seeded_bytes = (durations_path.read_bytes(), samples_path.read_bytes())
    assert build.main() == 1
    assert (durations_path.read_bytes(), samples_path.read_bytes()) == seeded_bytes
    assert len(duration_reports) == 2

    @contextlib.contextmanager
    def clean_monitor():
        yield

    monkeypatch.setattr(build, "monitor", clean_monitor)
    assert build.main() == 0
    clean_data = json.loads(result_json.read_text(encoding="utf-8"))
    assert clean_data["status"] == "warn"
    assert clean_data["metrics"]["coverage"] == {
        "status": "warn",
        "lines_percent": 50.0,
    }
    # * 6.25 elapsed minus 1.25 startup appends 5.0; lower median of [1.0, 2.0, 3.0, 5.0] is 2.0.
    expected_samples = [1.0, 2.0, 3.0, 5.0]
    assert json.loads(samples_path.read_text(encoding="utf-8")) == {
        "format": "freehand-test-duration-samples",
        "version": 1,
        "samples": {duration_node: expected_samples},
    }
    assert json.loads(durations_path.read_text(encoding="utf-8")) == {
        "format": "freehand-test-durations",
        "version": 1,
        "durations": {duration_node: 2.0},
    }
    assert len(duration_reports) == 3


def _mc2_local_config_env(tmp_path: Path):
    root = _make_fixture(tmp_path, project_environment=False)
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    uv_shim = bin_dir / "uv_shim.py"
    uv_shim.write_text(UV_SHIM, encoding="utf-8")
    if WINDOWS:
        (bin_dir / "uv.cmd").write_text(
            f'@echo off\r\n"{sys.executable}" "{uv_shim}" %*\r\n', encoding="ascii"
        )
    else:
        uv = bin_dir / "uv"
        uv.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{uv_shim}" "$@"\n', encoding="utf-8"
        )
        uv.chmod(0o755)

    uv_log = tmp_path / "uv-log.jsonl"
    env = _clean_env()
    _set_env(env, "PATH", str(bin_dir) + os.pathsep + env.get("PATH", ""))
    _set_env(env, "UV_PROJECT_ENVIRONMENT", str(tmp_path / "definitely-missing-venv"))
    env["FAKE_UV_LOG"] = str(uv_log)
    env["PYTHONUTF8"] = "1"
    return root, env, uv_log


@requires_pwsh
def test_ci_local_config_rejects_invalid_before_storage_and_interpreter(tmp_path):
    root, env, uv_log = _mc2_local_config_env(tmp_path)
    cfg_path = root / ".ci.local.json"
    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    invalid_payloads = [
        ("malformed-json", "{not json"),
        ("non-object-array", "[1, 2]"),
        ("non-object-null", "null"),
        ("missing-schema-version", "{}"),
        ("schema-version-2", '{"schema_version": 2}'),
        ("schema-version-float", '{"schema_version": 1.0}'),
        ("schema-version-bool", '{"schema_version": true}'),
        ("schema-version-string", '{"schema_version": "1"}'),
        ("unknown-key", '{"schema_version": 1, "extra": 1}'),
        ("zero-width-key", '{"schema_version":1,"test\\u200b_workers":-1}'),
        (
            "duplicate-key",
            '{"schema_version":1,"test_workers":2,"test_workers":3}',
        ),
        (
            "escaped-duplicate-key",
            '{"schema_version":1,"test_workers":2,"test\\u005fworkers":3}',
        ),
        ("workers-0", '{"schema_version": 1, "test_workers": 0}'),
        ("workers-65", '{"schema_version": 1, "test_workers": 65}'),
        ("workers-true", '{"schema_version": 1, "test_workers": true}'),
        ("workers-float", '{"schema_version": 1, "test_workers": 1.0}'),
        ("workers-string", '{"schema_version": 1, "test_workers": "4"}'),
        ("workers-null", '{"schema_version": 1, "test_workers": null}'),
        ("workers-negative", '{"schema_version": 1, "test_workers": -1}'),
        ("linux-workers-0", '{"schema_version": 1, "linux_test_workers": 0}'),
        ("linux-cpus-65", '{"schema_version": 1, "linux_cpus": 65}'),
        ("linux-cpus-bool", '{"schema_version": 1, "linux_cpus": true}'),
        ("parallel-linux-string", '{"schema_version": 1, "parallel_linux": "true"}'),
        ("parallel-linux-number", '{"schema_version": 1, "parallel_linux": 1}'),
    ]

    def reset_config():
        if cfg_path.is_dir():
            shutil.rmtree(cfg_path)
        elif cfg_path.exists():
            cfg_path.unlink()

    for label, payload in invalid_payloads:
        reset_config()
        cfg_path.write_text(payload, encoding="utf-8")
        result = subprocess.run(
            [
                PWSH,
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(root / "ci.ps1"),
                "-Fast",
                "-SkipLaunch",
            ],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            creationflags=no_window,
        )
        assert result.returncode == 2, (label, result.stdout, result.stderr)
        assert cfg_path.name in result.stderr, (label, result.stderr)
        assert not (root / ".ci_cache").exists(), label
        assert not (root / ".enforcer").exists(), label
        assert not uv_log.exists(), label

    # * Directory at .ci.local.json is unreadable as a file -> rejected with exit 2.
    reset_config()
    cfg_path.mkdir()
    result = subprocess.run(
        [
            PWSH,
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(root / "ci.ps1"),
            "-Fast",
            "-SkipLaunch",
        ],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        creationflags=no_window,
    )
    assert result.returncode == 2, (result.stdout, result.stderr)
    assert cfg_path.name in result.stderr
    assert not (root / ".ci_cache").exists()
    assert not (root / ".enforcer").exists()
    assert not uv_log.exists()
    reset_config()


@requires_pwsh
def test_ci_local_config_build_ps1_help_and_valid_controls(tmp_path):
    root, env, uv_log = _mc2_local_config_env(tmp_path)
    cfg_path = root / ".ci.local.json"
    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    def run_script(script: Path, *args: str):
        return subprocess.run(
            [PWSH, "-NoProfile", "-NonInteractive", "-File", str(script), *args],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            creationflags=no_window,
        )

    cfg_path.write_text('{"schema_version": 99}', encoding="utf-8")
    direct = run_script(root / "tools" / "ci" / "build.ps1", "-Fast", "-SkipLaunch")
    assert direct.returncode == 2, (direct.stdout, direct.stderr)
    assert cfg_path.name in direct.stderr
    assert not (root / ".ci_cache").exists()
    assert not (root / ".enforcer").exists()
    assert not uv_log.exists()

    help_result = run_script(root / "ci.ps1", "-Help")
    assert help_result.returncode == 0, (help_result.stdout, help_result.stderr)
    assert "-TestWorkers" in help_result.stdout
    assert cfg_path.name not in help_result.stderr
    assert not (root / ".ci_cache").exists()
    assert not (root / ".enforcer").exists()
    assert not uv_log.exists()

    bom = b"\xef\xbb\xbf"
    valid_controls = [
        ("absent", None),
        ("bom", bom + b'{"schema_version":1,"test_workers":6}'),
        (
            "linux-future-keys",
            '{"schema_version":1,"linux_test_workers":6,"linux_cpus":8,"parallel_linux":true}',
        ),
        (
            "min-workers-1",
            '{"schema_version":1,"test_workers":1,"parallel_linux":false}',
        ),
        ("max-workers-64", '{"schema_version":1,"test_workers":64}'),
        ("schema-only", '{"schema_version":1}'),
    ]
    for label, payload in valid_controls:
        if payload is None:
            cfg_path.unlink(missing_ok=True)
        elif isinstance(payload, bytes):
            cfg_path.write_bytes(payload)
        else:
            cfg_path.write_text(payload, encoding="utf-8")
        # * Valid config reaches the missing-interpreter check (exit 1, never 2) without uv or storage.
        result = run_script(root / "ci.ps1", "-Fast", "-SkipLaunch")
        assert result.returncode == 1, (label, result.stdout, result.stderr)
        assert cfg_path.name not in result.stderr, (label, result.stderr)
        assert not (root / ".ci_cache").exists(), label
        assert not (root / ".enforcer").exists(), label
        assert not uv_log.exists(), label


@requires_ci
def test_test_workers_resolution_precedence_metrics_argv_and_cache(tmp_path, ci_shims):
    root = _make_fixture(tmp_path)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    uv_log = tmp_path / "uv-log.jsonl"
    env = _base_env(ci_shims, bash, FAKE_UV_LOG=str(uv_log))

    def run_fast(*extra: str):
        before_lines = len(_mc2_uv_entries(uv_log))
        before_test_runs = _uv_stage_count(uv_log, "test")
        proc = _run_ci(root, env, "-Fast", "-SkipLaunch", *extra)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        report = _load_report(root)
        _validate_report(report)
        entries = _mc2_uv_entries(uv_log, before_lines)
        suites = [
            argv
            for argv in entries
            if argv[:3] == ["run", "--no-sync", "pytest"] and "--suite=core" in argv
        ]
        runs_delta = _uv_stage_count(uv_log, "test") - before_test_runs
        return report, _stages(report), suites, runs_delta

    def assert_xdist_argv(sargs, selected: int):
        assert not any(a == "--shard" or a.startswith("--shard=") for a in sargs)
        assert "-p" in sargs and sargs[sargs.index("-p") + 1] == "duration_plugin"
        junits = [a.split("=", 1)[1] for a in sargs if a.startswith("--junitxml=")]
        assert len(junits) == 1 and Path(junits[0]).name == "junit.xml"
        if selected > 1:
            assert "-n" in sargs and sargs[sargs.index("-n") + 1] == str(selected)
            assert "--dist" in sargs and sargs[sargs.index("--dist") + 1] == "worksteal"
        else:
            assert "-n" not in sargs

    # 1. .ci.local.json test_workers=2, no CLI flag -> config source.
    _write_json(root / ".ci.local.json", {"schema_version": 1, "test_workers": 2})
    r1, s1, suites1, delta1 = run_fast()
    tw1 = r1["metrics"]["test_workers"]
    assert tw1["source"] == "config" and tw1["selected"] == 2 and tw1["requested"] == 0
    assert type(tw1["ram_cap"]) is int and tw1["ram_cap"] >= 1
    assert type(tw1["cpu_count"]) is int and tw1["cpu_count"] >= 1
    assert r1["ci"]["flags"]["TestWorkers"] == 0
    assert s1["test"]["status"] == "ok" and delta1 == 1
    assert s1["test"]["details"]["workers"] == 2
    assert s1["test"]["details"]["runner"] == "pytest-xdist"
    assert s1["test"]["details"]["cache_scope"] == "full"
    assert len(suites1) == 1
    assert_xdist_argv(suites1[0], 2)
    dirty0 = r1["ci"]["dirty"]
    assert type(dirty0) is bool

    probes = [
        argv
        for argv in _mc2_uv_entries(uv_log)
        if argv[:3] == ["run", "--no-sync", "pytest"] and "--version" in argv
    ]
    assert probes and "-p" in probes[-1] and "duration_plugin" in probes[-1]

    # 2. Unchanged repeat -> cached from stage stamp, pytest not invoked again.
    r2, s2, suites2, delta2 = run_fast()
    assert s2["test"]["status"] == "cached" and delta2 == 0 and suites2 == []
    assert r2["metrics"]["test_workers"]["selected"] == 2
    assert r2["metrics"]["test_workers"]["source"] == "config"

    # 3. Explicit -TestWorkers 0 forces default and ignores config test_workers=2.
    r3, s3, suites3, delta3 = run_fast("-TestWorkers", "0")
    tw3 = r3["metrics"]["test_workers"]
    assert tw3["source"] == "default" and tw3["requested"] == 0
    assert r3["ci"]["flags"]["TestWorkers"] == 0
    expected_default = max(1, min(8, tw3["cpu_count"], tw3["ram_cap"]))
    assert tw3["selected"] == expected_default
    assert 1 <= tw3["selected"] <= 64
    assert s3["test"]["details"]["workers"] == tw3["selected"]
    if tw3["selected"] != 2:
        assert s3["test"]["status"] == "ok" and delta3 == 1 and len(suites3) == 1
        assert_xdist_argv(suites3[0], tw3["selected"])
    expected_runner = "pytest" if expected_default == 1 else "pytest-xdist"
    assert s3["test"]["details"]["runner"] == expected_runner

    # 4. Config changed to 4 + explicit CLI 3 -> CLI wins (selected=3, requested=3).
    _write_json(root / ".ci.local.json", {"schema_version": 1, "test_workers": 4})
    r4, s4, _suites4, _delta4 = run_fast("-TestWorkers", "3")
    tw4 = r4["metrics"]["test_workers"]
    assert tw4["source"] == "cli" and tw4["requested"] == 3 and tw4["selected"] == 3
    assert r4["ci"]["flags"]["TestWorkers"] == 3
    assert s4["test"]["details"]["workers"] == 3
    assert s4["self-check"]["status"] == "cached" and s4["lint"]["status"] == "cached"
    assert r4["ci"]["dirty"] == dirty0

    # 5. Same explicit CLI 3 with unchanged config 4 -> cache HIT on selected=3 key.
    r5, s5, suites5, delta5 = run_fast("-TestWorkers", "3")
    assert s5["test"]["status"] == "cached" and delta5 == 0 and suites5 == []
    tw5 = r5["metrics"]["test_workers"]
    assert tw5["source"] == "cli" and tw5["selected"] == 3 and tw5["requested"] == 3
    assert s5["self-check"]["status"] == "cached" and s5["lint"]["status"] == "cached"
    assert r5["ci"]["dirty"] == dirty0

    # 6. Dropping CLI flag resolves config 4 -> test re-runs with -n 4; other stages stay cached.
    r6, s6, suites6, delta6 = run_fast()
    tw6 = r6["metrics"]["test_workers"]
    assert tw6["source"] == "config" and tw6["selected"] == 4 and tw6["requested"] == 0
    assert r6["ci"]["flags"]["TestWorkers"] == 0
    assert s6["test"]["status"] == "ok" and delta6 == 1
    assert s6["test"]["details"]["workers"] == 4
    assert s6["test"]["details"]["runner"] == "pytest-xdist"
    assert len(suites6) == 1
    assert_xdist_argv(suites6[0], 4)
    assert s6["self-check"]["status"] == "cached" and s6["lint"]["status"] == "cached"
    assert r6["ci"]["dirty"] == dirty0


@requires_ci
def test_test_workers_cli_boundaries_1_and_64(tmp_path, ci_shims):
    root = _make_fixture(tmp_path)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    uv_log = tmp_path / "uv-log.jsonl"
    env = _base_env(ci_shims, bash, FAKE_UV_LOG=str(uv_log))

    for requested in (64, 1):
        before_lines = len(_mc2_uv_entries(uv_log))
        proc = _run_ci(
            root, env, "-Fast", "-SkipLaunch", "-TestWorkers", str(requested)
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        report = _load_report(root)
        _validate_report(report)
        stages = _stages(report)
        tw = report["metrics"]["test_workers"]
        assert report["ci"]["flags"]["TestWorkers"] == requested
        assert tw["source"] == "cli" and tw["requested"] == requested
        assert tw["selected"] == requested
        assert type(tw["ram_cap"]) is int and tw["ram_cap"] >= 1
        assert stages["test"]["status"] == "ok"
        assert stages["test"]["details"]["workers"] == requested
        assert stages["test"]["details"]["runner"] == (
            "pytest-xdist" if requested > 1 else "pytest"
        )
        suites = [
            argv
            for argv in _mc2_uv_entries(uv_log, before_lines)
            if argv[:3] == ["run", "--no-sync", "pytest"] and "--suite=core" in argv
        ]
        assert len(suites) == 1
        sargs = suites[0]
        if requested > 1:
            assert "-n" in sargs and sargs[sargs.index("-n") + 1] == str(requested)
            assert "--dist" in sargs and sargs[sargs.index("--dist") + 1] == "worksteal"
        else:
            assert "-n" not in sargs and "--dist" not in sargs


@requires_windows_ci
def test_windows_browser_cache_ignores_test_workers(tmp_path, ci_shims):
    root = _make_fixture(tmp_path, lock=True)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    uv_log = tmp_path / "uv-log.jsonl"
    env = _base_env(
        ci_shims,
        bash,
        FAKE_UV_LOG=str(uv_log),
        FAKE_UV_COVERAGE_PERCENT="80",
        FREEHAND_CHROME=sys.executable,
    )
    common = ("-SkipLaunch", "-SkipCoverage", "-SkipSecurity", "-SkipBuild")

    first = _run_ci(root, env, *common, "-TestWorkers", "2")
    assert first.returncode == 0, first.stdout + first.stderr
    report1 = _load_report(root)
    _validate_report(report1)
    stages1 = _stages(report1)
    assert stages1["browser"]["status"] == "ok"
    assert stages1["browser"]["details"]["workers"] == 1
    assert stages1["browser"]["details"]["runner"] == "pytest"
    assert stages1["test"]["status"] == "ok"
    assert stages1["test"]["details"]["workers"] == 2
    assert _uv_stage_count(uv_log, "browser") == 1
    assert _uv_stage_count(uv_log, "test") == 1

    second = _run_ci(root, env, *common, "-TestWorkers", "3")
    assert second.returncode == 0, second.stdout + second.stderr
    report2 = _load_report(root)
    _validate_report(report2)
    stages2 = _stages(report2)
    assert stages2["browser"]["status"] == "cached"
    assert stages2["browser"]["details"]["workers"] == 1
    assert stages2["browser"]["details"]["runner"] == "pytest"
    assert _uv_stage_count(uv_log, "browser") == 1
    assert stages2["test"]["status"] == "ok"
    assert stages2["test"]["details"]["workers"] == 3
    assert stages2["test"]["details"]["runner"] == "pytest-xdist"
    assert _uv_stage_count(uv_log, "test") == 2
    assert report2["metrics"]["test_workers"]["selected"] == 3
    assert report2["ci"]["flags"]["TestWorkers"] == 3


@requires_ci
def test_self_check_psa_cache_hit_keeps_other_checks_and_clean_drops_cache(
    tmp_path, ci_shims
):
    root = _make_fixture(tmp_path)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    env = _base_env(ci_shims, bash)
    cache = root / ".ci_cache"
    psa_file = cache / "psa_cache.json"
    meta_file = cache / "self-check.meta.json"

    def read_psa():
        data = json.loads(psa_file.read_text(encoding="utf-8"))
        assert set(data) == {"key", "status"}
        assert data["status"] == "ok"
        assert isinstance(data["key"], str)
        assert re.fullmatch(r"[0-9a-f]{64}", data["key"]) is not None
        return data

    first = _run_ci(root, env, "-Fast", "-SkipLaunch")
    assert first.returncode == 0, first.stdout + first.stderr
    stages1 = _stages(_load_report(root))
    assert stages1["self-check"]["status"] == "ok"
    assert stages1["self-check"]["details"]["psa_cache"] == "miss"
    psa1 = read_psa()
    meta1 = json.loads(meta_file.read_text(encoding="utf-8"))
    assert meta1["details"]["psa_cache"] == "miss"

    # * -NoCache bypasses the stage stamp so build.py self-check runs again and hits PSA sub-cache.
    second = _run_ci(root, env, "-NoCache", "-Fast", "-SkipLaunch")
    assert second.returncode == 0, second.stdout + second.stderr
    stages2 = _stages(_load_report(root))
    assert stages2["self-check"]["status"] == "ok"
    assert stages2["self-check"]["details"]["psa_cache"] == "hit"
    meta2 = json.loads(meta_file.read_text(encoding="utf-8"))
    assert meta2["details"]["psa_cache"] == "hit"
    assert read_psa() == psa1

    # * PSA cache hit must NOT bypass non-PowerShell checks (.vscode/settings.json validation).
    settings_path = root / ".vscode" / "settings.json"
    settings_bytes = settings_path.read_bytes()
    settings = json.loads(settings_bytes.decode("utf-8"))
    settings["powershell.scriptAnalysis.enable"] = False
    _write_json(settings_path, settings)

    third = _run_ci(root, env, "-NoCache", "-Fast", "-SkipLaunch")
    assert third.returncode == 1, third.stdout + third.stderr
    report3 = _load_report(root)
    _validate_report(report3)
    stages3 = _stages(report3)
    assert report3["status"] == "fail"
    assert stages3["self-check"]["status"] == "fail"
    assert stages3["test"]["status"] == "skip"
    assert not (cache / "self-check.trusted").exists()
    assert read_psa() == psa1

    # * -Clean drops psa_cache.json -> next self-check executes PSA again (miss) and recreates it.
    settings_path.write_bytes(settings_bytes)
    fourth = _run_ci(root, env, "-Clean", "-Fast", "-SkipLaunch")
    assert fourth.returncode == 0, fourth.stdout + fourth.stderr
    stages4 = _stages(_load_report(root))
    assert stages4["self-check"]["status"] == "ok"
    assert stages4["self-check"]["details"]["psa_cache"] == "miss"
    assert read_psa() == psa1


def test_worker_window_error_propagates_through_xdist_hooks(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.syspath_prepend(str(ROOT / "tools" / "ci"))
    monkeypatch.delitem(sys.modules, "windows_headless", raising=False)
    from windows_headless import HeadlessError

    mod = _mc2_load_module(
        "_mc2_conftest_hooks_under_test", ROOT / "tests" / "conftest.py"
    )

    class FakeGuard:
        def __init__(self, error=None):
            self.error = error

        def finish(self):
            if self.error is not None:
                raise self.error

    def make_config(*, worker: bool, guard):
        cfg = SimpleNamespace(
            stash=pytest.Stash(),
            pluginmanager=SimpleNamespace(getplugin=lambda name: None),
        )
        if worker:
            cfg.workeroutput = {}
        cfg.stash[mod._WINDOW_GUARD] = guard
        return cfg

    # * (a) Worker-side guard.finish() HeadlessError -> worker exitstatus TESTS_FAILED + workeroutput.
    worker_cfg = make_config(
        worker=True,
        guard=FakeGuard(HeadlessError("simulated visible window")),
    )
    worker_session = SimpleNamespace(config=worker_cfg, exitstatus=pytest.ExitCode.OK)
    mod.pytest_sessionfinish(worker_session)
    assert worker_session.exitstatus == pytest.ExitCode.TESTS_FAILED
    forwarded = worker_cfg.workeroutput.get("freehand_window_error")
    assert isinstance(forwarded, str) and "simulated visible window" in forwarded

    # * (b) Controller receives worker failure via pytest_testnodedown; local guard clean.
    ctrl_cfg = make_config(worker=False, guard=FakeGuard())
    node = SimpleNamespace(
        config=ctrl_cfg, workeroutput={"freehand_window_error": "window on gw0"}
    )
    mod.pytest_testnodedown(node, None)
    assert ctrl_cfg.stash.get(mod._WORKER_WINDOW_ERROR, None) == "window on gw0"
    ctrl_session = SimpleNamespace(config=ctrl_cfg, exitstatus=pytest.ExitCode.OK)
    mod.pytest_sessionfinish(ctrl_session)
    assert ctrl_session.exitstatus == pytest.ExitCode.TESTS_FAILED
    assert not hasattr(ctrl_cfg, "workeroutput")

    # * Controller local guard failure without workeroutput also fails the controller session.
    ctrl_local_cfg = make_config(
        worker=False, guard=FakeGuard(HeadlessError("controller window"))
    )
    ctrl_local_session = SimpleNamespace(
        config=ctrl_local_cfg, exitstatus=pytest.ExitCode.OK
    )
    mod.pytest_sessionfinish(ctrl_local_session)
    assert ctrl_local_session.exitstatus == pytest.ExitCode.TESTS_FAILED

    # * (c) Crashed worker (error non-None) with stray payload is ignored; clean runs stay OK.
    crashed_cfg = make_config(worker=False, guard=FakeGuard())
    crashed_node = SimpleNamespace(
        config=crashed_cfg, workeroutput={"freehand_window_error": "stale"}
    )
    mod.pytest_testnodedown(crashed_node, RuntimeError("worker crashed"))
    assert crashed_cfg.stash.get(mod._WORKER_WINDOW_ERROR, None) is None
    crashed_session = SimpleNamespace(config=crashed_cfg, exitstatus=pytest.ExitCode.OK)
    mod.pytest_sessionfinish(crashed_session)
    assert crashed_session.exitstatus == pytest.ExitCode.OK

    clean_worker_cfg = make_config(worker=True, guard=FakeGuard())
    mod.pytest_testnodedown(
        SimpleNamespace(config=clean_worker_cfg, workeroutput={}), None
    )
    clean_ctrl_cfg = make_config(worker=False, guard=FakeGuard())
    mod.pytest_testnodedown(
        SimpleNamespace(config=clean_ctrl_cfg, workeroutput={}), None
    )
    clean_session = SimpleNamespace(
        config=clean_ctrl_cfg, exitstatus=pytest.ExitCode.OK
    )
    mod.pytest_sessionfinish(clean_session)
    assert clean_session.exitstatus == pytest.ExitCode.OK
    assert clean_worker_cfg.workeroutput == {}


@requires_ci
def test_coverage_plugin_measures_serial_and_worker_runs(tmp_path):
    pytest.importorskip("coverage")
    pytest.importorskip("xdist")

    src_dir = tmp_path / "src"
    pkg_dir = src_dir / "tiny"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    mod_source = "def left():\n    return 1\n\n\ndef right():\n    return 2\n"
    (pkg_dir / "mod.py").write_text(mod_source, encoding="utf-8")
    mod_lines = mod_source.splitlines()
    left_line = mod_lines.index("    return 1") + 1
    right_line = mod_lines.index("    return 2") + 1

    (tmp_path / "test_tiny.py").write_text(
        "from tiny.mod import left, right\n\n\n"
        "def test_left():\n    assert left() == 1\n\n\n"
        "def test_right():\n    assert right() == 2\n",
        encoding="utf-8",
    )
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")

    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    def make_env(cov_dir: Path):
        cov_dir.mkdir(parents=True, exist_ok=True)
        data_file = str(cov_dir / ".coverage")
        env = os.environ.copy()
        for key in (
            "COVERAGE_PROCESS_START",
            "PYTEST_ADDOPTS",
            "COVERAGE_FILE",
            "PYTEST_PLUGINS",
            "COV_CORE_SOURCE",
            "COV_CORE_DATAFILE",
            "COV_CORE_CONFIG",
        ):
            env.pop(key, None)
        env["PYTHONPYCACHEPREFIX"] = str(tmp_path / "pycache")
        env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "tools" / "ci"), str(src_dir)])
        env["FREEHAND_CI_COV_DATA"] = data_file
        env["FREEHAND_CI_COV_SOURCE"] = str(pkg_dir.resolve())
        env["COVERAGE_FILE"] = data_file
        env["PYTEST_PLUGINS"] = "coverage_plugin"
        env["FREEHAND_HOME"] = str(tmp_path / "home")
        env["PYTHONUTF8"] = "1"
        return env

    def run_child(command, env):
        return subprocess.run(
            command,
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=90,
            creationflags=no_window,
        )

    def combine_and_executed(env, cov_dir: Path, out_json: Path):
        proc_combine = run_child(
            [sys.executable, "-m", "coverage", "combine", str(cov_dir)], env
        )
        assert proc_combine.returncode == 0, proc_combine.stdout + proc_combine.stderr
        proc_json = run_child(
            [sys.executable, "-m", "coverage", "json", "-o", str(out_json)], env
        )
        assert proc_json.returncode == 0, proc_json.stdout + proc_json.stderr
        payload = json.loads(out_json.read_text(encoding="utf-8"))
        matches = [
            value
            for key, value in payload["files"].items()
            if key.replace("\\", "/").endswith("tiny/mod.py")
        ]
        assert len(matches) == 1, list(payload["files"])
        return set(matches[0]["executed_lines"])

    # * Run A: xdist worksteal -n 2 -> both return lines covered by workers, parallel files exist.
    cov_a = tmp_path / "cov-a"
    env_a = make_env(cov_a)
    proc_a = run_child(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-c",
            "pytest.ini",
            "-o",
            "addopts=",
            "-p",
            "no:cacheprovider",
            "-n",
            "2",
            "--dist",
            "worksteal",
        ],
        env_a,
    )
    assert proc_a.returncode == 0, proc_a.stdout + proc_a.stderr
    parallel_files = sorted(cov_a.glob(".coverage.*"))
    assert len(parallel_files) >= 2, [p.name for p in parallel_files]
    executed_a = combine_and_executed(env_a, cov_a, tmp_path / "cov-a.json")
    assert left_line in executed_a and right_line in executed_a

    # * Run B: serial selective -k right -> right return line covered, left return line NOT covered.
    cov_b = tmp_path / "cov-b"
    env_b = make_env(cov_b)
    proc_b = run_child(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-c",
            "pytest.ini",
            "-o",
            "addopts=",
            "-p",
            "no:cacheprovider",
            "-k",
            "right",
        ],
        env_b,
    )
    assert proc_b.returncode == 0, proc_b.stdout + proc_b.stderr
    assert len(list(cov_b.glob(".coverage.*"))) >= 1
    executed_b = combine_and_executed(env_b, cov_b, tmp_path / "cov-b.json")
    assert right_line in executed_b
    assert left_line not in executed_b


_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_REAL_CIQ = shutil.which("ciq.exe") if WINDOWS else None
_REAL_CIQD = shutil.which("ciqd.exe") if WINDOWS else None
_ALL_SWITCHES = (
    "-Fast",
    "-SkipLaunch",
    "-SkipBrowser",
    "-SkipCoverage",
    "-SkipSecurity",
    "-SkipBuild",
    "-NoCache",
    "-ForceAll",
    "-Clean",
)
_PS_FILE = (PWSH, "-NoProfile", "-NonInteractive", "-File")


def _same_path(left: Path | str, right: Path | str) -> bool:
    return os.path.normcase(os.path.realpath(left)) == os.path.normcase(
        os.path.realpath(right)
    )


def _option_value(tokens: list[str], option: str) -> str:
    assert option in tokens and tokens.index(option) + 1 < len(tokens), option
    return tokens[tokens.index(option) + 1]


def _run_build_script(root: Path, env: dict[str, str], *args: str):
    argv = [*_PS_FILE, str(root / "tools/ci/build.ps1"), *args]
    return subprocess.run(
        argv,
        cwd=root,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
        creationflags=_NO_WINDOW,
    )


@pytest.mark.skipif(not WINDOWS, reason="ciq exec wrapper is Windows-only")
@requires_ci
def test_ci_windows_ciq_exec_contract_forwards_flags_and_label(tmp_path, ci_shims):
    parent = tmp_path / "checkout with spaces"
    parent.mkdir()
    root = _make_fixture(parent)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    cases = [
        (
            _ALL_SWITCHES,
            "Fast",
            {"-TestWorkers": "0", "-StageTimeoutSec": "0", "-HeartbeatSec": "7"},
        ),
        (("-SkipLaunch",), "Full", {"-HeartbeatSec": "15"}),
    ]
    for switches, label, numbers in cases:
        cli_args = [*switches, *[item for pair in numbers.items() for item in pair]]
        log = tmp_path / "ciq-calls.jsonl"
        ulog = tmp_path / "uv-calls.jsonl"
        log.unlink(missing_ok=True)
        ulog.unlink(missing_ok=True)
        env = _base_env(
            ci_shims,
            bash,
            FAKE_CIQ_LOG=str(log),
            FAKE_CIQ_EXIT="0",
            FAKE_UV_LOG=str(ulog),
        )
        result = _run_ci(root, env, *cli_args, timeout=120)
        assert result.returncode == 0, result.stderr
        lines = log.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        logged = json.loads(lines[0])
        assert logged[0] == "exec" and logged.count("--") == 1
        separator = logged.index("--")
        options = logged[1:separator]
        assert _option_value(options, "--project") == "freehand"
        assert _same_path(_option_value(options, "--root"), root)
        assert _option_value(options, "--label") == label
        tail = logged[separator + 1 :]
        assert tail[:4] == ["pwsh", "-NoProfile", "-NonInteractive", "-File"]
        assert _same_path(tail[4], root / "tools/ci/build.ps1")
        forwarded = tail[5:]
        assert all(value.lower() not in ("$true", "true") for value in forwarded)
        present = [token for token in forwarded if token in _ALL_SWITCHES]
        assert len(present) == len(switches) and set(present) == set(switches)
        for flag, value in numbers.items():
            assert _option_value(forwarded, flag) == value
        # * FAKE_CIQ_EXIT stops before the child; fallback into build.ps1 would create these.
        assert not (root / ".ci_cache/report.json").exists()
        assert not ulog.exists()


@pytest.mark.skipif(not WINDOWS, reason="ciq exit code contract is Windows-only")
@requires_ci
def test_ci_windows_ciq_exit_codes_propagate_without_ci_side_effects(
    tmp_path, ci_shims
):
    root = _make_fixture(tmp_path)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    log = tmp_path / "ciq-calls.jsonl"
    ulog = tmp_path / "uv-calls.jsonl"
    for code in range(120, 131):
        log.unlink(missing_ok=True)
        env = _base_env(
            ci_shims,
            bash,
            FAKE_CIQ_LOG=str(log),
            FAKE_CIQ_EXIT=str(code),
            FAKE_UV_LOG=str(ulog),
        )
        result = _run_ci(root, env, "-Fast", "-SkipLaunch")
        assert result.returncode == code, result.stderr
        calls = [
            json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
        ]
        assert len(calls) == 1 and calls[0][0] == "exec"
        assert not (root / ".ci_cache/report.json").exists()
        assert not (root / ".enforcer").exists() and not ulog.exists()


@pytest.mark.skipif(
    not WINDOWS, reason="ciq validation bypass contract is Windows-only"
)
@requires_ci
def test_ci_windows_early_validation_paths_never_call_ciq(tmp_path, ci_shims):
    base = tmp_path / "validation"
    base.mkdir()
    root = _make_fixture(base, project_environment=False)
    log = tmp_path / "ciq-calls.jsonl"
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    env = _base_env(ci_shims, bash, FAKE_CIQ_LOG=str(log), FAKE_CIQ_EXIT="0")
    missing = _run_ci(root, env, "-Fast", "-SkipLaunch")
    assert missing.returncode == 1 and not (root / ".ci_cache").exists()
    assert not log.exists()

    _write_fake_project_environment(root / ".ci_cache/venv313")
    for help_flag in ("-Help", "-h", "-?"):
        assert _run_ci(root, env, help_flag).returncode == 0
        assert not log.exists()
    for bad_args in (["-Unknown"], ["-TestWorkers", "-1"], ["-HeartbeatSec", "0"]):
        assert _run_ci(root, env, *bad_args).returncode == 2, bad_args
        assert not log.exists()
    assert not (root / ".ci_cache/report.json").exists()
    assert not (root / ".enforcer").exists()


@pytest.mark.skipif(not WINDOWS, reason="Windows ciq client lookup contract")
@requires_ci
def test_ci_windows_missing_ciq_client_fails_closed_without_fallback(
    tmp_path, ci_shims
):
    root = _make_fixture(tmp_path)
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    ulog = tmp_path / "uv-calls.jsonl"
    env = _base_env(
        ci_shims, _make_fake_bash(tmp_path / "bash/bash.exe"), FAKE_UV_LOG=str(ulog)
    )
    _set_env(env, "PATH", str(empty_bin))
    assert shutil.which("ciq.exe", path=env["PATH"]) is None
    result = _run_ci(root, env, "-Fast", "-SkipLaunch")
    assert result.returncode == 1 and "ciq" in result.stderr.lower()
    assert not (root / ".ci_cache/report.json").exists()
    assert not (root / ".ci_cache/logs").exists()
    assert not (root / ".enforcer").exists() and not ulog.exists()


@pytest.mark.skipif(not WINDOWS, reason="queue_wait_ms report contract on Windows")
@requires_ci
def test_ci_windows_queue_wait_ms_report_and_env_isolation(
    tmp_path, ci_shims, monkeypatch
):
    root = _make_fixture(tmp_path)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    parent_log = tmp_path / "parent-ciq.jsonl"
    child_log = tmp_path / "child-ciq.jsonl"
    monkeypatch.setenv("FAKE_CIQ_EXIT", "125")
    monkeypatch.setenv("FAKE_CIQ_LOG", str(parent_log))
    monkeypatch.setenv("FAKE_CIQ_WAIT_MS", "888888")
    monkeypatch.setenv("CI_QUEUE_WAIT_MS", "888888")
    monkeypatch.setenv("CI_QUEUE_LEASE_TOKEN", "parent-lease-sentinel")
    monkeypatch.setenv("CI_QUEUE_INVOCATION_ID", "parent-invocation-sentinel")

    args = ("-Fast", "-SkipLaunch", "-TestWorkers", "2")
    first_env = _base_env(
        ci_shims, bash, FAKE_CIQ_WAIT_MS="4321", FAKE_CIQ_LOG=str(child_log)
    )
    # * Key names only at the child boundary; parent lease/wait values never enter the child env.
    forbidden = (
        "FAKE_CIQ_EXIT",
        "CI_QUEUE_WAIT_MS",
        "CI_QUEUE_LEASE_TOKEN",
        "CI_QUEUE_INVOCATION_ID",
    )
    assert all(key not in first_env for key in forbidden)
    first = _run_ci(root, first_env, *args)
    assert first.returncode == 0
    report = _load_report(root)
    _validate_report(report)
    assert type(report["metrics"]["queue_wait_ms"]) is int
    assert report["metrics"]["queue_wait_ms"] == 4321
    assert len(child_log.read_text(encoding="utf-8").splitlines()) == 1
    assert not parent_log.exists()

    # * A cache hit with no shim override publishes explicit 0 instead of a stale queue wait.
    second_env = _base_env(ci_shims, bash)
    second = _run_ci(root, second_env, *args)
    assert second.returncode == 0
    cached_report = _load_report(root)
    _validate_report(cached_report)
    assert all(
        _stages(cached_report)[name]["status"] == "cached" for name in FAST_ACTIVE
    )
    assert type(cached_report["metrics"]["queue_wait_ms"]) is int
    assert cached_report["metrics"]["queue_wait_ms"] == 0

    # * Direct build.ps1 calls omit queue_wait_ms unless CI_QUEUE_WAIT_MS is a non-negative integer.
    missing = _run_build_script(root, second_env, *args)
    assert missing.returncode == 0, missing.stderr
    assert "queue_wait_ms" not in _load_report(root)["metrics"]
    bad_env = _base_env(ci_shims, bash)
    for bad_value in ("-12", "abc", "12.5"):
        _set_env(bad_env, "CI_QUEUE_WAIT_MS", bad_value)
        bad = _run_build_script(root, bad_env, *args)
        assert bad.returncode == 0, bad_value
        bad_report = _load_report(root)
        _validate_report(bad_report)
        assert "queue_wait_ms" not in bad_report["metrics"]


@pytest.mark.posix_only
@requires_ci
def test_ci_posix_direct_path_ignores_queue_wait_env(tmp_path, ci_shims):
    root = _make_fixture(tmp_path)
    env = _base_env(ci_shims, _make_fake_bash(tmp_path / "bash/bash.exe"))
    env["CI_QUEUE_WAIT_MS"] = "777"
    result = _run_ci(root, env, "-Fast", "-SkipLaunch")
    assert result.returncode == 0
    report = _load_report(root)
    _validate_report(report)
    assert report["profile"] == "Fast" and "queue_wait_ms" not in report["metrics"]


@pytest.fixture
def ephemeral_ciqd(tmp_path):
    if not WINDOWS or not _REAL_CIQ or not _REAL_CIQD:
        pytest.skip("Real ciq.exe and ciqd.exe on Windows are required")
    from freehand.runtime import winprocess

    token_file = tmp_path / "auth.token"
    token_file.write_text(secrets.token_hex(32), encoding="ascii")
    state_dir = tmp_path / "ciqd-state"
    state_dir.mkdir()
    ready_file = tmp_path / "ciqd-ready.txt"
    daemon_env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(("CI_QUEUE_", "FAKE_CIQ_"))
    }
    daemon_env["CI_QUEUE_TEST_SESSION"] = "1"
    client_env = dict(daemon_env)
    client_env.update(
        CI_QUEUE_AUTH_TOKEN_FILE=str(token_file), CI_QUEUE_STATE_DIR=str(state_dir)
    )
    client_env.pop("CI_QUEUE_ENDPOINT", None)
    stack = ExitStack()
    log_paths = {}

    def spawn(argv, run_env, cwd, name, stdin=None):
        log_path = tmp_path / f"{name}.log"
        with ExitStack() as streams:
            if stdin is None:
                stdin = streams.enter_context(open(os.devnull, "rb"))
            handle = streams.enter_context(log_path.open("wb"))
            proc = winprocess.start_stdio(
                argv,
                cwd=str(cwd),
                env=run_env,
                stdin=stdin,
                stdout=handle,
                stderr=handle,
            )
        # * LIFO runs terminate_tree before close so the job handle stays valid during termination.
        stack.callback(proc.close)
        stack.callback(proc.terminate_tree)
        log_paths[proc.pid] = log_path
        return proc

    def run_ciq(*args):
        return subprocess.run(
            [_REAL_CIQ, *args],
            env=client_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
            creationflags=_NO_WINDOW,
        )

    def logs_for(proc) -> str:
        return log_paths[proc.pid].read_text(encoding="utf-8", errors="replace")[-2000:]

    try:
        daemon_argv = [_REAL_CIQD, "--foreground", "--test-instance"]
        daemon_opts = [
            "--endpoint",
            "127.0.0.1:0",
            "--auth-token-file",
            str(token_file),
        ]
        spawn(
            daemon_argv
            + daemon_opts
            + ["--state-dir", str(state_dir), "--ready-file", str(ready_file)],
            daemon_env,
            tmp_path,
            "ciqd",
        )
        wait_until(
            lambda: (
                ready_file.is_file()
                and bool(ready_file.read_text(encoding="utf-8").strip())
            ),
            timeout=20,
            what="ciqd ready file",
        )
        endpoint = ready_file.read_text(encoding="utf-8").strip()
        assert re.fullmatch(r"127\.0\.0\.1:\d+", endpoint)
        client_env["CI_QUEUE_ENDPOINT"] = endpoint
        yield SimpleNamespace(
            run_ciq=run_ciq, spawn=spawn, logs_for=logs_for, client_env=client_env
        )
    finally:
        # * ExitStack closes every callback even if one fails, and propagates errors.
        stack.close()


_HOLDER_SCRIPT = "import sys\nsys.exit(0 if sys.stdin.buffer.read(1) == b'1' else 3)\n"


@pytest.mark.skipif(not WINDOWS, reason="Real CIQD E2E runs on Windows")
@requires_ci
def test_ci_windows_real_ciqd_queue_wait_and_history_e2e(
    tmp_path, ci_shims, ephemeral_ciqd
):
    queue = ephemeral_ciqd
    holder_root = tmp_path / "holder-workspace"
    holder_root.mkdir()
    holder_exec = ["exec", "--project", "holder-probe", "--label", "holder"]
    holder_child = [sys.executable, "-I", "-c", _HOLDER_SCRIPT]
    holder_argv = [
        _REAL_CIQ,
        *holder_exec,
        "--root",
        str(holder_root),
        "--",
        *holder_child,
    ]
    r_fd, w_fd = os.pipe()
    with os.fdopen(r_fd, "rb") as holder_stdin, os.fdopen(w_fd, "wb") as release_pipe:
        holder = queue.spawn(
            holder_argv, queue.client_env, holder_root, "holder", stdin=holder_stdin
        )
        holder_stdin.close()

        def status_json():
            result = queue.run_ciq("status", "--json")
            if result.returncode != 0:
                raise AssertionError(f"ciq status failed with exit {result.returncode}")
            return json.loads(result.stdout)

        def holder_holds_slot(status) -> bool:
            return any(
                s.get("project") == "holder-probe" and s.get("label") == "holder"
                for s in status["slots"]
            )

        def holder_admitted() -> bool:
            if holder.poll() is not None:
                raise AssertionError(f"holder exited early: {queue.logs_for(holder)}")
            return holder_holds_slot(status_json())

        # * Admit the holder first so CI can never win the idle slot and deadlock the scenario.
        wait_until(holder_admitted, timeout=30, what="holder lease admission")

        parent = tmp_path / "real queue checkout"
        parent.mkdir()
        root = _make_fixture(parent)
        ulog = tmp_path / "e2e-uv.jsonl"
        shim_log = tmp_path / "e2e-shim-called.jsonl"
        bash = _make_fake_bash(tmp_path / "bash/bash.exe")
        home = str(tmp_path / "freehand-home")
        real_ciq_shims = {**ci_shims, "ciq": Path(_REAL_CIQ)}
        env = _base_env(
            real_ciq_shims,
            bash,
            FAKE_CIQ_LOG=str(shim_log),
            FAKE_UV_LOG=str(ulog),
            FREEHAND_HOME=home,
        )
        path_key = next(key for key in env if key.upper() == "PATH")
        queue_keys = (
            "CI_QUEUE_ENDPOINT",
            "CI_QUEUE_AUTH_TOKEN_FILE",
            "CI_QUEUE_STATE_DIR",
            "CI_QUEUE_TEST_SESSION",
        )
        for key in queue_keys:
            _set_env(env, key, queue.client_env[key])
        found_ciq = shutil.which("ciq.exe", path=env[path_key])
        found_uv = shutil.which("uv", path=env[path_key])
        found_npm = shutil.which("npm", path=env[path_key])
        assert found_ciq and _same_path(found_ciq, _REAL_CIQ)
        assert found_uv and _same_path(found_uv, ci_shims["uv"])
        assert found_npm and _same_path(found_npm, ci_shims["npm"])

        ci_argv = [*_PS_FILE, str(root / "ci.ps1"), "-Fast", "-SkipLaunch"]
        ci_proc = queue.spawn(ci_argv, env, root, "ci-run")

        def freehand_queued() -> bool:
            if ci_proc.poll() is not None:
                raise AssertionError(
                    f"CI exited before queuing: {queue.logs_for(ci_proc)}"
                )
            status = status_json()
            return holder_holds_slot(status) and any(
                item.get("project") == "freehand" and item.get("label") == "Fast"
                for item in status["queue"]
            )

        wait_until(
            freehand_queued, timeout=40, what="freehand ticket queued behind holder"
        )
        # * The holder is still unreleased, so the queued ticket cannot be admitted before we read status.
        status = status_json()
        ticket = next(
            item for item in status["queue"] if item.get("project") == "freehand"
        )
        assert ticket["label"] == "Fast" and _same_path(ticket["workspace"], root)
        assert ci_proc.poll() is None
        assert {p.name for p in (root / ".ci_cache").iterdir()} == {"venv313"}
        assert not ulog.exists() and not shim_log.exists()

        release_pipe.write(b"1")
        release_pipe.flush()
        release_pipe.close()
        assert holder.wait(timeout=30) == 0, queue.logs_for(holder)
        assert ci_proc.wait(timeout=240) == 0, queue.logs_for(ci_proc)

        final_status = status_json()
        assert final_status["queue"] == []
        assert all(slot["state"] == "idle" for slot in final_status["slots"])

        report = _load_report(root)
        _validate_report(report)
        wait_ms = report["metrics"]["queue_wait_ms"]
        assert type(wait_ms) is int and wait_ms > 0

        # * Read two UTC calendar days so a midnight rollover cannot drop the finished lease.
        hist_result = queue.run_ciq("history", "--days", "2", "--json")
        assert hist_result.returncode == 0, hist_result.stderr
        by_project = json.loads(hist_result.stdout)["by_project"]
        assert by_project["freehand"]["leases"] == 1
        assert type(by_project["freehand"]["max_wait_ms"]) is int
        assert by_project["freehand"]["max_wait_ms"] == wait_ms
        assert by_project["holder-probe"]["leases"] == 1


_HOOK_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _hook_git_env(base_dir: Path, base: dict[str, str] | None = None) -> dict[str, str]:
    """Strip operator GIT_* state, pin global/system git config to empty, prefer real python."""
    source = base if base is not None else os.environ
    env = {
        key: value
        for key, value in source.items()
        if not key.upper().startswith("GIT_")
    }
    global_cfg = base_dir / "hook-test-empty-gitconfig"
    if not global_cfg.exists():
        global_cfg.write_bytes(b"")
    path_key = next((key for key in env if key.upper() == "PATH"), "PATH")
    env[path_key] = (
        str(Path(sys.executable).parent) + os.pathsep + env.get(path_key, "")
    )
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=str(global_cfg),
        GIT_TERMINAL_PROMPT="0",
    )
    return env


def _hook_git(repo: Path, env: dict[str, str], *args: str, check: bool = False):
    result = subprocess.run(
        [GIT, "--no-optional-locks", *args],
        cwd=repo,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
        creationflags=_HOOK_NO_WINDOW,
    )
    if check and result.returncode != 0:
        raise AssertionError(f"git {args} exited {result.returncode}: {result.stderr}")
    return result


def _local_hooks_path(root: Path, env: dict[str, str]) -> str | None:
    result = _hook_git(root, env, "config", "--local", "--get", "core.hooksPath")
    return result.stdout.strip() if result.returncode == 0 else None


@requires_ci
def test_ci_repo_hooks_path_setup_protects_operator_overrides(tmp_path, ci_shims):
    root = _make_fixture(tmp_path)
    hook_file = root / ".githooks/pre-commit"
    _copy(ROOT / ".githooks/pre-commit", hook_file)
    hook_file.chmod(0o755)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    env = _hook_git_env(tmp_path, _base_env(ci_shims, bash))
    # * Red first stage fails self-check sync after Enable-RepoGitHooksPath, before any other stage runs.
    env["FAKE_UV_SYNC_CHECK_STALE"] = "1"

    assert _local_hooks_path(root, env) is None
    first_red = _run_ci(root, env, "-Fast", "-SkipLaunch")
    assert first_red.returncode != 0, first_red.stdout + first_red.stderr
    assert _local_hooks_path(root, env) == ".githooks"

    _hook_git(
        root, env, "config", "--local", "core.hooksPath", ".git/hooks", check=True
    )
    default_dir_red = _run_ci(root, env, "-Fast", "-SkipLaunch")
    assert default_dir_red.returncode != 0
    assert _local_hooks_path(root, env) == ".githooks"

    _hook_git(
        root, env, "config", "--local", "core.hooksPath", "custom-hooks", check=True
    )
    custom_red = _run_ci(root, env, "-Fast", "-SkipLaunch")
    assert custom_red.returncode != 0
    assert _local_hooks_path(root, env) == "custom-hooks"

    _hook_git(
        root, env, "config", "--local", "core.hooksPath", ".git/hooks", check=True
    )
    git_dir_env = dict(env, GIT_DIR=str(root / ".git"))
    git_dir_red = _run_ci(root, git_dir_env, "-Fast", "-SkipLaunch")
    assert git_dir_red.returncode != 0
    assert _local_hooks_path(root, env) == ".git/hooks"

    hook_file.unlink()
    _hook_git(root, env, "config", "--local", "--unset-all", "core.hooksPath")
    assert _local_hooks_path(root, env) is None
    no_hook_red = _run_ci(root, env, "-Fast", "-SkipLaunch")
    assert no_hook_red.returncode != 0
    assert _local_hooks_path(root, env) is None


@requires_ci
def test_ci_passing_report_allows_hook_commit_then_drift_blocks(tmp_path, ci_shims):
    root = _make_fixture(tmp_path)
    hook_file = root / ".githooks/pre-commit"
    _copy(ROOT / ".githooks/pre-commit", hook_file)
    hook_file.chmod(0o755)
    _copy(ROOT / ".gitattributes", root / ".gitattributes")
    _copy(ROOT / ".gitignore", root / ".gitignore")

    env = _hook_git_env(
        tmp_path, _base_env(ci_shims, _make_fake_bash(tmp_path / "bash/bash.exe"))
    )
    for key, value in (
        ("user.name", "Fixture Test"),
        ("user.email", "fixture@example.invalid"),
        ("commit.gpgsign", "false"),
        ("core.autocrlf", "false"),
    ):
        _hook_git(root, env, "config", "--local", key, value, check=True)
    _hook_git(root, env, "add", "-A", check=True)
    assert _hook_git(
        root, env, "ls-files", "--eol", "--", ".githooks/pre-commit"
    ).stdout.startswith("i/lf ")
    base = _hook_git(root, env, "commit", "-m", "fixture baseline")
    assert base.returncode == 0, base.stderr
    base_head = _hook_git(root, env, "rev-parse", "HEAD", check=True).stdout.strip()

    ci = _run_ci(root, env, "-Fast", "-SkipLaunch")
    assert ci.returncode == 0, ci.stdout + ci.stderr
    report = _load_report(root)
    _validate_report(report)
    assert report["ci"]["passed"] is True and report["ci"]["head"] == base_head
    assert isinstance(report["ci"]["tested_content_fingerprint"], str)
    assert report["ci"]["tested_content_fingerprint"].strip()
    assert _local_hooks_path(root, env) == ".githooks"

    # * Drop the fake venv interpreter stub so the hook uses its PATH python fallback.
    # * Check drift while HEAD still equals ci.head so stale_head cannot mask the drift reason.
    shutil.rmtree(root / ".ci_cache/venv313")
    tree_before = _hook_git(
        root, env, "rev-parse", "HEAD^{tree}", check=True
    ).stdout.strip()

    tracked = root / "desktop/package.json"
    original = tracked.read_bytes()
    tracked.write_bytes(original + b"\n")
    drifted = _hook_git(root, env, "commit", "--allow-empty", "-m", "drift after CI")
    assert drifted.returncode != 0 and "content_drift" in drifted.stderr, drifted.stderr
    assert _hook_git(root, env, "rev-parse", "HEAD").stdout.strip() == base_head
    tracked.write_bytes(original)

    extra = root / "hook-drift.txt"
    extra.write_bytes(b"new file after CI\n")
    untracked_drift = _hook_git(
        root, env, "commit", "--allow-empty", "-m", "untracked after CI"
    )
    assert untracked_drift.returncode != 0 and "content_drift" in untracked_drift.stderr
    assert _hook_git(root, env, "rev-parse", "HEAD").stdout.strip() == base_head
    extra.unlink()

    first = _hook_git(
        root, env, "commit", "--allow-empty", "-m", "hook accepts CI report"
    )
    assert first.returncode == 0, first.stderr
    head1 = _hook_git(root, env, "rev-parse", "HEAD", check=True).stdout.strip()
    assert head1 != base_head
    assert (
        _hook_git(root, env, "rev-parse", "HEAD^{tree}").stdout.strip() == tree_before
    )


def _stage_helper_pid(
    control: Path, stage: str, *, cleanup: bool = False
) -> int | None:
    ready = control / f"ready-{stage}.json"
    if cleanup and not ready.is_file():
        ready = ready.with_suffix(".pending")
    if not ready.is_file():
        return None
    text = ready.read_text(encoding="utf-8").strip()
    pid, _, acquired = text.partition(":")
    return int(pid) if pid.isdigit() and acquired == "1" else None


def _stop_stage_helper(control: Path, stage: str) -> None:
    """Release a stage-output handle helper via its stop file and reap the process without orphans."""
    (control / f"stop-{stage}").write_text("stop", encoding="utf-8")
    pid = _stage_helper_pid(control, stage, cleanup=True)
    if pid is None:
        return
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and _process_alive(pid, None):
        time.sleep(0.05)
    if _process_alive(pid, None):
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and _process_alive(pid, None):
            time.sleep(0.05)
    assert not _process_alive(pid, None), f"handle helper {pid} was not reaped"


@requires_windows_ci
def test_stage_log_reads_shared_output_while_descendant_holds_inherited_handle(
    tmp_path, ci_shims
):
    root = _make_fixture(tmp_path)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    control = tmp_path / "handle-control"
    control.mkdir()
    marker = "shared-handle-stage-marker-7c41e9"
    env = _base_env(
        ci_shims,
        bash,
        FAKE_UV_HANDLE_KIND="shared_ok",
        FAKE_UV_HANDLE_STAGE="fmt",
        FAKE_UV_HANDLE_DIR=str(control),
        FAKE_UV_HANDLE_MARKER=marker,
    )
    try:
        result = _run_ci(root, env, "-Fast", "-SkipLaunch")
        # * The descendant still holds its write handle on .out when CI finishes; prove overlap before cleanup.
        pid = _stage_helper_pid(control, "fmt")
        assert pid is not None and _process_alive(pid, None), (
            "handle helper exited before log read verification"
        )
        assert result.returncode == 0, result.stdout + result.stderr

        report = _load_report(root)
        _validate_report(report)
        assert report["status"] == "ok"
        assert _stages(report)["fmt"]["status"] == "ok"
        assert (root / ".ci_cache/fmt.trusted").is_file()
        log_path = root / ".ci_cache/logs/fmt_last.log"
        assert log_path.is_file()
        assert marker in log_path.read_text(encoding="utf-8")
        assert "[unable to read " not in log_path.read_text(encoding="utf-8")
    finally:
        _stop_stage_helper(control, "fmt")


@requires_windows_ci
def test_unreadable_happy_stage_output_fails_without_trusted_stamp(tmp_path, ci_shims):
    root = _make_fixture(tmp_path)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    control = tmp_path / "handle-control"
    control.mkdir()
    env = _base_env(
        ci_shims,
        bash,
        FAKE_UV_HANDLE_KIND="deny_ok",
        FAKE_UV_HANDLE_STAGE="fmt",
        FAKE_UV_HANDLE_DIR=str(control),
    )
    try:
        result = _run_ci(root, env, "-Fast", "-SkipLaunch")
        pid = _stage_helper_pid(control, "fmt")
        assert pid is not None and _process_alive(pid, None), (
            "exclusive handle helper did not stay alive"
        )
        assert result.returncode != 0

        report = _load_report(root)
        _validate_report(report)
        assert report["status"] == "fail" and report["ci"]["passed"] is False
        assert _stages(report)["fmt"]["status"] != "ok"
        assert not (root / ".ci_cache/fmt.trusted").exists()
        assert not (root / ".ci_cache/fmt.sha256").exists()
        log_path = root / ".ci_cache/logs/fmt_last.log"
        assert log_path.is_file()
        log_text = log_path.read_text(encoding="utf-8")
        assert "[unable to read " in log_text and "fmt.out" in log_text
        assert _stages(report)["fmt"]["note"] in log_text
    finally:
        _stop_stage_helper(control, "fmt")


@requires_windows_ci
def test_unreadable_failure_stage_output_writes_partial_log_and_report(
    tmp_path, ci_shims
):
    root = _make_fixture(tmp_path)
    bash = _make_fake_bash(tmp_path / "bash/bash.exe")
    control = tmp_path / "handle-control"
    control.mkdir()
    env = _base_env(
        ci_shims,
        bash,
        FAKE_UV_HANDLE_KIND="deny_missing",
        FAKE_UV_HANDLE_STAGE="fmt",
        FAKE_UV_HANDLE_DIR=str(control),
    )
    try:
        result = _run_ci(root, env, "-Fast", "-SkipLaunch")
        pid = _stage_helper_pid(control, "fmt")
        assert pid is not None and _process_alive(pid, None), (
            "failure handle helper did not stay alive"
        )
        assert result.returncode != 0

        report = _load_report(root)
        _validate_report(report)
        assert report["status"] == "fail" and report["ci"]["passed"] is False
        stages = _stages(report)
        assert stages["fmt"]["status"] == "fail"
        assert stages["lint"]["status"] == "skip"
        assert not (root / ".ci_cache/fmt.trusted").exists()

        log_path = root / ".ci_cache/logs/fmt_last.log"
        assert log_path.is_file()
        log_text = log_path.read_text(encoding="utf-8")
        assert "[unable to read " in log_text
        assert stages["fmt"]["note"] and stages["fmt"]["note"] in log_text
    finally:
        _stop_stage_helper(control, "fmt")
