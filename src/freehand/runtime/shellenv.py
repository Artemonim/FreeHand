"""The environment bash commands get (`shell_environment_policy`). Standard library only.

Freehand does not sandbox commands, so this is not a security boundary; it keeps API keys and tokens out of commands
for people who ask for that, so the model does not see them in a command's output by accident.
"""
from __future__ import annotations

from contextlib import ExitStack
import fnmatch
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Any, Mapping

CORE_ENV = {"HOME", "LANG", "LC_ALL", "LC_CTYPE", "LOGNAME", "PATH", "SHELL", "TERM", "TMPDIR", "USER", "TZ",
            "FREEHAND_HOME", "FREEHAND_SESSION"}
DEFAULT_ENV_EXCLUDES = ("*KEY*", "*SECRET*", "*TOKEN*")
# * Names shared with the subagent tool. A descendant shell keeps them so nested Freehand stays bounded.
ENV_DISABLE_SUBAGENT = "FREEHAND_DISABLE_SUBAGENT"
ENV_SUBAGENT_DEPTH = "FREEHAND_SUBAGENT_DEPTH"
ENV_SUBAGENT_MAX_DEPTH = "FREEHAND_SUBAGENT_MAX_DEPTH"
ENV_SUBAGENT_READ_ONLY = "FREEHAND_SUBAGENT_READ_ONLY"
ENV_DISABLE_TOOLS = "FREEHAND_DISABLE_TOOLS"
ENV_VANILLA = "FREEHAND_VANILLA"
ENV_SUBAGENT_ALLOWED_MODELS = "FREEHAND_SUBAGENT_ALLOWED_MODELS"
ENV_SUBAGENT_DENY_PROVIDERS = "FREEHAND_SUBAGENT_DENY_PROVIDERS"
ENV_SUBAGENT_ALLOWED_TOOLS = "FREEHAND_SUBAGENT_ALLOWED_TOOLS"
GUARD_ENV = (ENV_DISABLE_SUBAGENT, ENV_SUBAGENT_DEPTH, ENV_SUBAGENT_MAX_DEPTH, ENV_SUBAGENT_READ_ONLY,
             ENV_DISABLE_TOOLS, ENV_VANILLA, ENV_SUBAGENT_ALLOWED_MODELS, ENV_SUBAGENT_DENY_PROVIDERS,
             ENV_SUBAGENT_ALLOWED_TOOLS)
# * An empty guard value is still a present guard value (corrupt JSON fails closed in the child, never widens).
_EMPTY_OK_GUARD_ENV = frozenset({ENV_SUBAGENT_MAX_DEPTH, ENV_SUBAGENT_ALLOWED_MODELS, ENV_SUBAGENT_DENY_PROVIDERS,
                                 ENV_SUBAGENT_ALLOWED_TOOLS})


def vanilla_enabled() -> bool:
    return os.environ.get(ENV_VANILLA) == "1"


def _windows_git_roots(env: Mapping[str, str]) -> list[Path]:
    roots = []
    for entry in env.get("PATH", "").split(os.pathsep):
        folder = Path(entry.strip().strip('"'))
        if not folder.is_absolute() or not (folder / "git.exe").is_file():
            continue
        if folder.name.lower() in {"cmd", "bin"}:
            root = folder.parent
            if folder.name.lower() == "bin" and root.name.lower() in {"mingw64", "mingw32"}:
                root = root.parent
            roots.append(root)
    for key in ("PROGRAMW6432", "PROGRAMFILES", "PROGRAMFILES(X86)"):
        if env.get(key):
            roots.append(Path(env[key]) / "Git")
    if env.get("LOCALAPPDATA"):
        roots.append(Path(env["LOCALAPPDATA"]) / "Programs/Git")
    return [root for root in dict.fromkeys(roots) if root.is_absolute()]


def find_windows_git(env: Mapping[str, str]) -> str | None:
    """Find installed Git for workspace inspection without an implicit current-directory search."""
    for root in _windows_git_roots({key.upper(): value for key, value in env.items()}):
        git = root / "cmd/git.exe"
        if git.is_file():
            return str(git)
    return None


def git_command(*args: str) -> list[str]:
    """Build argv for Git operations that Freehand runs itself."""
    executable = find_windows_git(os.environ) if os.name == "nt" else "git"
    if executable is None:
        raise FileNotFoundError("Git for Windows is not installed")
    return [executable, *args]


def _is_win_bash(path: Path) -> bool:
    # Fingerprint of bash.exe in the upstream shell.w32-ix86.zip 1.1 distribution, tested in Windows CI.
    try:
        if path.stat().st_size != 3313496:
            return False
        return hashlib.sha256(path.read_bytes()).hexdigest() == (
            "60879046e2ff4061cdb612caf371b6bcb99e0966756d59f1e4a588def5dcb7f9")
    except OSError:
        return False


def _is_msys2_bash(path: Path) -> bool:
    root = path.parent.parent.parent
    return (path == root / "usr/bin/bash.exe" and (root / "msys2_shell.cmd").is_file()
            and (path.parent / "msys-2.0.dll").is_file())


def _bash_candidates_on_path(env: Mapping[str, str]) -> list[Path]:
    folders = (Path(entry.strip().strip('"')) for entry in env.get("PATH", "").split(os.pathsep))
    return list(dict.fromkeys(folder / "bash.exe" for folder in folders if folder.is_absolute()))


