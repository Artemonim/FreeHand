"""Desktop app/dist builds must repair stale dev dependencies before bundling or packaging."""
from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile

import pytest


ROOT = Path(__file__).resolve().parents[1]
DESKTOP = ROOT / "desktop"
NODE = shutil.which("node")
NPM = shutil.which("npm.cmd" if os.name == "nt" else "npm") or shutil.which("npm")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

ELECTRON_VERSION = "1.0.0"
TAR_VERSION = "2.0.0"
OPTIONAL_VERSION = "6.0.0"
EXPECTED_VERSIONS = {"electron": ELECTRON_VERSION, "tar": TAR_VERSION, "optional": OPTIONAL_VERSION}
STALE_VERSIONS = {"electron": "0.9.0", "tar": "1.9.0", "optional": "5.0.0"}

SYNTHETIC_PACKAGES = {
    "node_modules/electron": (ELECTRON_VERSION, {"dev": True}),
    "node_modules/electron/node_modules/tar": (TAR_VERSION, {"dev": True}),
    "node_modules/electron-updater": ("3.0.0", {}),
    "node_modules/installed-optional": (OPTIONAL_VERSION, {"optional": True}),
    "node_modules/omitted-optional": ("7.0.0", {"optional": True}),
    "node_modules/dev-optional": ("8.0.0", {"devOptional": True}),
}
OMITTED_OPTIONALS = {"node_modules/omitted-optional", "node_modules/dev-optional"}
STALE_CASES = (
    "old_electron",
    "old_nested_tar",
    "missing_required",
    "corrupted_hidden",
    "missing_hidden",
    "hidden_extra",
    "disk_version_mismatch",
    "hidden_integrity_mismatch",
    "hidden_resolved_mismatch",
    "installed_optional_mismatch",
    "installed_optional_missing",
    "old_installed_optional",
    "missing_npm",
)

requires_node = pytest.mark.skipif(NODE is None, reason="Node is required")
requires_npm = pytest.mark.skipif(NODE is None or NPM is None, reason="Node and npm are required")


def _recorder_js(event: str, *, shebang: bool = False) -> str:
    """Return a node script recording installed package versions at a build boundary."""
    prefix = "#!/usr/bin/env node\n" if shebang else ""
    return prefix + f'''"use strict";
const fs = require("node:fs");
const path = require("node:path");
const project = process.env.ENSURE_TEST_PROJECT;
function version(key) {{
  try {{
    const file = path.join(project, ...key.split("/"), "package.json");
    return JSON.parse(fs.readFileSync(file, "utf8")).version;
  }} catch {{
    return "missing";
  }}
}}
fs.appendFileSync(process.env.ENSURE_TEST_LOG, JSON.stringify({{
  event: {json.dumps(event)},
  electron: version("node_modules/electron"),
  tar: version("node_modules/tar"),
  optional: version("node_modules/installed-optional"),
}}) + "\\n");
'''


def _node_script(event: str) -> str:
    """Return an LF-only node shebang script, rejecting a broken fixture insertion."""
    script = _recorder_js(event, shebang=True)
    # ! Without a node shebang, npm's Windows cmd shim launches .js through the file association.
    if not script.startswith("#!/usr/bin/env node\n") or "\r" in script:
        raise ValueError("node fixture script must keep its LF shebang")
    return script


def _write_bytes(path: Path, data: bytes) -> None:
    """Write fixture bytes, creating parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _write_js(path: Path, text: str) -> None:
    """Write an LF-only JavaScript fixture."""
    _write_bytes(path, text.encode("utf-8"))


def _write_json(path: Path, data: dict) -> None:
    """Write a deterministic JSON fixture."""
    _write_bytes(path, (json.dumps(data, indent=2) + "\n").encode("utf-8"))


def _write_disk(project: Path, disk: dict) -> None:
    """Write installed package manifests for each disk version fixture entry."""
    for key, version in disk.items():
        directory = project.joinpath(*key.split("/"))
        _write_json(directory / "package.json",
                    {"name": key.rsplit("/", 1)[-1], "version": version})


def _copy_guard(project: Path) -> dict:
    """Copy the real desktop manifest and dependency guard into a temporary project."""
    scripts = project / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(DESKTOP / "package.json", project / "package.json")
    shutil.copyfile(DESKTOP / "scripts" / "ensure-deps.js", scripts / "ensure-deps.js")
    return json.loads((project / "package.json").read_text(encoding="utf-8"))


def _file_specs(packages: dict) -> dict:
    """Return local relative tarball specs for fixture packages."""
    return {name: f"file:vendor/{name}-{version}.tgz" for name, version in packages.items()}


def _make_tarball(path: Path, files: dict[str, tuple[bytes, int]]) -> None:
    """Create a deterministic npm package tarball."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.USTAR_FORMAT) as archive:
            for name, (data, mode) in files.items():
                info = tarfile.TarInfo(f"package/{name}")
                info.size, info.mode, info.mtime = len(data), mode, 0
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                archive.addfile(info, io.BytesIO(data))


