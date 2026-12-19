"""Harbor Python 3.12 contract: run.sh interpreter selection, adapter setup/run, and the opt-in Docker image."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

import pytest

from fakes import make_session

DOCKER_IMAGE = "python:3.11-slim-bookworm"
FLAT_PRICING = {"input": 1e-5, "cached_input": 1e-6, "output": 5e-5}
_UNSET = object()


@dataclass
class _ExecResult:
    stdout: str
    stderr: str
    return_code: int


@dataclass
class _ExecCall:
    command: str
    cwd: str | None
    env: dict[str, str] | None
    result: _ExecResult


def _bash() -> str:
    if os.name == "nt":
        from freehand.runtime.shellenv import resolve_windows_bash
        return resolve_windows_bash(os.environ)
    return shutil.which("bash") or "/bin/bash"


def _posix(path: Path) -> str:
    resolved = Path(path).resolve()
    if os.name != "nt":
        return str(resolved)
    drive, rest = os.path.splitdrive(str(resolved))
    return "/" + drive[0].lower() + "/" + rest.replace("\\", "/")


def _host_path(path: str) -> Path:
    if os.name == "nt":
        match = re.match(r"^/([a-zA-Z])/(.*)$", path)
        if match:
            return Path(f"{match.group(1).upper()}:/{match.group(2)}")
    return Path(path)


def _write_script(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.replace("\r\n", "\n").encode("utf-8"))
    if os.name == "nt":
        subprocess.run([_bash(), "-c", f"chmod +x {shlex.quote(_posix(path))}"], check=True)
    else:
        path.chmod(0o755)
    return path


def _shell_dirs() -> list[str]:
    if os.name == "nt":
        root = Path(_bash()).resolve().parent.parent
        return [str(root / "usr" / "bin"), str(root / "bin")]
    return ["/usr/bin", "/bin"]


def _set_env(env: dict[str, str], key: str, value: str | None) -> None:
    for existing in [name for name in env if name.upper() == key.upper()]:
        del env[existing]
    if value is not None:
        env[key] = value


def _old_python_script(marker: Path | None = None) -> str:
    lines = [
        "#!/usr/bin/env bash",
        'for arg in "$@"; do',
        '  if [ "$arg" = "-c" ]; then printf False; exit 0; fi',
        "done",
    ]
    if marker is not None:
        lines.append(f"printf 'old-python\\n' >> {shlex.quote(_posix(marker))}")
    lines.append("exit 0")
    return "\n".join(lines) + "\n"


def _wrapper_script(marker: Path | None = None) -> str:
    lines = ["#!/usr/bin/env bash"]
    if marker is not None:
        lines.append(f"printf 'used\\n' >> {shlex.quote(_posix(marker))}")
    lines.append(f'exec {shlex.quote(sys.executable)} "$@"')
    return "\n".join(lines) + "\n"


def _candidate_names() -> list[str]:
    names = ["python3", "python3.12", "python3.13", "python3.14", "python3.15"]
    if os.name == "nt":
        names.insert(0, "python.exe")
    return names


def _session(tmp_path: Path, directory: str = "session") -> Path:
    h = make_session(tmp_path / f"case-{uuid.uuid4().hex[:8]}", "http://127.0.0.1:1")
    if directory != "session":
        target = h.parent / directory
        h.rename(target)
        h = target
    return h


def _stub_agent(h: Path, exit_code: int = 0) -> Path:
    info = h / "agent-ran.json"
    (h / "src" / "agent.py").write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "Path('agent-ran.json').write_text(json.dumps({"
        "'executable': sys.executable, 'version': list(sys.version_info[:3]), "
        "'session': os.environ.get('FREEHAND_SESSION')}))\n"
        "print('AGENT-STDOUT')\n"
        "print('AGENT-STDERR', file=sys.stderr)\n"
        f"raise SystemExit({exit_code})\n",
        encoding="utf-8",
    )
    return info


def _run_sh(h: Path, *, path_dirs: list[Path], freehand_python: str | None = _UNSET,
            virtual_env: Path | None = _UNSET, timeout: int = 30) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    _set_env(env, "PATH", os.pathsep.join([str(d) for d in path_dirs] + _shell_dirs()))
    _set_env(env, "VIRTUAL_ENV", None if virtual_env is _UNSET else str(virtual_env))
    _set_env(env, "FREEHAND_PYTHON", None if freehand_python is _UNSET else freehand_python)
    _set_env(env, "FREEHAND_SESSION", str(h))
    return subprocess.run([_bash(), str(h / "src" / "run.sh")], env=env, capture_output=True, text=True,
                          timeout=timeout)


def _decoy_dir(base: Path, marker: Path) -> Path:
    decoys = base / "decoy-bin"
    for name in _candidate_names():
        _write_script(decoys / name, _wrapper_script(marker))
    return decoys


def test_run_sh_explicit_absolute_python_runs_agent_not_path(tmp_path):
    h = _session(tmp_path, "session with space")
    info = _stub_agent(h, exit_code=7)
    decoy_marker = tmp_path / "decoy.marker"
    decoys = _decoy_dir(tmp_path, decoy_marker)
    result = _run_sh(h, path_dirs=[decoys], freehand_python=sys.executable)
    assert result.returncode == 7, result.stderr
    assert "AGENT-STDOUT" in result.stdout
    assert "AGENT-STDERR" not in result.stderr
    assert "AGENT-STDERR" in (h / "log" / "stderr.log").read_text(encoding="utf-8")
    assert not decoy_marker.exists()
    ran = json.loads(info.read_text(encoding="utf-8"))
    assert Path(ran["executable"]).resolve() == Path(sys.executable).resolve()
    assert tuple(ran["version"]) >= (3, 12)
    assert Path(ran["session"]).resolve() == h.resolve()


@pytest.mark.parametrize("kind", ["empty", "relative", "dot-relative", "missing", "old"])
def test_run_sh_rejects_unusable_explicit_python_without_fallback(tmp_path, kind):
    h = _session(tmp_path)
    info = _stub_agent(h)
    fallback_marker = tmp_path / "fallback.marker"
    old_marker = tmp_path / "old.marker"
    decoys = _decoy_dir(tmp_path, fallback_marker)
    old = _write_script(tmp_path / "old-bin" / "python3", _old_python_script(old_marker))
    value = {
        "empty": "",
        "relative": "python3",
        "dot-relative": "./python3",
        "missing": str(tmp_path / "missing" / "python3.12"),
        "old": str(old),
    }[kind]
    result = _run_sh(h, path_dirs=[decoys], freehand_python=value)
    assert result.returncode != 0
    assert result.stderr.strip()
    assert not info.exists()
    assert not fallback_marker.exists()
    assert not old_marker.exists()


def test_run_sh_direct_skips_older_path_python_and_runs_compatible(tmp_path):
    h = _session(tmp_path)
    info = _stub_agent(h)
    old_marker = tmp_path / "old.marker"
    good_marker = tmp_path / "good.marker"
    old_bin = tmp_path / "old-bin"
    old_bin.mkdir()
    old_names = ["python3", "python.exe"] if os.name == "nt" else ["python3"]
    for name in old_names:
        _write_script(old_bin / name, _old_python_script(old_marker))
    good_bin = tmp_path / "good-bin"
    _write_script(good_bin / "python3.12", _wrapper_script(good_marker))
    result = _run_sh(h, path_dirs=[old_bin, good_bin])
    assert result.returncode == 0, result.stderr
    assert good_marker.exists() and not old_marker.exists()
    ran = json.loads(info.read_text(encoding="utf-8"))
    assert tuple(ran["version"]) >= (3, 12)


def test_run_sh_direct_fails_when_no_compatible_python_is_available(tmp_path):
    h = _session(tmp_path)
    info = _stub_agent(h)
    old_bin = tmp_path / "old-bin"
    old_bin.mkdir()
    for name in _candidate_names():
        _write_script(old_bin / name, _old_python_script())
    result = _run_sh(h, path_dirs=[old_bin])
    assert result.returncode != 0
    assert result.stderr.strip()
    assert not info.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows run.sh prefers a virtualenv python.exe")
def test_run_sh_direct_windows_virtualenv_is_preferred(tmp_path):
    h = _session(tmp_path)
    info = _stub_agent(h)
    venv_marker = tmp_path / "venv.marker"
    old_marker = tmp_path / "old.marker"
    venv_dir = tmp_path / "venv"
    _write_script(venv_dir / "Scripts" / "python.exe", _wrapper_script(venv_marker))
    old_bin = tmp_path / "old-bin"
    old_bin.mkdir()
    _write_script(old_bin / "python3", _old_python_script(old_marker))
    result = _run_sh(h, path_dirs=[old_bin], virtual_env=venv_dir)
    assert result.returncode == 0, result.stderr
    assert venv_marker.exists() and not old_marker.exists()
    ran = json.loads(info.read_text(encoding="utf-8"))
    assert tuple(ran["version"]) >= (3, 12)


# * Harbor adapter boundary
def _load_adapter(monkeypatch):
    harbor = ModuleType("harbor")
    agents = ModuleType("harbor.agents")
    agents_base = ModuleType("harbor.agents.base")
    environments = ModuleType("harbor.environments")
    environments_base = ModuleType("harbor.environments.base")
    models = ModuleType("harbor.models")
    models_agent = ModuleType("harbor.models.agent")
    models_context = ModuleType("harbor.models.agent.context")

    class BaseAgent:
        def __init__(self, logs_dir, model_name=None, logger=None, mcp_servers=None, skills_dir=None, *args,
                     extra_env=None, load_trajectory=None, environment_logs_dir=None, **kwargs):
            self.logs_dir = Path(logs_dir)
            self.logs_dir.mkdir(parents=True, exist_ok=True)
            self.model_name = model_name
            self.logger = logger or logging.getLogger("tests.harbor")

    class BaseEnvironment:
        pass

    class AgentContext:
        pass

    agents_base.BaseAgent = BaseAgent
    environments_base.BaseEnvironment = BaseEnvironment
    models_context.AgentContext = AgentContext
    modules = {
        "harbor": harbor,
        "harbor.agents": agents,
        "harbor.agents.base": agents_base,
        "harbor.environments": environments,
        "harbor.environments.base": environments_base,
        "harbor.models": models,
        "harbor.models.agent": models_agent,
        "harbor.models.agent.context": models_context,
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    source = Path(__file__).resolve().parents[1] / "src" / "freehand" / "integrations" / "harbor.py"
    spec = importlib.util.spec_from_file_location(f"freehand_harbor_{uuid.uuid4().hex}", source)
    assert spec is not None and spec.loader is not None
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    return adapter


class _LocalEnvironment:
    def __init__(self, root: str, *, stub_bin: Path):
        self.root = root
        self.bash = _bash()
        self.exec_calls: list[_ExecCall] = []
        self.default_cwd = _host_path(root).parent
        env = dict(os.environ)
        strip = {"VIRTUAL_ENV", "FREEHAND_PYTHON", "FREEHAND_SESSION", "FREEHAND_BASH", "PYTHONPATH",
                 "PYTHONHOME", "PYTHONSTARTUP"}
        for key in list(env):
            if key.upper() in strip or key.upper().startswith("UV_"):
                del env[key]
        _set_env(env, "PATH", os.pathsep.join([str(stub_bin), *_shell_dirs()]))
        self.base_env = env

    @staticmethod
    def _localize_env(env: dict[str, str]) -> dict[str, str]:
        if os.name != "nt":
            return env
        localized = {}
        for key, value in env.items():
            if isinstance(value, str) and re.match(r"^/[a-zA-Z]/", value):
                localized[key] = _host_path(value).as_posix()
            else:
                localized[key] = value
        return localized

    async def exec(self, command: str, cwd: str | None = None, env: dict[str, str] | None = None, **kwargs):
        host_cwd = _host_path(cwd) if cwd else self.default_cwd
        run_env = dict(self.base_env)
        if env:
            run_env.update(env)
        run_env = self._localize_env(run_env)
        proc = subprocess.run([self.bash, "-c", command], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              cwd=str(host_cwd), env=run_env, text=True, timeout=120)
        result = _ExecResult(proc.stdout or "", "", proc.returncode)
        self.exec_calls.append(_ExecCall(command, cwd, None if env is None else dict(env), result))
        return result

    async def upload_dir(self, src: Path, dst: str):
        destination = _host_path(dst)
        destination.mkdir(parents=True, exist_ok=True)
        shutil.copytree(Path(src), destination, dirs_exist_ok=True)

    async def upload_file(self, src: Path, dst: str):
        destination = _host_path(dst)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(Path(src), destination)

    async def download_dir(self, src: str, dst: Path):
        destination = Path(dst)
        destination.mkdir(parents=True, exist_ok=True)
        shutil.copytree(_host_path(src), destination, dirs_exist_ok=True)


class _InstallerResponseEnvironment(_LocalEnvironment):
    """Local shell with the installer's reported output replaced by a container response."""

    def __init__(self, root: str, *, stub_bin: Path, response: _ExecResult):
        super().__init__(root, stub_bin=stub_bin)
        self.response = response
        self.response_applied = False

    async def exec(self, command: str, cwd: str | None = None, env: dict[str, str] | None = None, **kwargs):
        result = await super().exec(command, cwd=cwd, env=env, **kwargs)
        if "FREEHAND_PYTHON=/" in (result.stdout or ""):
            self.response_applied = True
            return self.response
        return result