def windows_bash_command(shell: str, command: str | None = None, *, stack: ExitStack | None = None) -> list[str]:
    login = not _is_win_bash(Path(shell))
    if command is None:
        return [shell, "--login", "-i"] if login else [shell, "-i"]
    argv = [shell, "-lc" if login else "-c", command]
    # * Each character needs at most two UTF-16 units after quoting. Reserve room for Git's Bash launcher.
    limit = 30000
    if stack is None or 2 * (len(shell) + len(command)) + 10 <= limit:
        return argv
    if len(command) < limit and len(subprocess.list2cmdline(argv).encode("utf-16-le")) <= 2 * limit:
        return argv
    if "\0" in command:
        raise ValueError("Bash source cannot contain NUL")
    folder = stack.enter_context(tempfile.TemporaryDirectory(prefix="freehand-bash-"))
    source = Path(folder) / "command.sh"
    source.write_bytes(command.encode("utf-8"))
    return [shell, "-l", source.as_posix()] if login else [shell, source.as_posix()]


def windows_bash_environment(shell: str, env: Mapping[str, str]) -> Mapping[str, str]:
    """Supply the startup environment specific to the selected Windows Bash distribution."""
    path = Path(shell).resolve()
    if _is_win_bash(path):
        inherited_path = next((value for key, value in env.items() if key.upper() == "PATH"), "")
        return {**{key: value for key, value in env.items() if key.upper() != "PATH"},
                "PATH": os.pathsep.join(filter(None, (str(path.parent), inherited_path)))}
    if not _is_msys2_bash(path):
        return env
    settings = {"MSYSTEM": "MSYS", "CHERE_INVOKING": "1", "MSYS2_PATH_TYPE": "inherit"}
    return {**{key: value for key, value in env.items() if key.upper() not in settings}, **settings}


def resolve_windows_bash(env: Mapping[str, str]) -> str:
    """Resolve a Windows Bash installation independently of the child's environment."""
    env = {key.upper(): value for key, value in env.items()}
    override = env.get("FREEHAND_BASH", "").strip()
    if override:
        path = Path(override)
        system = Path(env.get("SYSTEMROOT") or r"C:\Windows")
        aliases = {system / folder / "bash.exe" for folder in ("System32", "SysWOW64", "Sysnative")}
        if env.get("LOCALAPPDATA"):
            aliases.add(Path(env["LOCALAPPDATA"]) / "Microsoft/WindowsApps/bash.exe")
        if path.is_absolute() and path.name.lower() == "bash.exe" and path.is_file() and path.resolve() not in aliases:
            return str(path)
        raise RuntimeError("Set FREEHAND_BASH to the absolute path of a Windows Bash executable (for example, "
                           r"C:\Program Files\Git\bin\bash.exe).")

    for root in _windows_git_roots(env):
        bash = root / "bin/bash.exe"
        if bash.is_file() and (root / "usr/bin/bash.exe").is_file():
            return str(bash)
    candidates = _bash_candidates_on_path(env)
    msys2_candidates = list(candidates)
    if env.get("SYSTEMDRIVE"):
        msys2_candidates.append(Path(env["SYSTEMDRIVE"] + r"\msys64\usr\bin\bash.exe"))
    for bash in msys2_candidates:
        if bash.is_file() and _is_msys2_bash(bash.resolve()):
            return str(bash)
    for bash in candidates:
        if bash.is_file() and _is_win_bash(bash):
            return str(bash)
    raise RuntimeError("Git Bash not found. Install Git for Windows or MSYS2, add win-bash to PATH, or set "
                       "FREEHAND_BASH to the absolute path of bash.exe.")


def filter_env(env: dict[str, str], env_policy: dict[str, Any] | None = None) -> dict[str, str]:
    """Subprocess environment filtering according to `shell_environment_policy`.

    Defaults to inherit="all" with ignore_default_excludes=True so user workflows keep working out of the box;
    setting ignore_default_excludes=False drops variables matching *KEY*, *SECRET*, *TOKEN* (case-insensitive).
    """
    if not isinstance(env_policy, dict) or not env_policy:
        return dict(env)
    inherit = str(env_policy.get("inherit") or "all").lower()
    if inherit == "none":
        out: dict[str, str] = {}
    elif inherit == "core":
        out = {k: v for k, v in env.items() if k in CORE_ENV}
    else:
        out = dict(env)
    ignore_defaults = env_policy.get("ignore_default_excludes", True)
    excludes = list(DEFAULT_ENV_EXCLUDES) if ignore_defaults is False else []
    excludes += [str(p) for p in (env_policy.get("exclude") or []) if isinstance(p, str)]
    if excludes:
        pats = [p.upper() for p in excludes]
        out = {k: v for k, v in out.items() if not any(fnmatch.fnmatchcase(k.upper(), p) for p in pats)}
    only = [str(p).upper() for p in (env_policy.get("include_only") or []) if isinstance(p, str)]
    if only:
        out = {k: v for k, v in out.items() if any(fnmatch.fnmatchcase(k.upper(), p) for p in only)}
    for k, v in (env_policy.get("set") or {}).items():
        if isinstance(k, str) and v is not None:
            out[k] = str(v)
    # * The policy keeps secrets out of command output. It does not drop recursion guards; a command can
    # * still unset them itself, and that is not a sandbox.
    for key in GUARD_ENV:
        if key in env and (env[key] != "" or key in _EMPTY_OK_GUARD_ENV):
            out[key] = env[key]
    return out
