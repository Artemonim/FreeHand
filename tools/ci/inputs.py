"""Working-tree inputs shared by the CI runner and the explicit line-baseline command."""

from __future__ import annotations

from collections import Counter
import configparser
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[2]
CACHE = ROOT / ".ci_cache"
CONFIG = ROOT / ".ci/config.json"
BASELINE = ROOT / ".ci/line_limits_baseline.json"
LOCAL_TEST = "tests/test_local_ci.py"
WINDOWS = os.name == "nt"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def read_json(path: Path) -> dict:
    """Read a UTF-8 JSON object without silently accepting non-object roots."""
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected a JSON object in {path.name}")
    return data


def config() -> dict:
    """Keep configurable thresholds within the project's fixed measurement scope."""
    data = read_json(CONFIG)
    if (
        data["schema_version"] != 1
        or data["line_limit"] != 120
        or data["line_baseline_file"] != BASELINE.relative_to(ROOT).as_posix()
    ):
        raise ValueError(
            "Invalid schema version, line limit or baseline path in .ci/config.json"
        )
    policy = data["coverage"]
    warn, floor = policy["warn_percent"], policy["fail_percent"]
    if (
        policy["source"] != "src/freehand"
        or type(warn) not in (int, float)
        or not 0 <= warn <= 100
        or (
            floor is not None
            and (type(floor) not in (int, float) or not 0 <= floor <= warn)
        )
    ):
        raise ValueError("Invalid coverage source or thresholds in .ci/config.json")
    return data


def submodules() -> set[Path]:
    """Read path entries only. A submodule's contents belong to a different repository."""
    modules = ROOT / ".gitmodules"
    if not modules.is_file():
        return set()
    parser = configparser.RawConfigParser(
        strict=False, inline_comment_prefixes=("#", ";")
    )
    parser.read_string(modules.read_text(encoding="utf-8-sig"))
    result = set()
    for section in parser.sections():
        value = parser.get(section, "path", fallback="")
        if value:
            result.add(Path(json.loads(value) if value.startswith('"') else value))
    return result


def files() -> list[str]:
    """Enumerate the working tree, including untracked files and omitting tracked deletions."""
    excluded = submodules() | {
        Path(".ci_cache"),
        Path(".enforcer"),
        Path(".gitmodules"),
    }
    paths = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=ROOT,
        creationflags=NO_WINDOW,
    )
    selected = []
    for raw in sorted(set(paths.split(b"\0")) - {b""}):
        if raw == b".ci.local.json":
            continue
        path = Path(os.fsdecode(raw))
        if path in excluded or any(parent in excluded for parent in path.parents):
            continue
        if (ROOT / path).is_file():
            selected.append(path.as_posix())
    return selected


def ci_python() -> list[str]:
    """Include the independent contract suite as soon as it exists."""
    return [
        name
        for name in files()
        if (name.startswith("tools/ci/") and name.endswith(".py")) or name == LOCAL_TEST
    ]


def sha256(path: Path) -> str:
    """Hash raw file content, including working-tree line endings."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def line_fingerprints(limit: int):
    """Yield every over-limit location without exposing its source text in the log."""
    for name in files():
        if not name.lower().endswith((".py", ".js", ".ps1")):
            continue
        with (ROOT / name).open(encoding="utf-8") as stream:
            for number, raw in enumerate(stream, 1):
                line = raw.removesuffix("\n")
                if len(line) > limit:
                    yield (
                        name,
                        number,
                        len(line),
                        hashlib.sha256(line.encode()).hexdigest(),
                    )


def write_baseline() -> None:
    """Replace the ratchet only on an explicit operator request."""
    limit = config()["line_limit"]
    counts: dict[str, Counter] = {}
    for name, _, _, fingerprint in line_fingerprints(limit):
        counts.setdefault(name, Counter())[fingerprint] += 1
    payload = {"schema_version": 1, "limit": limit, "files": counts}
    BASELINE.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    total = sum(sum(group.values()) for group in counts.values())
    print(f"Recorded {total} lines over {limit} characters in {len(counts)} files.")


def read_baseline(limit: int) -> dict:
    """Require positive occurrence budgets keyed by exact path and line fingerprint."""
    data = read_json(BASELINE)
    if (
        data["schema_version"] != 1
        or data["limit"] != limit
        or not isinstance(data["files"], dict)
    ):
        raise ValueError("Invalid line baseline schema or limit")
    for name, entries in data["files"].items():
        if not isinstance(entries, dict) or not all(
            re.fullmatch("[0-9a-f]{64}", key) and type(n) is int and n > 0
            for key, n in entries.items()
        ):
            raise ValueError(f"Invalid line baseline entries for {name}")
    return data["files"]


def find_chrome() -> Path | None:
    """Resolve a native Chrome installation without starting a browser."""
    candidates = [os.environ.get("FREEHAND_CHROME")]
    if WINDOWS:
        for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            if os.environ.get(key):
                candidates.append(
                    Path(os.environ[key]) / "Google/Chrome/Application/chrome.exe"
                )
    else:
        candidates.extend(
            [
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Chromium.app/Contents/MacOS/Chromium",
                "/opt/google/chrome/chrome",
                "/usr/bin/chromium",
                "/usr/bin/google-chrome",
                "/snap/bin/chromium",
            ]
        )
    candidates.extend(
        shutil.which(name)
        for name in (
            "chrome",
            "chromium",
            "google-chrome",
            "google-chrome-stable",
            "chromium-browser",
        )
    )
    return next(
        (
            Path(path).absolute()
            for path in candidates
            if path and Path(path).is_file() and os.access(path, os.X_OK)
        ),
        None,
    )


def executable(name: str) -> str:
    """Resolve Windows' npm command shim without invoking a PowerShell script."""
    path = shutil.which("npm.cmd" if WINDOWS and name == "npm" else name)
    if not path:
        raise FileNotFoundError(
            f"Missing required tool: {name}. Install it and check PATH."
        )
    return path