def _provision_offline_stubs(base: Path, *, uv_fail: bool = False) -> Path:
    stub_bin = base / "stub-bin"
    old_marker = base / "old-python.marker"
    for name in _candidate_names():
        _write_script(stub_bin / name, _old_python_script(old_marker))
    wrapper_body = "#!/usr/bin/env bash\nexec " + shlex.quote(sys.executable) + ' "$@"\n'
    noise = "downloading cpython-3.12 for test\nextracting runtime files\nFREEHAND_PYTHON=bin/python\n"
    if uv_fail:
        uv_body = (
            "#!/usr/bin/env bash\n"
            'case " $* " in\n'
            '  *" --help "*) exit 0 ;;\n'
            "esac\n"
            "echo 'uv: simulated download failure' >&2\n"
            "exit 3\n"
        )
    else:
        uv_body = (
            "#!/usr/bin/env bash\n"
            "set -eu\n"
            'case " $* " in\n'
            '  *" --help "*) exit 0 ;;\n'
            "esac\n"
            'py="$UV_PYTHON_INSTALL_DIR/bin/python3.12"\n'
            'if [ "$1 $2" = "python find" ]; then\n'
            '    [ -x "$py" ] || exit 1\n'
            '    printf \'%s\\n\' "$py"\n'
            "    exit 0\n"
            "fi\n"
            'if [ "$1 $2" = "python install" ]; then\n'
            '    mkdir -p "$(dirname "$py")"\n'
            f"    printf '%s' {shlex.quote(wrapper_body)} > \"$py\"\n"
            '    chmod +x "$py"\n'
            f"    printf '%s' {shlex.quote(noise)} >&2\n"
            "    exit 0\n"
            "fi\n"
            'echo "unexpected uv arguments: $*" >&2\n'
            "exit 2\n"
        )
    _write_script(stub_bin / "uv", uv_body)
    return stub_bin