def _fake_entry(key: str, version: str, flags: dict | None = None) -> dict:
    """Return compact lock metadata for diagnostic-only synthetic states."""
    name = key.rsplit("/", 1)[-1]
    entry = {
        "version": version,
        "resolved": f"vendor/{name}-{version}.tgz",
        "integrity": f"sha512-{name}-{version}",
    }
    if flags:
        entry.update(flags)
    return entry


def _synthetic_state() -> tuple[dict, dict, dict]:
    """Return root lock packages, matching hidden packages and installed versions."""
    root = {
        key: _fake_entry(key, version, flags)
        for key, (version, flags) in SYNTHETIC_PACKAGES.items()
    }
    hidden = {key: dict(entry) for key, entry in root.items() if key not in OMITTED_OPTIONALS}
    disk = {key: entry["version"] for key, entry in hidden.items()}
    return root, hidden, disk


def _set_old_package(hidden: dict, disk: dict, key: str, old_version: str) -> None:
    """Replace one installed package with an older consistent lock and disk version."""
    flags = {
        name: value for name, value in hidden[key].items()
        if name not in {"version", "resolved", "integrity"}
    }
    hidden[key] = _fake_entry(key, old_version, flags)
    disk[key] = old_version


def _write_synthetic_project(
    project: Path, root: dict, hidden: dict, disk: dict, *,
    raw_hidden: str | None = None, include_hidden: bool = True,
) -> None:
    """Write a synthetic desktop project for guard diagnostics without running npm."""
    manifest = _copy_guard(project)
    root_entry = {"name": manifest["name"], "version": manifest["version"]}
    _write_json(project / "package-lock.json", {
        "name": manifest["name"], "version": manifest["version"], "lockfileVersion": 3,
        "requires": True, "packages": {"": root_entry, **root},
    })
    node_modules = project / "node_modules"
    node_modules.mkdir(parents=True, exist_ok=True)
    if include_hidden:
        hidden_path = node_modules / ".package-lock.json"
        if raw_hidden is not None:
            _write_bytes(hidden_path, raw_hidden.encode("utf-8"))
        else:
            _write_json(hidden_path, {"lockfileVersion": 3, "requires": True, "packages": hidden})
    _write_disk(project, disk)


def _stale_case(case: str) -> tuple[dict, dict, dict, str | None, bool]:
    """Build one stale-state case from the base synthetic lock fixtures."""
    root, hidden, disk = _synthetic_state()
    raw_hidden, include_hidden = None, True
    if case == "old_electron":
        _set_old_package(hidden, disk, "node_modules/electron", STALE_VERSIONS["electron"])
    elif case == "old_nested_tar":
        _set_old_package(hidden, disk, "node_modules/electron/node_modules/tar", STALE_VERSIONS["tar"])
    elif case == "missing_required":
        for table in (hidden, disk):
            table.pop("node_modules/electron-updater")
    elif case == "corrupted_hidden":
        raw_hidden = "{not valid json"
    elif case == "missing_hidden":
        include_hidden = False
    elif case == "hidden_extra":
        key = "node_modules/stowaway"
        hidden[key] = _fake_entry(key, "9.9.9")
        disk[key] = "9.9.9"
    elif case == "disk_version_mismatch":
        disk["node_modules/electron"] = STALE_VERSIONS["electron"]
    elif case == "hidden_integrity_mismatch":
        hidden["node_modules/electron"]["integrity"] = "sha512-changed"
    elif case == "hidden_resolved_mismatch":
        hidden["node_modules/electron"]["resolved"] = "vendor/other.tgz"
    elif case == "installed_optional_mismatch":
        disk["node_modules/installed-optional"] = STALE_VERSIONS["optional"]
    elif case == "installed_optional_missing":
        del disk["node_modules/installed-optional"]
    elif case == "old_installed_optional":
        _set_old_package(hidden, disk, "node_modules/installed-optional", STALE_VERSIONS["optional"])
    elif case == "missing_npm":
        _set_old_package(hidden, disk, "node_modules/electron", STALE_VERSIONS["electron"])
    else:
        raise AssertionError(f"unknown stale case: {case}")
    return root, hidden, disk, raw_hidden, include_hidden