def tools() -> dict:
    """Report versions from the same project environment as the checks."""
    setup = (
        "Run from the repository root in PowerShell:\n"
        "$env:UV_PROJECT_ENVIRONMENT = Join-Path $PWD '.ci_cache/venv313'\n"
        "uv sync --locked --extra dev --group ci --python 3.13"
    )
    if sys.version_info < (3, 12):
        raise RuntimeError(f"Local CI needs Python 3.12 or newer. {setup}")
    executable("pwsh")
    result = {"python": platform.python_version(), "platform": platform.platform()}
    for name in ("uv", "node", "npm", "git"):
        result[name] = subprocess.check_output(
            [executable(name), "--version"], text=True, creationflags=NO_WINDOW
        ).strip()
        if not result[name]:
            raise ValueError(f"No version returned by {name}")
    for name in ("ruff", "coverage", "pip-audit", "pyflakes", "pytest", "pytest-xdist"):
        try:
            result[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError as exc:
            raise RuntimeError(f"Missing {name}. {setup}") from exc
    return result


def windows_test_inputs() -> dict:
    """Bind cached Windows results to the selected shell and optional CI legs."""
    from freehand.runtime.shellenv import resolve_windows_bash

    shell = Path(resolve_windows_bash(os.environ))
    # * Git for Windows uses a launcher. The interpreter and MSYS runtime can change independently.
    binaries = {shell, shell.with_name("msys-2.0.dll")}
    if shell.parent.name.lower() == "bin" and shell.parent.parent.name.lower() != "usr":
        msys = shell.parent.parent / "usr/bin"
        binaries.update((msys / "bash.exe", msys / "msys-2.0.dll"))
    return {
        "path": str(shell),
        "binaries": {str(p): sha256(p) for p in sorted(binaries) if p.is_file()},
        "msys2": os.environ.get("FREEHAND_TEST_MSYS2") == "1",
        "win_bash": os.environ.get("FREEHAND_TEST_WIN_BASH") == "1",
    }


def inventory() -> dict:
    """Supply file and tool identities to PowerShell. The scheduler decides which inputs matter."""
    versions = tools()
    # * An unchanged lock file cannot prove the local environment still contains the locked packages.
    sync = subprocess.run(
        [
            "uv",
            "sync",
            "--check",
            "--locked",
            "--offline",
            "--extra",
            "dev",
            "--group",
            "ci",
        ],
        creationflags=NO_WINDOW,
    )
    head = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD"],
        capture_output=True,
        text=True,
        creationflags=NO_WINDOW,
    )
    changes = subprocess.check_output(
        [
            "git",
            "--no-optional-locks",
            "status",
            "--porcelain=v1",
            "-uall",
            "--",
            ":(top,exclude,literal).ci.local.json",
        ],
        creationflags=NO_WINDOW,
    )
    chrome = find_chrome()
    return {
        "head": head.stdout.strip() if not head.returncode else None,
        "dirty": bool(changes),
        "synchronized": sync.returncode == 0,
        "tools": versions,
        "windows_test_inputs": windows_test_inputs() if WINDOWS else None,
        "chrome": [str(chrome), chrome.stat().st_mtime_ns, chrome.stat().st_size]
        if chrome
        else None,
        "files": [[name, sha256(ROOT / name)] for name in files()],
        "cli": (
            Path(sys.executable).parent / ("freehand.exe" if WINDOWS else "freehand")
        ).is_file(),
    }