def _local_case(tmp_path: Path, monkeypatch, *, response: _ExecResult | None = None):
    adapter = _load_adapter(monkeypatch)
    base = tmp_path / f"local-{uuid.uuid4().hex[:8]}"
    base.mkdir(parents=True)
    root_host = base / "container root" / "session dir"
    root_host.parent.mkdir(parents=True)
    stub_bin = _provision_offline_stubs(base)
    if response is None:
        env = _LocalEnvironment(_posix(root_host), stub_bin=stub_bin)
    else:
        env = _InstallerResponseEnvironment(_posix(root_host), stub_bin=stub_bin, response=response)
    return adapter, env, root_host, base


def _run_envs(env) -> list[dict[str, str]]:
    return [call.env for call in env.exec_calls if call.env is not None]


def _setup_paths(env) -> list[str]:
    paths = []
    for call in env.exec_calls:
        for line in (call.result.stdout or "").splitlines():
            if line.startswith("FREEHAND_PYTHON=/"):
                paths.append(line.removeprefix("FREEHAND_PYTHON="))
    return paths


@pytest.mark.parametrize("stdout,return_code", [
    ("installer noise\n/freehand\n", 0),
    ("FREEHAND_PYTHON=/opt/a/python\nFREEHAND_PYTHON=/opt/b/python\n/freehand\n", 0),
    ("FREEHAND_PYTHON=bin/python\n/freehand\n", 0),
    ("FREEHAND_PYTHON=/opt/python\n/freehand\n", 1),
], ids=["missing", "ambiguous", "non-absolute", "failed"])
def test_setup_rejects_unusable_python_responses_and_refuses_run(tmp_path, monkeypatch, stdout, return_code):
    adapter, env, root_host, _ = _local_case(
        tmp_path, monkeypatch, response=_ExecResult(stdout, "", return_code))
    agent = adapter.FreehandAgent(tmp_path / "logs", "fake-model", session_root=_posix(root_host))
    with pytest.raises(RuntimeError):
        asyncio.run(agent.run("task", env, adapter.AgentContext()))
    assert not root_host.exists()
    with pytest.raises(RuntimeError):
        asyncio.run(agent.setup(env))
    assert env.response_applied
    assert not (root_host / "prompt.md").exists()
    assert not (root_host / "config.json").exists()
    assert not (root_host / "src" / "run.sh").exists()
    with pytest.raises(RuntimeError):
        asyncio.run(agent.run("task", env, adapter.AgentContext()))
    assert not (root_host / "prompt.md").exists()
    assert not (root_host / "src" / "run.sh").exists()