def _write_local_project(project: Path, *, stale: bool) -> None:
    """Write a real-script desktop project backed by small offline local tarballs."""
    manifest = _copy_guard(project)
    for event, name in (("bundle", "bundle-cli.js"), ("dev-app", "dev-app.js")):
        _write_js(project / "scripts" / name, _recorder_js(event))
    dependencies = {"electron-updater": "3.0.0", "semver": "4.0.0"}
    dev_dependencies = {"electron": ELECTRON_VERSION, "electron-builder": "5.0.0", "tar": TAR_VERSION}
    optional_dependencies = {"installed-optional": OPTIONAL_VERSION}
    manifest["dependencies"] = _file_specs(dependencies)
    manifest["devDependencies"] = _file_specs(dev_dependencies)
    manifest["optionalDependencies"] = _file_specs(optional_dependencies)
    manifest.pop("overrides", None)
    _write_json(project / "package.json", manifest)

    root_packages: dict[str, dict] = {}
    groups = ((dependencies, {}), (dev_dependencies, {"dev": True}),
              (optional_dependencies, {"optional": True}))
    for group, flags in groups:
        for name, version in group.items():
            builder = name == "electron-builder"
            package_manifest = {"name": name, "version": version}
            if builder:
                package_manifest["bin"] = {"electron-builder": "bin/electron-builder.js"}
            files = {"package.json": (
                (json.dumps(package_manifest, indent=2) + "\n").encode("utf-8"), 0o644,
            )}
            tarball = project / "vendor" / f"{name}-{version}.tgz"
            if builder:
                files["bin/electron-builder.js"] = (_node_script("builder").encode("utf-8"), 0o755)
            _make_tarball(tarball, files)
            integrity = base64.b64encode(hashlib.sha512(tarball.read_bytes()).digest()).decode()
            entry = {"version": version, "resolved": f"file:vendor/{name}-{version}.tgz",
                     "integrity": f"sha512-{integrity}", **flags}
            if builder:
                entry["bin"] = {"electron-builder": "bin/electron-builder.js"}
            root_packages[f"node_modules/{name}"] = entry

    root_entry = {key: manifest.get(key) for key in (
        "license", "dependencies", "devDependencies", "optionalDependencies", "engines")}
    root_entry.update(name=manifest["name"], version=manifest["version"])
    root_lock = {"name": manifest["name"], "version": manifest["version"],
                 "lockfileVersion": 3, "requires": True,
                 "packages": {"": root_entry, **root_packages}}
    _write_json(project / "package-lock.json", root_lock)

    node_modules = project / "node_modules"
    node_modules.mkdir(parents=True, exist_ok=True)
    hidden_packages = {key: dict(entry) for key, entry in root_packages.items()}
    disk = {key: entry["version"] for key, entry in hidden_packages.items()}
    if stale:
        stale_packages = (("electron", STALE_VERSIONS["electron"]),
                          ("tar", STALE_VERSIONS["tar"]),
                          ("installed-optional", STALE_VERSIONS["optional"]))
        for name, old_version in stale_packages:
            _set_old_package(hidden_packages, disk, f"node_modules/{name}", old_version)
    _write_json(node_modules / ".package-lock.json", {
        "lockfileVersion": 3, "requires": True, "packages": hidden_packages,
    })
    _write_disk(project, disk)


def _write_stub(tmp_path: Path) -> Path:
    """Write a diagnostic npm stub that records its invocation without installing."""
    stub = tmp_path / "stub npm & tools" / "diagnostic-npm.js"
    _write_js(stub, '''"use strict";
const fs = require("node:fs");
fs.appendFileSync(process.env.ENSURE_TEST_LOG, JSON.stringify({
  event: "npm",
  args: process.argv.slice(2),
  cwd: process.cwd(),
}) + "\\n");
''')
    return stub