def test_setup_extracts_one_path_from_noisy_stdout_and_passes_it_to_run(tmp_path, monkeypatch):
    adapter, env, root_host, _ = _local_case(tmp_path, monkeypatch)
    agent = adapter.FreehandAgent(
        tmp_path / "logs", "proxy/gpt-6-astra", session_root=_posix(root_host),
        api_base="http://127.0.0.1:1/v1", max_cost_usd="-1")
    asyncio.run(agent.setup(env))
    paths = _setup_paths(env)
    assert len(paths) == 1
    selected = paths[0]
    selected_host = _host_path(selected)
    assert selected_host.is_file()
    assert selected_host.resolve().parents[2] == root_host.with_name(root_host.name + ".tools").resolve()
    asyncio.run(agent.run("say hi", env, adapter.AgentContext()))
    run_calls = [call for call in env.exec_calls if call.env is not None]
    assert len(run_calls) == 1
    run_env = run_calls[0].env
    assert set(run_env) == {"FREEHAND_SESSION", "FREEHAND_PYTHON"}
    assert _host_path(run_env["FREEHAND_SESSION"]).resolve() == root_host.resolve()
    assert _host_path(run_env["FREEHAND_PYTHON"]).resolve() == selected_host.resolve()
    assert _host_path(run_calls[0].cwd).resolve() == root_host.resolve()
    assert run_calls[0].command.endswith("/src/run.sh")
    meta = json.loads((tmp_path / "logs" / "harness" / ".state" / "meta.json").read_text(encoding="utf-8"))
    assert meta["model_calls"] == 0 and meta["status"] not in ("error", "running")


def test_adapter_real_setup_run_config_and_ab_overrides_offline(tmp_path, monkeypatch, isolated_home):
    adapter, env, root_host, _ = _local_case(tmp_path, monkeypatch)
    host_config = isolated_home / "config.json"
    host_config.parent.mkdir(parents=True, exist_ok=True)
    host_config.write_text(json.dumps({"model": "host-model", "host_marker": True}), encoding="utf-8")
    original_host = host_config.read_bytes()
    first = adapter.FreehandAgent(
        tmp_path / "logs1", "proxy/gpt-6-astra", session_root=_posix(root_host),
        api_base="http://127.0.0.1:1/v1", reasoning_effort="low", max_turns="5", max_cost_usd="-1",
        unknown_option="ignored")
    asyncio.run(first.setup(env))
    asyncio.run(first.run("first task", env, adapter.AgentContext()))
    assert host_config.read_bytes() == original_host
    run_envs = _run_envs(env)
    assert len(run_envs) == 1
    session = run_envs[0]["FREEHAND_SESSION"]
    python = run_envs[0]["FREEHAND_PYTHON"]
    assert _host_path(session).resolve() == root_host.resolve()
    assert python.startswith("/") and python.startswith(session + ".tools/")
    assert not python.startswith(session + "/")
    harness = tmp_path / "logs1" / "harness"
    cfg = json.loads((harness / "config.json").read_text(encoding="utf-8"))
    assert cfg["model"] == "gpt-6-astra"
    assert cfg["api_base"] == "http://127.0.0.1:1/v1"
    assert cfg["stream"] is False and cfg["prompt_cache_key"] is False and cfg["auth"] == "api_key"
    assert cfg["pricing_per_token"] == FLAT_PRICING
    assert cfg["reasoning_effort"] == "low" and cfg["max_turns"] == 5 and cfg["max_cost_usd"] == -1
    assert cfg["file_tools"]["enabled"] is True and cfg["bash_jobs"]["enabled"] is True
    assert "unknown_option" not in cfg
    meta1 = json.loads((harness / ".state" / "meta.json").read_text(encoding="utf-8"))
    assert meta1["model_calls"] == 0 and meta1["status"] not in ("error", "running")

    second = adapter.FreehandAgent(
        tmp_path / "logs2", "other/model-b", session_root=_posix(root_host), api_base="http://127.0.0.1:9/v1",
        reasoning_effort="high", pricing_per_token='{"input": 2e-5, "output": 1e-5}', max_cost_usd="-1")
    asyncio.run(second.setup(env))
    asyncio.run(second.run("second task", env, adapter.AgentContext()))
    assert host_config.read_bytes() == original_host
    cfg2 = json.loads((tmp_path / "logs2" / "harness" / "config.json").read_text(encoding="utf-8"))
    assert cfg2["model"] == "model-b"
    assert cfg2["reasoning_effort"] == "high" and cfg2["max_turns"] == 1000
    assert cfg2["pricing_per_token"] == {"input": 2e-5, "output": 1e-5}
    assert cfg2["api_base"] == "http://127.0.0.1:9/v1"
    assert cfg2["stream"] is False and cfg2["prompt_cache_key"] is False and cfg2["auth"] == "api_key"