def _isolated_env(tmp_path: Path, project: Path, log: Path, **updates: str) -> dict[str, str]:
    """Return an offline environment with isolated homes, caches and tool PATH."""
    base = tmp_path / "isolated-env"
    home, cache, temp, freehand = (base / name for name in ("home", "cache", "temp", "freehand"))
    for directory in (home, cache, temp, freehand):
        directory.mkdir(parents=True, exist_ok=True)
    userconfig, globalconfig = base / "user.npmrc", base / "global.npmrc"
    userconfig.write_text("", encoding="utf-8")
    globalconfig.write_text("", encoding="utf-8")
    bin_dir = base / "bin"
    bin_dir.mkdir()
    if NODE and NPM:
        if os.name == "nt":
            wrappers = {
                "node.cmd": b'@echo off\r\n"%ENSURE_TEST_NODE%" %*\r\nexit /b %ERRORLEVEL%\r\n',
                "npm.cmd": b'@echo off\r\ncall "%ENSURE_TEST_NPM%" %*\r\nexit /b %ERRORLEVEL%\r\n',
            }
            for name, content in wrappers.items():
                _write_bytes(bin_dir / name, content)
        else:
            os.symlink(NODE, bin_dir / "node")
            os.symlink(NPM, bin_dir / "npm")
            # * npm resolves sh by name from PATH; isolate it to /bin/sh on POSIX.
            os.symlink("/bin/sh", bin_dir / "sh")
    path_parts = [str(bin_dir)]
    if os.name == "nt":
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        path_parts.append(str(Path(system_root) / "System32"))
    managed = {
        "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_CACHE_HOME",
        "TEMP", "TMP", "FREEHAND_HOME", "NODE_ENV", "NODE_OPTIONS", "NPM_EXECPATH", "PATH",
        "PATHEXT", "ENSURE_TEST_PROJECT", "ENSURE_TEST_LOG", "ENSURE_TEST_NODE", "ENSURE_TEST_NPM",
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    }
    env = {
        key: value for key, value in os.environ.items()
        if key.upper() not in managed
        and not key.upper().startswith(("NPM_CONFIG_", "NPM_PACKAGE_", "NPM_LIFECYCLE_"))
    }
    env.update({
        "HOME": str(home), "USERPROFILE": str(home), "APPDATA": str(home),
        "LOCALAPPDATA": str(home), "XDG_CONFIG_HOME": str(home), "XDG_CACHE_HOME": str(cache),
        "TEMP": str(temp), "TMP": str(temp), "TMPDIR": str(temp), "FREEHAND_HOME": str(freehand),
        "PATH": os.pathsep.join(path_parts), "PATHEXT": ".COM;.EXE;.BAT;.CMD",
        "npm_config_cache": str(cache / "npm"), "npm_config_userconfig": str(userconfig),
        "npm_config_globalconfig": str(globalconfig), "npm_config_offline": "true",
        "npm_config_audit": "false", "npm_config_fund": "false",
        "npm_config_update_notifier": "false", "npm_config_registry": "http://127.0.0.1:9/",
        "NO_COLOR": "1", "ENSURE_TEST_PROJECT": str(project), "ENSURE_TEST_LOG": str(log),
        "ENSURE_TEST_NODE": NODE or "", "ENSURE_TEST_NPM": NPM or "",
    })
    env.update(updates)
    return env


def _run(command: list, cwd: Path, env: dict[str, str], timeout: int = 120):
    """Run a subprocess without a visible window."""
    return subprocess.run(
        [str(part) for part in command],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=NO_WINDOW,
    )