def test_adapter_failed_bootstrap_does_not_launch(tmp_path, monkeypatch):
    adapter = _load_adapter(monkeypatch)
    base = tmp_path / "failed-bootstrap"
    base.mkdir()
    root_host = base / "session"
    stub_bin = _provision_offline_stubs(base, uv_fail=True)
    env = _LocalEnvironment(_posix(root_host), stub_bin=stub_bin)
    agent = adapter.FreehandAgent(tmp_path / "logs", "fake-model", session_root=_posix(root_host))
    with pytest.raises(RuntimeError):
        asyncio.run(agent.setup(env))
    assert not (root_host / "prompt.md").exists()
    assert not (root_host / "config.json").exists()
    assert not (root_host / "src" / "run.sh").exists()
    with pytest.raises(RuntimeError):
        asyncio.run(agent.run("task", env, adapter.AgentContext()))
    assert not (root_host / "prompt.md").exists()
    assert not (root_host / "src" / "run.sh").exists()
    assert not (root_host / ".state" / "meta.json").exists()


def test_adapter_run_propagates_launch_failure(tmp_path, monkeypatch):
    adapter, env, root_host, _ = _local_case(tmp_path, monkeypatch)
    agent = adapter.FreehandAgent(tmp_path / "logs", "fake-model", session_root=_posix(root_host),
                                  api_base="http://127.0.0.1:1/v1", max_cost_usd="-1")
    asyncio.run(agent.setup(env))
    selected = _setup_paths(env)[0]
    wrapper = _host_path(selected)
    _write_script(wrapper, "#!/usr/bin/env bash\n"
                           'for arg in "$@"; do\n'
                           '  if [ "$arg" = "-c" ]; then printf True; exit 0; fi\n'
                           "done\n"
                           "echo 'agent failed' >&2\n"
                           "exit 4\n")
    with pytest.raises(RuntimeError):
        asyncio.run(agent.run("task", env, adapter.AgentContext()))
    run_env = _run_envs(env)[-1]
    assert run_env["FREEHAND_PYTHON"] == selected
    assert _host_path(run_env["FREEHAND_SESSION"]).resolve() == root_host.resolve()