def _events(log: Path) -> list[dict]:
    """Read recorded build-boundary or stub events."""
    if not log.exists():
        return []
    return [
        json.loads(line)
        for line in log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _versions(event: dict) -> dict:
    """Extract the observable installed package versions from an event."""
    return {key: event.get(key) for key in EXPECTED_VERSIONS}


def _assert_build(log: Path, terminal_event: str) -> None:
    """Assert bundle and terminal boundary events observed all expected versions."""
    events = _events(log)
    assert [event["event"] for event in events] == ["bundle", terminal_event]
    for event in events:
        assert _versions(event) == EXPECTED_VERSIONS


@pytest.mark.parametrize(("entry", "terminal_event"), [("app", "dev-app"), ("dist", "builder")])
@requires_npm
def test_real_build_blocks_failed_install_repairs_and_skips_warm_install(
    tmp_path, entry, terminal_event
):
    """Real app/dist reject failed installs, retry offline, then skip warm installs."""
    project = tmp_path / f"desktop build {entry}"
    _write_local_project(project, stale=True)
    tarball = project / "vendor" / "semver-4.0.0.tgz"
    saved = tarball.read_bytes()
    tarball.unlink()
    log = tmp_path / "events.jsonl"
    env = _isolated_env(tmp_path, project, log)
    env.update({"NODE_ENV": "production", "NPM_CONFIG_OMIT": "dev",
                "NPM_CONFIG_PRODUCTION": "true"})
    failed = _run([NPM, "run", entry], project, env)
    assert failed.returncode != 0
    assert _events(log) == []
    tarball.write_bytes(saved)
    result = _run([NPM, "run", entry], project, env)
    assert result.returncode == 0, result.stdout + result.stderr
    _assert_build(log, terminal_event)
    sentinel = project / "node_modules" / ".keep-warm"
    sentinel.write_text("keep", encoding="utf-8")
    hidden = project / "node_modules" / ".package-lock.json"
    hidden_before = hidden.read_bytes()
    log.unlink()
    warm = _run([NPM, "run", entry], project, env)
    assert warm.returncode == 0, warm.stdout + warm.stderr
    _assert_build(log, terminal_event)
    assert sentinel.read_text(encoding="utf-8") == "keep"
    assert hidden.read_bytes() == hidden_before


@requires_npm
def test_direct_bundle_cli_skips_guard(tmp_path):
    """The direct bundle:cli script never repairs or modifies a stale tree."""
    project = tmp_path / "desktop bundle only"
    _write_local_project(project, stale=True)
    hidden = project / "node_modules" / ".package-lock.json"
    hidden_before = hidden.read_bytes()
    log = tmp_path / "events.jsonl"
    env = _isolated_env(tmp_path, project, log)

    result = _run([NPM, "run", "bundle:cli"], project, env)
    assert result.returncode == 0, result.stdout + result.stderr
    events = _events(log)
    assert [event["event"] for event in events] == ["bundle"]
    assert _versions(events[0]) == STALE_VERSIONS
    assert hidden.read_bytes() == hidden_before


@pytest.mark.parametrize("case", STALE_CASES)
@requires_node
def test_guard_detects_stale_state_and_rejects_unrepaired_noop(tmp_path, case):
    """Stale lock/hidden/disk states request npm ci and fail when nothing is repaired."""
    project = tmp_path / "desktop build & deps"
    root, hidden, disk, raw_hidden, include_hidden = _stale_case(case)
    _write_synthetic_project(project, root, hidden, disk,
                             raw_hidden=raw_hidden, include_hidden=include_hidden)
    hidden_path = project / "node_modules" / ".package-lock.json"
    hidden_before = hidden_path.read_bytes() if hidden_path.exists() else None
    sentinel = project / "node_modules" / ".keep-install"
    sentinel.write_text("keep", encoding="utf-8")
    log = tmp_path / "events.jsonl"
    if case == "missing_npm":
        env = _isolated_env(tmp_path, project, log)
    else:
        stub = _write_stub(tmp_path)
        env = _isolated_env(tmp_path, project, log, npm_execpath=str(stub),
                            NODE_ENV="production", NPM_CONFIG_OMIT="dev",
                            NPM_CONFIG_INCLUDE="prod")
    result = _run([NODE, project / "scripts" / "ensure-deps.js"], project, env)
    assert result.returncode != 0, result.stdout + result.stderr
    events = _events(log)
    if case != "missing_npm":
        assert len(events) == 1, events
        assert events[0]["args"] == ["ci", "--include=dev"]
        assert Path(events[0]["cwd"]).resolve() == project.resolve()
    else:
        assert events == []
    assert sentinel.read_text(encoding="utf-8") == "keep"
    hidden_after = hidden_path.read_bytes() if hidden_path.exists() else None
    assert hidden_after == hidden_before


@requires_node
def test_guard_accepts_omitted_optional_and_dev_optional_without_install(tmp_path):
    """A clean tree with omitted optional/devOptional packages exits without invoking npm."""
    project = tmp_path / "desktop clean"
    root, hidden, disk = _synthetic_state()
    _write_synthetic_project(project, root, hidden, disk)
    hidden_path = project / "node_modules" / ".package-lock.json"
    hidden_before = hidden_path.read_bytes()
    sentinel = project / "node_modules" / ".keep-install"
    sentinel.write_text("keep", encoding="utf-8")
    log = tmp_path / "events.jsonl"
    stub = _write_stub(tmp_path)
    env = _isolated_env(tmp_path, project, log, npm_execpath=str(stub),
                        NODE_ENV="production", NPM_CONFIG_OMIT="dev")
    result = _run([NODE, project / "scripts" / "ensure-deps.js"], project, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _events(log) == []
    assert sentinel.read_text(encoding="utf-8") == "keep"
    assert hidden_path.read_bytes() == hidden_before