# * Opt-in Docker integration (FREEHAND_HARBOR_DOCKER=1)
def _docker(*args: str, timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)


class _DockerEnvironment:
    def __init__(self, container: str, *, user: str | None = None):
        self.container = container
        self.user = user
        self.exec_calls: list[_ExecCall] = []

    async def exec(self, command: str, cwd: str | None = None, env: dict[str, str] | None = None, **kwargs):
        argv = ["exec"]
        if self.user:
            argv.extend(["-u", self.user])
        if cwd:
            argv.extend(["-w", cwd])
        for key, value in (env or {}).items():
            argv.extend(["-e", f"{key}={value}"])
        argv.extend([self.container, "sh", "-c", command])
        proc = subprocess.run(["docker", *argv], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                              timeout=600)
        result = _ExecResult(proc.stdout or "", "", proc.returncode)
        self.exec_calls.append(_ExecCall(command, cwd, None if env is None else dict(env), result))
        return result

    async def upload_dir(self, src: Path, dst: str):
        mkdir = _docker("exec", *(["-u", self.user] if self.user else []), self.container, "mkdir", "-p", dst)
        assert mkdir.returncode == 0, mkdir.stderr
        proc = _docker("cp", os.path.join(str(src), "."), f"{self.container}:{dst}")
        assert proc.returncode == 0, proc.stderr

    async def upload_file(self, src: Path, dst: str):
        proc = _docker("cp", str(src), f"{self.container}:{dst}")
        assert proc.returncode == 0, proc.stderr

    async def download_dir(self, src: str, dst: Path):
        dst.mkdir(parents=True, exist_ok=True)
        proc = _docker("cp", f"{self.container}:{src}/.", str(dst))
        assert proc.returncode == 0, proc.stderr


def _docker_exec(name: str, command: list[str], *, user: str | None = None) -> subprocess.CompletedProcess:
    argv = ["exec"]
    if user:
        argv.extend(["-u", user])
    argv.append(name)
    argv.extend(command)
    return _docker(*argv)


@pytest.mark.skipif(os.environ.get("FREEHAND_HARBOR_DOCKER") != "1",
                    reason="opt-in Docker integration requires FREEHAND_HARBOR_DOCKER=1")
def test_harbor_python312_setup_offline_repeat_and_run_in_old_image(tmp_path, monkeypatch):
    adapter = _load_adapter(monkeypatch)
    if _docker("image", "inspect", DOCKER_IMAGE).returncode != 0:
        pulled = _docker("pull", DOCKER_IMAGE)
        assert pulled.returncode == 0, pulled.stderr
    name = f"fh-harbor-{uuid.uuid4().hex[:12]}"
    started = _docker("run", "-d", "--rm", "--name", name, "-e", "HOME=/tmp/home",
                      "-e", "FREEHAND_HOME=/tmp/home/.freehand", DOCKER_IMAGE, "sleep", "infinity")
    assert started.returncode == 0, started.stderr
    try:
        user = "1000:1000"
        version = _docker_exec(name, ["python3", "-I", "-S", "-c",
                                      "import sys; print(sys.version_info.major, sys.version_info.minor)"],
                               user=user)
        assert version.returncode == 0, version.stderr
        assert tuple(int(part) for part in version.stdout.split()) < (3, 12)
        no_312 = _docker_exec(name, ["sh", "-c", "command -v python3.12 || true"], user=user)
        assert no_312.returncode == 0 and not no_312.stdout.strip()
        downloaders = _docker_exec(name, ["sh", "-c", "command -v curl || true; command -v wget || true"])
        assert downloaders.returncode == 0 and not downloaders.stdout.strip()
        prep = _docker_exec(name, ["sh", "-c",
                                   "python3 -m pip install --disable-pip-version-check --no-cache-dir "
                                   "--only-binary=:all: --no-deps --target /opt/old-uv uv==0.4.10 "
                                   ">/tmp/old-uv.log 2>&1 && cp /opt/old-uv/bin/uv /usr/local/bin/uv "
                                   "&& chmod 755 /usr/local/bin/uv"])
        assert prep.returncode == 0, prep.stderr
        old_uv = _docker_exec(name, ["sh", "-c",
                                     "uv --version; uv python find --offline --managed-python --no-project 3.12 "
                                     "--help >/dev/null 2>&1; echo status=$?"], user=user)
        assert old_uv.returncode == 0 and "uv 0.4.10" in old_uv.stdout
        assert "status=0" not in old_uv.stdout
        env = _DockerEnvironment(name, user=user)

        first = adapter.FreehandAgent(tmp_path / "logs1", "proxy/gpt-6-astra")
        asyncio.run(first.setup(env))
        paths_after_first = _setup_paths(env)
        assert len(paths_after_first) == 1
        selected = paths_after_first[0]
        assert first.root != "/freehand" and first.root.startswith("/tmp/")
        assert selected.startswith(first.root + ".tools/")
        assert not selected.startswith(first.root + "/")

        networks = _docker("inspect", "-f",
                           "{{range $k, $v := .NetworkSettings.Networks}}{{$k}}\n{{end}}", name).stdout.split()
        assert networks
        for network in networks:
            disconnected = _docker("network", "disconnect", network, name)
            assert disconnected.returncode == 0, disconnected.stderr
        remaining = _docker("inspect", "-f", "{{len .NetworkSettings.Networks}}", name).stdout.strip()
        assert remaining == "0"

        second = adapter.FreehandAgent(tmp_path / "logs2", "proxy/gpt-6-astra", api_base="http://127.0.0.1:1/v1",
                                       max_cost_usd="-1")
        asyncio.run(second.setup(env))
        paths = _setup_paths(env)
        assert len(paths) == 2 and paths[1] == selected
        assert second.root == first.root
        asyncio.run(second.run("offline task", env, adapter.AgentContext()))
        run_envs = _run_envs(env)
        assert len(run_envs) == 1
        run_env = run_envs[0]
        assert run_env["FREEHAND_SESSION"] == second.root
        assert run_env["FREEHAND_PYTHON"] == selected

        probe = _docker_exec(name, [selected, "-I", "-S", "-c",
                                    "import sys; print(sys.version_info.major, sys.version_info.minor); "
                                    "print(sys.executable)"], user=user)
        assert probe.returncode == 0, probe.stderr
        probe_lines = probe.stdout.splitlines()
        major, minor = (int(part) for part in probe_lines[0].split())
        assert (major, minor) >= (3, 12)
        assert probe_lines[1].startswith("/")
        system = _docker_exec(name, ["python3", "-I", "-S", "-c",
                                     "import sys; print(sys.version_info.major, sys.version_info.minor)"], user=user)
        assert tuple(int(part) for part in system.stdout.split()) < (3, 12)
        assert _docker_exec(name, ["sh", "-c", f"test -x {shlex.quote(second.root + '.tools/bin/uv')}"],
                            user=user).returncode == 0
        assert _docker_exec(name, ["sh", "-c", "command -v python3.12 || true"], user=user).stdout.strip() == ""

        harness = tmp_path / "logs2" / "harness"
        assert (harness / ".state" / "meta.json").is_file()
        meta = json.loads((harness / ".state" / "meta.json").read_text(encoding="utf-8"))
        assert meta["model_calls"] == 0 and meta["status"] not in ("error", "running")
        cfg = json.loads((harness / "config.json").read_text(encoding="utf-8"))
        assert cfg["model"] == "gpt-6-astra" and cfg["max_cost_usd"] == -1
        assert not any(".tools" in item.name for item in harness.rglob("*"))
        pycs = list((harness / "src" / "__pycache__").glob("*.pyc"))
        assert pycs
        versions = set()
        for pyc in pycs:
            match = re.search(r"cpython-3(\d+)\.pyc$", pyc.name)
            assert match, pyc.name
            versions.add(int(match.group(1)))
        assert min(versions) >= 12 and minor in versions
    finally:
        _docker("rm", "-f", name)
