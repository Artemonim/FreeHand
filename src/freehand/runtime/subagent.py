"""Optional subagent tool. Standard library only, Python 3.9.

The model delegates with a structured tool call. Freehand starts AgentRelay through pwsh
argument lists and files, never a shell string. The tool is off unless configuration enables it.
An integrity audit reports what it could see in the working directory. It is not a sandbox.
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import select
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Callable

try:
    from . import atomicfile as _atomicfile
    from . import shellenv as _shellenv
except ImportError:
    import atomicfile as _atomicfile  # noqa: E402
    import shellenv as _shellenv  # noqa: E402

if os.name == "nt":
    if __package__:
        from . import winprocess as _winprocess
    else:
        import winprocess as _winprocess

PROVIDERS = ("Freehand", "Cursor", "Dsh", "Codex", "Claude", "Kimi", "Pi")
MODES = ("read_only", "no_tools", "read_write")
LEGACY_SNAPSHOT = "subagent_legacy_snapshot"
AUDITED = ("read_only", "no_tools")
ENV_ENVELOPE = "FREEHAND_SUBAGENT_ENVELOPE"
ENV_RELAY = "FREEHAND_AGENTRELAY_SCRIPT"
ENV_SHELL = "FREEHAND_AGENTRELAY_SHELL"
_FREEHAND_NEW_ONLY = {"--command-shell", "--provider", "--api-base", "--api-key-env"}
_FREEHAND_BLOCKED = ("--no-subagent", "--no-tools")
_FLAG_REJECTION = "Invoke-Agent: Unsupported or relay-managed Freehand argument: "
# * Exact stderr lines from AgentRelay Exit-Usage. A prefix or a blank line is not a rejection.
_LEGACY_REJECTION_LINES = frozenset(_FLAG_REJECTION + flag for flag in _FREEHAND_BLOCKED)
_WINDOWS_POWERSHELL = {"powershell", "powershell.exe"}
_PS7_REQUIRED = "AgentRelay requires PowerShell 7 (pwsh), not Windows PowerShell 5.1."
_BULKY = {".venv", "node_modules"}
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
# * Set on cloud placeholders. Opening the file recalls it, so the audit keeps directory metadata only.
_RECALL = (getattr(stat, "FILE_ATTRIBUTE_RECALL_ON_OPEN", 0x40000)
           | getattr(stat, "FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS", 0x400000))
_SYMLINK_TAG = 0xA000000C
_MOUNT_POINT_TAG = 0xA0000003
_LINK_REPARSE_TAGS = frozenset((_SYMLINK_TAG, _MOUNT_POINT_TAG))
_OWNER_CLOCK_SLACK_NS = 2_000_000_000
AUDIT_LIMITATIONS = (
    "not an OS sandbox",
    "does not see writes outside the working directory",
    "does not see changes restored before the second snapshot",
    "does not follow symlinks or directory junctions",
    "records placeholder and other non-link reparse files by tag and ctime without opening them",
    "compares file identity, size, mode, mtime and ctime under .venv and node_modules instead of file contents",
    "compares Git object directory and immediate entry metadata without walking their contents",
)
DEFAULT_SUBAGENT: dict[str, Any] = {
    "enabled": False,
    "backend": "agentrelay",
    "relay_script": None,
    "shell": None,
    "default_timeout_s": 600,
    "max_depth": 1,
    "max_output_chars": 20000,
    "default_model": None,
    "models": {},
}
PROMPT_NOTE = (
    "\n## Subagent\n\n"
    "You can delegate a self-contained task with the subagent tool. Delegation is optional.\n"
    "description and prompt are required. model is a configured route alias: pass it on a new call "
    "unless a default route is configured. With a default, omit model on resume to keep the saved route.\n"
    "mode is read_only when omitted, no_tools, or read_write. read_only and no_tools are audited in "
    "the working directory afterward. A change there is a violation even when the child exits 0. "
    "The audit is not a sandbox: it misses writes outside that directory, changes restored before the "
    "check finishes, and targets behind links it does not follow. An incomplete audit is not an "
    "unchanged directory.\n"
    "cwd defaults to this session's working directory. resume_id continues a successful call from this "
    "session when the route, provider, model and directory still match. timeout_s is a positive number "
    "of seconds. The result is a JSON object with status, route, and paths to the full output and metadata.\n"
)
_BOOTSTRAP = "\n".join((
    "$ErrorActionPreference = 'Stop'",
    "$ProgressPreference = 'SilentlyContinue'",
    "$stdinStream = [Console]::OpenStandardInput()",
    "$utf8 = [Text.UTF8Encoding]::new($false)",
    "$reader = New-Object System.IO.StreamReader($stdinStream, $utf8)",
    "$release = $reader.ReadLine()",
    "if ($null -eq $release) { exit 130 }",
    # * The configured file may be a wrapper or a renamed pwsh. Refuse anything older after the barrier.
    "if ($null -eq $PSVersionTable.PSVersion -or $PSVersionTable.PSVersion.Major -lt 7) {",
    f"  [Console]::Error.WriteLine('{_PS7_REQUIRED}')",
    "  exit 2",
    "}",
    "$path = [Environment]::GetEnvironmentVariable('FREEHAND_SUBAGENT_ENVELOPE')",
    "if ([string]::IsNullOrWhiteSpace($path)) { exit 2 }",
    "[Environment]::SetEnvironmentVariable('FREEHAND_SUBAGENT_ENVELOPE', $null)",
    "$raw = [System.IO.File]::ReadAllText($path, $utf8)",
    "$envelope = $raw | ConvertFrom-Json",
    "$splat = @{",
    "  Provider = [string]$envelope.provider",
    "  Model = [string]$envelope.model",
    "  Reasoning = [string]$envelope.reasoning",
    "  PromptFile = [string]$envelope.prompt_file",
    "  Cwd = [string]$envelope.cwd",
    "  TimeoutSec = [string]$envelope.timeout_s",
    "  OutputFile = [string]$envelope.output_file",
    "  Json = $true",
    "  KeepRun = $true",
    "}",
    "if (-not [string]::IsNullOrWhiteSpace([string]$envelope.resume)) {",
    "  $splat.Resume = [string]$envelope.resume",
    "} else {",
    "  $splat.New = $true",
    "}",
    "if ($envelope.require_status -eq $true) { $splat.RequireStatus = $true }",
    "$provided = @()",
    "if ($null -ne $envelope.provider_args) { $provided = @($envelope.provider_args) }",
    "if ($provided.Count -gt 0) { $splat.ProviderArgs = [string[]]$provided }",
    "try {",
    "  & ([string]$envelope.relay_script) @splat",
    "} catch {",
    "  [Console]::Error.WriteLine($_.Exception.Message)",
    "  exit 1",
    "}",
    "if ($null -ne $LASTEXITCODE) { exit $LASTEXITCODE }",
    "exit 0",
)) + "\n"
# * Fixed script. Dynamic values travel in the envelope file, not in this text.
_ENCODED_BOOTSTRAP = base64.b64encode(_BOOTSTRAP.encode("utf-16-le")).decode("ascii")


def tools_disabled() -> bool:
    """Whether this process must not advertise or run tools."""
    return os.environ.get(_shellenv.ENV_DISABLE_TOOLS) == "1"


def _depth_blocks(max_depth: int) -> bool:
    raw = os.environ.get(_shellenv.ENV_SUBAGENT_DEPTH)
    if raw is None or raw.strip() == "":
        return False
    # * A non-numeric depth must not be treated as zero, which would allow another delegation.
    if not re.fullmatch(r"[0-9]{1,9}", raw.strip()):
        return True
    return int(raw.strip()) >= max_depth


def _child_depth() -> str:
    raw = os.environ.get(_shellenv.ENV_SUBAGENT_DEPTH, "")
    if re.fullmatch(r"[0-9]{1,9}", raw.strip()):
        return str(int(raw.strip()) + 1)
    return "1"


def _plain(value: Any, label: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    if len(value) > limit or any(ch in value for ch in "\x00\r\n"):
        raise ValueError(f"{label} must be a single line of at most {limit} characters")
    return value


def _path_text(value: Any, label: str, limit: int) -> str:
    """A literal filesystem path. Spaces, quotes and newlines stay in the path text."""
    if not isinstance(value, str) or value == "":
        raise ValueError(f"{label} must be a non-empty path")
    if "\x00" in value:
        raise ValueError(f"{label} must not contain a NUL character")
    if len(value) > limit:
        raise ValueError(f"{label} must be at most {limit} characters")
    return value


def _int_between(value: Any, label: str, lo: int, hi: int) -> int:
    if type(value) is not int or not lo <= value <= hi:
        raise ValueError(f"{label} must be an integer from {lo} to {hi}")
    return value


def _string_list(value: Any, label: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) or "\x00" in item for item in value):
        raise ValueError(f"{label} must be a list of strings without NUL characters")
    return value


def validate_config(value: Any) -> None:
    """Reject illegal subagent settings. Unknown nested keys are kept by the caller."""
    if value is None:
        return
    if not isinstance(value, dict):
        raise ValueError("subagent must be a JSON object")
    if "enabled" in value and type(value["enabled"]) is not bool:
        raise ValueError("subagent.enabled must be true or false")
    if "backend" in value and value["backend"] != "agentrelay":
        raise ValueError('subagent.backend must be "agentrelay"')
    for key in ("relay_script", "shell"):
        if key not in value or value[key] is None:
            continue
        # * Config stores path text. Existence is checked when a call resolves the path.
        _path_text(value[key], f"subagent.{key}", 1024)
    if "default_model" in value and value["default_model"] is not None:
        _plain(value["default_model"], "subagent.default_model", 1024)
    if "default_timeout_s" in value:
        _int_between(value["default_timeout_s"], "subagent.default_timeout_s", 1, 86400)
    if "max_depth" in value:
        _int_between(value["max_depth"], "subagent.max_depth", 1, 32)
    if "max_output_chars" in value:
        _int_between(value["max_output_chars"], "subagent.max_output_chars", 1, 1_000_000)
    models = value.get("models", {})
    if models is None:
        models = {}
    if not isinstance(models, dict):
        raise ValueError("subagent.models must be an object of route aliases")
    for alias, entry in models.items():
        _plain(alias, "subagent.models key", 128)
        if not isinstance(entry, dict):
            raise ValueError(f"subagent.models.{alias} must be an object")
        if entry.get("provider") not in PROVIDERS:
            names = ", ".join(PROVIDERS)
            raise ValueError(f"subagent.models.{alias}.provider must be one of {names}")
        _plain(entry.get("model"), f"subagent.models.{alias}.model", 512)
        if "reasoning" in entry and entry["reasoning"] is not None:
            _plain(entry["reasoning"], f"subagent.models.{alias}.reasoning", 32)
        if "description" in entry and entry["description"] is not None:
            _plain(entry["description"], f"subagent.models.{alias}.description", 512)
        if "provider_args" in entry and entry["provider_args"] is not None:
            _string_list(entry["provider_args"], f"subagent.models.{alias}.provider_args")
        if "timeout_s" in entry and entry["timeout_s"] is not None:
            _int_between(entry["timeout_s"], f"subagent.models.{alias}.timeout_s", 1, 86400)
        modes = entry.get("mode_args", {})
        if modes is None:
            modes = {}
        if not isinstance(modes, dict):
            raise ValueError(f"subagent.models.{alias}.mode_args must be an object")
        for mode, args in modes.items():
            if mode not in MODES:
                raise ValueError(f"subagent.models.{alias}.mode_args keys must be {', '.join(MODES)}")
            _string_list(args, f"subagent.models.{alias}.mode_args.{mode}")
    default = value.get("default_model")
    if isinstance(default, str) and default not in models:
        raise ValueError("subagent.default_model must name a key in subagent.models")


def merge_config(raw: Any) -> dict[str, Any]:
    """Defaults plus the user's object, including keys this version does not interpret."""
    validate_config(raw)
    merged = {**DEFAULT_SUBAGENT, **(raw or {})}
    merged["models"] = dict(merged["models"] or {})
    return merged


def snapshot_digest(raw: dict[str, Any]) -> str:
    """Identify a stored legacy section without filling defaults or retaining its route arguments."""
    return hashlib.sha256(json.dumps(raw, sort_keys=True).encode("ascii")).hexdigest()


def configuration(agent: Any) -> dict[str, Any] | None:
    raw = agent.cfg.get("subagent")
    try:
        return merge_config(raw)
    except ValueError:
        return None


def _enabled(cfg: dict[str, Any]) -> bool:
    return (cfg["enabled"] and not tools_disabled() and os.environ.get(_shellenv.ENV_DISABLE_SUBAGENT) != "1"
            and not _depth_blocks(cfg["max_depth"]))


def available(agent: Any) -> bool:
    """Whether the current process may advertise and run subagent."""
    cfg = configuration(agent)
    return cfg is not None and _enabled(cfg)


def model_required(agent: Any) -> bool:
    return not (configuration(agent) or DEFAULT_SUBAGENT)["default_model"]


def tool_spec(agent: Any) -> dict[str, Any]:
    """Tool schema without gateway-incompatible default keywords."""
    cfg = configuration(agent) or DEFAULT_SUBAGENT
    default = cfg["default_model"]
    if default:
        model_help = (
            "Route alias from subagent.models. Omit on a new call to use the configured default "
            "route. Omit on resume to inherit the saved route."
        )
    else:
        model_help = "Route alias from subagent.models. Required on each call when no default route is configured."
    routes = []
    for alias, route in sorted(cfg["models"].items()):
        line = json.dumps(alias, ensure_ascii=False)
        if alias == default:
            line += " (default)"
        if route.get("description"):
            line += f": {route['description']}"
        routes.append(line)
    model_help += "\nConfigured routes:\n" + "\n".join(routes) if routes else "\nNo routes are configured."
    return {
        "type": "function",
        "name": "subagent",
        "description": (
            "Delegate a self-contained task to a configured AgentRelay route. "
            "The result is a JSON object. read_only is used when mode is omitted and audits the "
            "working directory; a change is a violation. This is not a sandbox."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "description": {
                    "type": "string",
                    "description": (
                        "Required: what this delegation does, in active voice and in the person's "
                        "language. Do not paste the prompt, flags or secrets."
                    ),
                },
                "prompt": {
                    "type": "string",
                    "description": "Required: the full task. It is written to a UTF-8 file, not a shell string.",
                },
                "model": {"type": "string", "description": model_help},
                "mode": {
                    "type": "string",
                    "enum": list(MODES),
                    "description": (
                        "read_only, no_tools, or read_write. Omit for read_only. "
                        "read_only and no_tools audit the working directory."
                    ),
                },
                "cwd": {
                    "type": "string",
                    "description": (
                        "Working directory, relative to this session's working directory if needed. "
                        "Omit to use this session's working directory, including on resume."
                    ),
                },
                "resume_id": {
                    "type": "string",
                    "description": (
                        "Opaque id from an earlier successful subagent result in this session. "
                        "The route, provider, model and directory must match the saved call."
                    ),
                },
                "timeout_s": {
                    "type": "integer",
                    "description": "Positive seconds. Omit for the route timeout or the configured default.",
                },
                "require_status": {
                    "type": "boolean",
                    "description": (
                        "When true, the child is told to end with STATUS: complete and that line is "
                        "required. Omit for false."
                    ),
                },
            },
            "required": ["description", "prompt"] if default else ["description", "prompt", "model"],
            "additionalProperties": False,
        },
    }


def pair_result(value: Any) -> tuple[str, dict[str, Any]]:
    """The transcript string and the same object for the journal."""
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict) and isinstance(parsed.get("status"), str):
            return value, parsed
    error = _error_object(str(value)[:4000])
    return _dumps(error), error


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _error_object(message: str, **extra: Any) -> dict[str, Any]:
    obj: dict[str, Any] = {
        "status": "error",
        "route": extra.get("route"),
        "provider": extra.get("provider"),
        "model": extra.get("model"),
        "mode": extra.get("mode"),
        "cwd": extra.get("cwd"),
        "resume_id": extra.get("resume_id"),
        "exit_code": extra.get("exit_code"),
        "duration_s": extra.get("duration_s", 0),
        "integrity": extra.get("integrity") or {"status": "skipped"},
        "summary": message[:4000],
        "artifact": extra.get("artifact"),
        "metadata": extra.get("metadata"),
        "reason": message[:4000],
    }
    return obj


def _same_dir(left: str, right: str) -> bool:
    return os.path.normcase(os.path.normpath(left)) == os.path.normcase(os.path.normpath(right))


def _reparse_tag(info: os.stat_result) -> int:
    return int(getattr(info, "st_reparse_tag", 0) or 0)


def _is_link(info: os.stat_result) -> bool:
    # * Name surrogates only. Cloud placeholders and compressed files also have the reparse attribute.
    return stat.S_ISLNK(info.st_mode) or _reparse_tag(info) in _LINK_REPARSE_TAGS


def _metadata_reparse(info: os.stat_result) -> bool:
    """A non-link reparse file. Opening it can hydrate a cloud placeholder."""
    if _is_link(info) or stat.S_ISDIR(info.st_mode):
        return False
    if _reparse_tag(info):
        return True
    attributes = int(getattr(info, "st_file_attributes", 0) or 0)
    return bool(attributes & (_REPARSE | _RECALL))


def _entry_stat(entry: os.DirEntry) -> os.stat_result:
    # * On Windows this is FindFirstFile data. lstat() would open a non-link reparse point and may hydrate it.
    return entry.stat(follow_symlinks=False)


def _fingerprint(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _hash_file(path: Path, info: os.stat_result, cooperate: Callable[[], None]) -> str:
    # * Nonblocking open protects the scan when a regular file is replaced with a FIFO between stat and open.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fingerprint = _fingerprint(info)
    descriptor = os.open(path, flags)
    try:
        if _fingerprint(os.fstat(descriptor)) != fingerprint:
            raise OSError("file changed before hashing")
        digest = hashlib.sha256()
        remaining = info.st_size
        while remaining:
            cooperate()
            chunk = os.read(descriptor, min(remaining, 1024 * 1024))
            if not chunk:
                raise OSError("file shrank while hashing")
            digest.update(chunk)
            remaining -= len(chunk)
        latest = path.lstat()
        if _is_link(latest) or _fingerprint(latest) != fingerprint or _fingerprint(os.fstat(descriptor)) != fingerprint:
            raise OSError("file changed while hashing")
        return digest.hexdigest()
    finally:
        os.close(descriptor)


def _git_objects(path: Path) -> bool:
    return path.name == "objects" and path.parent.name == ".git"


def _scan(root: Path, exclude: Path, cooperate: Callable[[], None]) -> dict[str, Any]:
    """Snapshot regular files and link targets while bounding the work done on bulky trees."""
    records: dict[str, tuple[Any, ...]] = {}
    unreadable: set[str] = set()
    hashed = metadata = 0
    stack = [(root, False, False)]
    while stack:
        directory, bulk, git_objects = stack.pop()
        cooperate()
        try:
            directory_info = directory.lstat()
            if _is_link(directory_info) or not stat.S_ISDIR(directory_info.st_mode):
                raise OSError("directory replaced during scan")
            if directory == root:
                records[str(root)] = ("dir", directory_info.st_dev, directory_info.st_ino, directory_info.st_mode)
            with os.scandir(directory) as iterator:
                for entry in iterator:
                    cooperate()
                    path = Path(entry.path)
                    if _same_dir(str(path), str(exclude)):
                        continue
                    name = str(path)
                    try:
                        # * Listing metadata classifies the entry. lstat() would open a cloud placeholder.
                        listed = _entry_stat(entry)
                        if _metadata_reparse(listed):
                            records[name] = ("reparse", _reparse_tag(listed), *_fingerprint(listed))
                            metadata += 1
                        else:
                            info = path.lstat()
                            if _is_link(info):
                                # * lstat does not follow a symlink or junction, so this does not read the target.
                                target = os.readlink(path)
                                if _fingerprint(path.lstat()) != _fingerprint(info):
                                    raise OSError("link changed while reading")
                                records[name] = ("link", target, *_fingerprint(info))
                            elif git_objects:
                                records[name] = ("git-objects", *_fingerprint(info))
                                metadata += 1
                            elif stat.S_ISDIR(info.st_mode):
                                if _git_objects(path):
                                    records[name] = ("git-objects", *_fingerprint(info))
                                    metadata += 1
                                    stack.append((path, True, True))
                                else:
                                    records[name] = ("dir", info.st_dev, info.st_ino, info.st_mode)
                                    stack.append((path, bulk or entry.name in _BULKY, False))
                            elif not stat.S_ISREG(info.st_mode):
                                records[name] = ("special", *_fingerprint(info))
                            elif bulk:
                                records[name] = ("meta", *_fingerprint(info))
                                metadata += 1
                            else:
                                records[name] = ("file", _hash_file(path, info, cooperate), *_fingerprint(info))
                                hashed += 1
                    except OSError:
                        unreadable.add(name)
            if _fingerprint(directory.lstat()) != _fingerprint(directory_info):
                raise OSError("directory changed during scan")
        except FileNotFoundError:
            # * ENOENT on the working directory is removal, not an unreadable tree. Permission stays opaque.
            if directory == root:
                return {"records": {}, "unreadable": set(), "hashed": 0, "metadata": 0, "missing_root": True}
            unreadable.add(str(directory))
        except OSError:
            unreadable.add(str(directory))
    return {"records": records, "unreadable": unreadable, "hashed": hashed, "metadata": metadata,
            "missing_root": False}


def _visible(path: str, opaque: set[str]) -> bool:
    if not opaque:
        return True
    return path not in opaque and all(str(parent) not in opaque for parent in Path(path).parents)


def _diff(before: dict[str, Any] | None, after: dict[str, Any] | None, cleanup_error: str) -> dict[str, Any]:
    changes: dict[str, Any] = dict(created=[], modified=[], deleted=[], unreadable=[])
    if before is None or after is None:
        status = "incomplete" if before is not None or cleanup_error else "skipped"
        return dict(changes, status=status, incomplete=status == "incomplete")
    if after.get("missing_root"):
        # * The relay removed or moved the whole directory. Entries seen before are known deletions.
        changes["deleted"] = [path for path in sorted(before["records"]) if _visible(path, before["unreadable"])]
        changes["unreadable"] = sorted(before["unreadable"])
        incomplete = bool(changes["unreadable"] or cleanup_error)
        changed = bool(changes["deleted"])
        return dict(changes, status="changed" if changed else "incomplete" if incomplete else "clean",
                    incomplete=incomplete, hashed=before["hashed"] + after.get("hashed", 0),
                    metadata=before["metadata"] + after.get("metadata", 0))
    left, right = before["records"], after["records"]
    for path in sorted(left.keys() | right.keys()):
        if path not in left and _visible(path, before["unreadable"]):
            changes["created"].append(path)
        elif path not in right and _visible(path, after["unreadable"]):
            changes["deleted"].append(path)
        elif path in left and path in right and left[path] != right[path]:
            changes["modified"].append(path)
    changes["unreadable"] = sorted(before["unreadable"] | after["unreadable"])
    incomplete = bool(changes["unreadable"] or cleanup_error)
    changed = any(changes[key] for key in ("created", "modified", "deleted"))
    return dict(changes, status="changed" if changed else "incomplete" if incomplete else "clean",
                incomplete=incomplete, hashed=before["hashed"] + after["hashed"],
                metadata=before["metadata"] + after["metadata"])


def _preview_integrity(full: dict[str, Any]) -> dict[str, Any]:
    counts = {key: len(full.get(key, [])) for key in ("created", "modified", "deleted", "unreadable")}
    shown = {key: full[key][:20] for key, count in counts.items() if count}
    return dict(shown, status=full["status"], counts=counts, incomplete=full["incomplete"],
                truncated=any(count > 20 for count in counts.values()))



class _Call:
    """Inputs and collected artifacts for one invocation."""

    def __init__(self) -> None:
        self.t0 = time.monotonic()
        self.call_dir: Path | None = None
        self.before: dict[str, Any] | None = None
        self.after: dict[str, Any] | None = None
        self.attempts: list[dict[str, Any]] = []
        self.report: dict[str, Any] | None = None
        self.reason = ""
        self.route: str | None = None
        self.provider: str | None = None
        self.model: str | None = None
        self.reasoning = "high"
        self.mode: str | None = None
        self.cwd: str | None = None
        self.resume_id: str | None = None
        self.relay_session: str | None = None
        self.timeout_s = 600
        self.require_status = False
        self.limit = 20000
        self.catalog_error = ""
        self.cleanup_error = ""
        self.launched = False
        self.timed_out = False
        self.prompt = ""
        self.provider_args: list[str] = []
        self.shell = ""
        self.relay_script = ""

    @property
    def exit_code(self) -> int | None:
        return self.attempts[-1]["exit_code"] if self.attempts else None


class Interrupted(Exception):
    """A stopped delegation with the result that must be recorded before the turn stops."""

    def __init__(self, result: str, stop: BaseException) -> None:
        super().__init__()
        self.result = result
        self.stop = stop


def _wait_gate(agent: Any) -> None:
    gate = agent.tools_gate
    while gate is not None and not gate.wait(0.2):
        agent._check_cancel()
    agent._check_cancel()


def _safe_id(call_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", call_id).strip("._")[:96] or "call"


def _write_text(path: Path, text: str) -> None:
    # * Keep embedded CR/LF untouched and avoid a second answer-sized buffer during UTF-8 encoding.
    with path.open("w", encoding="utf-8", newline="") as output:
        for start in range(0, len(text), 65536):
            output.write(text[start:start + 65536])


def _write_json(path: Path, data: Any) -> None:
    raw = (json.dumps(data, indent=1, ensure_ascii=True) + "\n").encode("utf-8")
    _atomicfile.write_bytes(path, raw)


def _catalog_path(agent: Any) -> Path:
    return Path(agent.h).resolve() / "subagents" / "sessions.json"


def _load_catalog(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"subagents/sessions.json cannot be read ({exc})") from exc
    if not isinstance(data, dict):
        raise ValueError("subagents/sessions.json must be a JSON object")
    return data



def _aliases(cfg: dict[str, Any]) -> str:
    names = sorted(str(key) for key in cfg.get("models") or {})
    if not names:
        return "(none)"
    shown = names[:40]
    extra = len(names) - len(shown)
    text = ", ".join(shown)
    return text if extra <= 0 else f"{text}, and {extra} more"


def _resolve_existing(text: str, label: str) -> Path:
    """expanduser and resolve one existing path. The text is not a shell command."""
    try:
        return Path(text).expanduser().resolve(strict=True)
    except FileNotFoundError as exc:
        raise ValueError(f"{label} was not found: {text}") from exc
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"{label} is not a usable path: {text}") from exc


def _resolve_shell(cfg: dict[str, Any]) -> str:
    raw = cfg.get("shell") or os.environ.get(ENV_SHELL) or "pwsh"
    text = _path_text(raw, "subagent.shell", 32768)
    candidate = Path(text).expanduser()
    found: Path | None = None
    try:
        if candidate.is_file():
            found = candidate
        else:
            located = shutil.which(text)
            if located:
                found = Path(located)
    except (OSError, ValueError) as exc:
        raise ValueError(f"PowerShell 7 shell was not found: {text}") from exc
    if found is None:
        raise ValueError(f"PowerShell 7 shell was not found: {text}")
    path = _resolve_existing(str(found), "PowerShell 7 shell")
    # * Only the canonical 5.1 names are refused here. A wrapper or a symlink to a renamed pwsh is kept,
    # * and the fixed bootstrap still requires PowerShell 7 when that file actually starts.
    if path.name.lower() in _WINDOWS_POWERSHELL:
        raise ValueError(_PS7_REQUIRED)
    return str(path)


def _resolve_relay(cfg: dict[str, Any]) -> str:
    raw = cfg.get("relay_script") or os.environ.get(ENV_RELAY)
    if raw is None or raw == "":
        raise ValueError("subagent.relay_script is unset and FREEHAND_AGENTRELAY_SCRIPT is empty.")
    text = _path_text(raw, "subagent.relay_script", 32768)
    path = _resolve_existing(text, "AgentRelay script")
    if not path.is_file():
        raise ValueError(f"AgentRelay script was not found: {text}")
    return str(path)


def _resolve_cwd(value: str | None, fallback: str) -> str:
    base = _path_text(fallback, "cwd", 32768)
    if value is None:
        selected = Path(base).expanduser()
        shown = base
    else:
        chosen = _path_text(value, "cwd", 32768)
        # * An absolute path replaces the session directory. Quotes and spaces stay literal.
        selected = Path(base).expanduser() / Path(chosen).expanduser()
        shown = chosen
    try:
        path = selected.resolve(strict=True)
    except FileNotFoundError as exc:
        raise ValueError(f"cwd is not a directory: {shown}") from exc
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"cwd is not accessible: {shown}") from exc
    if not path.is_dir():
        raise ValueError(f"cwd is not a directory: {path}")
    return str(path)


def _route_args(entry: dict[str, Any], mode: str) -> list[str]:
    return (entry.get("provider_args") or []) + ((entry.get("mode_args") or {}).get(mode) or [])



def _freehand_args(args: list[str], *, resume: bool, drop_blocked: bool) -> list[str]:
    out: list[str] = []
    index = 0
    blocked = set(_FREEHAND_BLOCKED)
    while index < len(args):
        flag = args[index]
        if drop_blocked and flag in blocked:
            index += 1
            continue
        if resume and flag in _FREEHAND_NEW_ONLY:
            # * Relay takes one non-flag value. Drop that pair, and do not treat the next flag as the value.
            if index + 1 >= len(args) or args[index + 1].strip() == "" or args[index + 1].startswith("-"):
                raise ValueError(f"Freehand option {flag} requires a separate value.")
            index += 2
            continue
        out.append(flag)
        index += 1
    return out


def _argument_plan(provider: str, mode: str, route_args: list[str], resume: bool) -> tuple[list[str], list[str]]:
    """Primary argv, then the same argv without flags the installed relay rejects."""
    if provider != "Freehand":
        copied = list(route_args)
        return copied, list(copied)
    # * Do not repeat an automatic flag the route already passed exactly.
    automatic = []
    if "--no-subagent" not in route_args:
        automatic.append("--no-subagent")
    if mode == "no_tools" and "--no-tools" not in route_args:
        automatic.append("--no-tools")
    combined = automatic + list(route_args)
    primary = _freehand_args(combined, resume=resume, drop_blocked=False)
    legacy = _freehand_args(combined, resume=resume, drop_blocked=True)
    return primary, legacy


def _freehand_tools_blocked(state: _Call) -> bool:
    """True when the original Freehand arguments ban tools, before a legacy retry strips flags."""
    if state.provider != "Freehand":
        return False
    if state.mode == "no_tools":
        return True
    return "--no-tools" in state.provider_args


def _contract(state: _Call) -> str:
    if state.mode == "no_tools":
        rule = "Do not call tools. Answer from the task. Freehand also disables tools in this process."
    elif state.mode == "read_write":
        rule = "You may change files in the working directory when the task needs it."
    else:
        rule = ("Do not create, modify or delete files. Inspect and answer. The parent audits this directory. "
                "Use git --no-optional-locks for read-only Git commands such as status and diff so Git does not "
                "take optional locks or refresh the index on disk.")
    lines = [
        "You are a delegated subagent.",
        f"Mode: {state.mode}",
        f"Working directory: {state.cwd}",
        rule,
        "A private temporary folder is in the environment variable AGENTRELAY_TEMP. "
        "You may use it for scratch files. Leave that folder in place; the relay owns it.",
        "Do not delegate to another subagent.",
        "",
        state.prompt,
    ]
    if state.require_status:
        lines.extend(["", "When you finish, end your answer with a line that is exactly:", "STATUS: complete"])
    return "\n".join(lines) + "\n"


def _regular_file(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    # * A symlink or junction is a redirect. A cloud or compressed reparse point can still be a regular file.
    return stat.S_ISREG(info.st_mode) and not _is_link(info)


def _load_report(path: Path) -> dict[str, Any] | None:
    try:
        if not _regular_file(path):
            return None
        with path.open(encoding="utf-8-sig") as source:
            data = json.load(source)
    except (OSError, UnicodeError, ValueError):
        return None
    if isinstance(data, dict) and isinstance(data.get("status"), str):
        return data
    return None


def _direct_child(path: Path, root: Path) -> bool:
    """True when path's parent is root. Symlinks and junctions in the parent are not resolved."""
    parent = os.path.normcase(os.path.abspath(os.path.normpath(os.fspath(path.parent))))
    base = os.path.normcase(os.path.abspath(os.path.normpath(os.fspath(root))))
    return parent == base


def _pid_matches(path: Path, pid: bytes) -> bool:
    """True when the file's whole contents are exactly this pid. A longer file is not a prefix match."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    descriptor = os.open(path, flags)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or _is_link(info):
            return False
        blob = os.read(descriptor, len(pid) + 8)
        rest = os.read(descriptor, 1)
    finally:
        os.close(descriptor)
    return not rest and blob.strip() == pid


def _run_dir(value: Any, root: Path) -> Path | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        path = Path(value)
        if not path.is_absolute() or not _direct_child(path, root):
            return None
        path = root / path.name
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode) and not _is_link(info):
            return path
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def _owned_run_dir(root: Path, attempt: dict[str, Any]) -> Path | None:
    # * An interrupted relay may have written raw logs without finishing its report.
    if "pid" not in attempt or "started_ns" not in attempt or "ended_ns" not in attempt:
        return None
    pid = str(attempt["pid"]).encode("ascii")
    low = attempt["started_ns"] - _OWNER_CLOCK_SLACK_NS
    high = attempt["ended_ns"] + _OWNER_CLOCK_SLACK_NS
    matches = []
    with os.scandir(root) as entries:
        for entry in entries:
            if not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[a-f0-9]{8}", entry.name):
                continue
            try:
                run = _run_dir(entry.path, root)
                if run is None:
                    continue
                owner = run / "owner.pid"
                info = owner.lstat()
                if not stat.S_ISREG(info.st_mode) or _is_link(info) or not low <= info.st_mtime_ns <= high:
                    continue
                if _pid_matches(owner, pid):
                    matches.append(run)
            except OSError:
                continue
    return matches[0] if len(matches) == 1 else None


def _capture_attempt(state: _Call, attempt: dict[str, Any], suffix: str) -> None:
    """Index files that exist and preserve the provider logs when their run directory is known."""
    assert state.call_dir is not None
    report = state.call_dir / "report.json"
    if report.exists():
        attempt["report"] = str(report)
        state.report = _load_report(report)
    marker = report.with_suffix(".json.exit_code")
    if marker.is_file():
        attempt["report_exit_code"] = str(marker)
    try:
        root = (Path(tempfile.gettempdir()) / "agent-runs").resolve(strict=True)
    except FileNotFoundError:
        return
    try:
        run = _run_dir((state.report or {}).get("run_dir"), root)
        if run is None and state.report is None:
            run = _owned_run_dir(root, attempt)
        if run is None:
            return
        attempt["relay_run_dir"] = str(run)
        for stream in ("stdout", "stderr"):
            source = run / f"{stream}.txt"
            if _regular_file(source):
                destination = state.call_dir / f"relay-{stream}{suffix}.txt"
                shutil.copyfile(source, destination)
                attempt[f"relay_{stream}"] = str(destination)
    except OSError as exc:
        attempt["relay_log_error"] = str(exc)


def _identity_error(report: dict[str, Any], state: _Call) -> str | None:
    if report.get("provider") != state.provider:
        return "relay provider does not match the requested provider"
    if report.get("model") != state.model:
        return "relay model does not match the requested model"
    reported = report.get("cwd")
    if not isinstance(reported, str) or state.cwd is None or not _same_dir(reported, state.cwd):
        return "relay working directory does not match the requested directory"
    if report.get("model_check") == "mismatch":
        return "model check is mismatch"
    if state.relay_session is not None and report.get("session_id") != state.relay_session:
        return "relay session id does not match the resumed session"
    return None


def _legacy_rejection(state: _Call, attempt: dict[str, Any]) -> bool:
    """True only for exit 2 with no report and an exact Freehand flag refusal line."""
    if state.provider != "Freehand" or attempt.get("exit_code") != 2 or "report" in attempt:
        return False
    stderr = attempt.get("stderr")
    if not isinstance(stderr, str) or stderr == "":
        return False
    try:
        with Path(stderr).open("rb") as source:
            raw = source.read(65536)
    except OSError:
        return False
    lines = []
    for line in raw.decode("utf-8-sig", "replace").splitlines(keepends=True):
        if line.endswith("\n"):
            lines.append(line.rstrip("\r\n"))
    return any(line in _LEGACY_REJECTION_LINES for line in lines)


def _launch_env(envelope: Path, state: _Call) -> dict[str, str]:
    env = os.environ.copy()
    env[_shellenv.ENV_DISABLE_SUBAGENT] = "1"
    env[_shellenv.ENV_SUBAGENT_DEPTH] = _child_depth()
    # * Both attempts keep the original tool ban when a legacy relay rejects --no-tools.
    if _freehand_tools_blocked(state):
        env[_shellenv.ENV_DISABLE_TOOLS] = "1"
    env[ENV_ENVELOPE] = str(envelope)
    return env


def _can_wait_without_reaping() -> bool:
    return hasattr(os, "waitid") and hasattr(os, "WNOWAIT")


def _exit_check(proc: subprocess.Popen, stack: Any) -> Callable[[], bool]:
    if os.name == "nt":
        return lambda: proc.poll() is not None
    # * Keep the POSIX leader unreaped until the group has been signalled, reserving its group ID.
    if _can_wait_without_reaping():
        return lambda: os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    if hasattr(select, "kqueue"):
        queue = stack.enter_context(select.kqueue())
        try:
            queue.control([select.kevent(proc.pid, filter=select.KQ_FILTER_PROC,
                                         flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                                         fflags=select.KQ_NOTE_EXIT)], 0, 0)
        except ProcessLookupError:
            return lambda: True
        return lambda: bool(queue.control(None, 1, 0))
    raise OSError("cannot monitor the process without releasing its process group ID")


def _reap(proc: subprocess.Popen, job: Any, attempt: dict[str, Any]) -> str:
    issues = []
    deadline = time.monotonic() + 6
    try:
        if job is not None:
            job.terminate_tree()
        elif os.name == "nt":
            # * Without a job, the barrier was never released and only this handle can need stopping.
            if proc.poll() is None:
                proc.kill()
        elif proc.returncode is None:
            if _can_wait_without_reaping():
                os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    except OSError as exc:
        issues.append(str(exc))
    finally:
        if job is not None:
            try:
                job.close()
            except OSError as exc:
                issues.append(str(exc))
        try:
            if proc.returncode is None:
                proc.wait(timeout=max(0, deadline - time.monotonic()))
        except (OSError, subprocess.TimeoutExpired) as exc:
            issues.append(str(exc))
        finally:
            attempt["exit_code"] = proc.returncode
            if proc.stdin is not None:
                proc.stdin.close()
    return "; ".join(issues)


def _attach_live_job(proc: subprocess.Popen) -> Any:
    """Attach the original Popen handle. A process that has already exited is reaped from that handle."""
    try:
        return _winprocess.attach_to_kill_job(proc, "subagent")
    except OSError:
        # * poll waits on this handle. A live process keeps the attach failure.
        if proc.poll() is None:
            raise
        return None


def _release_stdin(proc: subprocess.Popen, attempt: dict[str, Any]) -> None:
    """Send the barrier line. No bytes sent means the directory audit stays unreleased."""
    stdin = proc.stdin
    assert stdin is not None
    try:
        stdin.write(b"go\n")
    except OSError:
        # * The shell exited first. Its status and stderr are the diagnostic, not this pipe error.
        try:
            stdin.close()
        except OSError:
            pass
        return
    attempt["released"] = True
    try:
        stdin.close()
    except OSError:
        pass


def _attempt(agent: Any, state: _Call, args: list[str], deadline: float) -> dict[str, Any]:
    assert state.call_dir is not None and state.cwd is not None
    attempt: dict[str, Any] = {"number": len(state.attempts) + 1, "exit_code": None}
    state.attempts.append(attempt)
    suffix = "" if attempt["number"] == 1 else "-retry"
    envelope = state.call_dir / (".envelope-" + uuid.uuid4().hex + ".json")
    wake = threading.Event()
    proc = job = None
    owned_envelope = False
    try:
        with ExitStack() as stack:
            for stream in ("stdout", "stderr"):
                path = state.call_dir / f"{stream}{suffix}.log"
                log = stack.enter_context(path.open("wb"))
                attempt[stream] = str(path)
                if stream == "stdout":
                    stdout = log
                else:
                    stderr = log
            with envelope.open("x", encoding="utf-8", newline="") as handle:
                owned_envelope = True
                json.dump({
                    "relay_script": state.relay_script, "provider": state.provider, "model": state.model,
                    "reasoning": state.reasoning, "prompt_file": str(state.call_dir / "prompt.md"),
                    "cwd": state.cwd, "timeout_s": max(1, math.ceil(deadline - time.monotonic())),
                    "output_file": str(state.call_dir / "report.json"), "require_status": state.require_status,
                    "provider_args": args, "resume": state.relay_session or "",
                }, handle)
            agent._set_abort(wake.set)
            agent._check_cancel()
            if time.monotonic() >= deadline:
                attempt["timed_out"] = True
                return attempt
            options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
            attempt["started_ns"] = time.time_ns()
            try:
                proc = subprocess.Popen(
                    [state.shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", _ENCODED_BOOTSTRAP],
                    cwd=state.cwd, env=_launch_env(envelope, state), stdin=subprocess.PIPE, stdout=stdout,
                    stderr=stderr, bufsize=0, **options)
                attempt["pid"] = proc.pid
                if os.name == "nt":
                    job = _attach_live_job(proc)
                exited = _exit_check(proc, stack)
                agent._check_cancel()
                if time.monotonic() >= deadline:
                    attempt["timed_out"] = True
                    return attempt
                assert proc.stdin is not None
                if not exited():
                    _release_stdin(proc, attempt)
                while not exited():
                    agent._check_cancel()
                    left = deadline - time.monotonic()
                    if left <= 0:
                        attempt["timed_out"] = True
                        break
                    wake.wait(min(left, 0.1))
            finally:
                if proc is not None:
                    try:
                        problem = _reap(proc, job, attempt)
                        if problem:
                            attempt["cleanup_error"] = state.cleanup_error = problem
                    finally:
                        # * Ended after reap so a pid file written as the process dies still counts.
                        attempt["ended_ns"] = time.time_ns()
    finally:
        agent._set_abort(None)
        try:
            if owned_envelope:
                envelope.unlink(missing_ok=True)
        except OSError as exc:
            attempt["cleanup_error"] = state.cleanup_error = str(exc)
        finally:
            _capture_attempt(state, attempt, suffix)
    return attempt


def _powershell_refusal(attempt: dict[str, Any]) -> str:
    """The bootstrap's PowerShell 7 refusal, when that exact line was written and no report exists."""
    stderr = attempt.get("stderr")
    if not isinstance(stderr, str) or not stderr:
        return ""
    try:
        with Path(stderr).open("rb") as source:
            raw = source.read(4096)
    except OSError:
        return ""
    # * Windows PowerShell 5.1 can emit UTF-16 on a redirected stderr handle.
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16", "replace")
    elif b"\x00" in raw[:8]:
        text = raw.decode("utf-16-le", "replace")
    else:
        text = raw.decode("utf-8-sig", "replace")
    for line in text.splitlines():
        if line.strip() == _PS7_REQUIRED:
            return _PS7_REQUIRED
    return ""


def _run_child(agent: Any, state: _Call) -> str:
    assert state.call_dir is not None and state.provider is not None and state.mode is not None
    _write_text(state.call_dir / "prompt.md", _contract(state))
    args, legacy_args = _argument_plan(state.provider, state.mode, state.provider_args, state.relay_session is not None)
    deadline = time.monotonic() + state.timeout_s
    attempt = _attempt(agent, state, args, deadline)
    agent._check_cancel()
    if (not state.cleanup_error and args != legacy_args and not attempt.get("timed_out")
            and _legacy_rejection(state, attempt)):
        attempt = _attempt(agent, state, legacy_args, deadline)
        agent._check_cancel()
    report = state.report
    if attempt.get("timed_out") or state.exit_code == 124:
        state.reason = _report_reason(report) or "timed out"
        return "timed_out"
    if state.cleanup_error:
        state.reason = f"subagent cleanup failed: {state.cleanup_error}"
        return "error"
    if report is None:
        # * Exit 2 plus the bootstrap line is a host rejection. Any other missing report stays a relay failure.
        refused = _powershell_refusal(attempt) if attempt.get("exit_code") == 2 else ""
        state.reason = refused or "the relay exited without a valid report"
        return "error"
    problem = _identity_error(report, state)
    if problem or report["status"] != "ok" or state.exit_code != 0:
        state.reason = problem or _report_reason(report) or f"relay status {report['status']}, exit {state.exit_code}"
        return "error"
    state.reason = _report_reason(report)
    return "ok"


def _report_reason(report: dict[str, Any] | None) -> str:
    reason = (report or {}).get("reason")
    return reason[:4000] if isinstance(reason, str) else ""


def _ensure_dir(agent: Any, call_id: str) -> Path:
    root = Path(agent.h).resolve() / "subagents"
    root.mkdir(parents=True, exist_ok=True)
    name = _safe_id(call_id)
    path = root / name
    try:
        path.mkdir()
    except FileExistsError:
        path = root / (name + "-" + uuid.uuid4().hex)
        path.mkdir()
    return path


def _resume_binding(state: _Call) -> dict[str, Any] | None:
    """Catalog fields for a new id, or None when the relay did not provide a real continuation."""
    report = state.report or {}
    try:
        session_id = _plain(report.get("session_id"), "relay session id", 1024)
    except ValueError:
        return None
    if "resume_hint" in report:
        hint = report.get("resume_hint")
        # * A real hint confirms the continuation. Do not store or execute its argv text.
        if not isinstance(hint, str) or not hint.strip():
            return None
    return {"route": state.route, "provider": state.provider, "model": state.model, "cwd": state.cwd,
            "relay_session_id": session_id, "reasoning": state.reasoning}


def _remember(agent: Any, state: _Call) -> str | None:
    """Add one catalog id. An existing resume keeps its id and catalog entry elsewhere."""
    if state.resume_id is not None:
        return state.resume_id
    binding = _resume_binding(state)
    if binding is None:
        return None
    opaque = uuid.uuid4().hex
    path = _catalog_path(agent)
    try:
        data = _load_catalog(path)
        if opaque in data:
            raise ValueError("resume id already exists")
        data[opaque] = binding
        _write_json(path, data)
    except (OSError, ValueError) as exc:
        state.catalog_error = str(exc)[:500]
        return None
    return opaque


def _drop_binding(agent: Any, opaque: str) -> None:
    path = _catalog_path(agent)
    data = _load_catalog(path)
    if opaque not in data:
        return
    del data[opaque]
    _write_json(path, data)


def _compose(agent: Any, state: _Call, status: str) -> str:
    """Persist complete artifacts and apply the character budget only to model-facing answer text."""
    full = _diff(state.before, state.after, state.cleanup_error) if state.mode in AUDITED else {
        "status": "skipped", "incomplete": False,
    }
    underlying = status
    if full["status"] == "changed":
        status = "violation"
        state.reason = ("working directory changed" + (f" ({state.reason})" if state.reason else ""))
    elif full["status"] == "incomplete" and status == "ok":
        status = "error"
        state.reason = "integrity audit incomplete"
    report = state.report or {}
    answer = report.get("answer")
    if not isinstance(answer, str):
        answer = ""
    result = {
        "status": status, "route": state.route, "provider": state.provider, "model": state.model,
        "mode": state.mode, "cwd": state.cwd, "resume_id": None,
        "exit_code": 124 if underlying == "timed_out" else state.exit_code,
        "duration_s": round(time.monotonic() - state.t0, 3),
        "integrity": _preview_integrity(full), "summary": (answer or state.reason)[:state.limit],
        "artifact": None, "metadata": None,
    }
    if status != underlying:
        result["underlying_status"] = underlying
    if state.reason:
        result["reason"] = state.reason[:4000]
    if state.cleanup_error:
        result["cleanup_error"] = state.cleanup_error
    for key in ("model_check", "refusal"):
        if isinstance(report.get(key), str) and report[key]:
            result[key] = report[key][:2000]
    if type(report.get("refused_commands")) is int:
        result["refused_commands"] = report["refused_commands"]
    if isinstance(report.get("model_used"), list):
        result["model_used"] = [item[:512] for item in report["model_used"][:20] if isinstance(item, str)]
    elif isinstance(report.get("model_used"), str):
        result["model_used"] = [report["model_used"][:512]] if report["model_used"] else []
    if state.call_dir is None:
        return _dumps(result)
    output = state.call_dir / "output.txt"
    metadata = state.call_dir / "meta.json"
    report_path = state.call_dir / "report.json"
    if report_path.is_file():
        result["report"] = str(report_path)
    try:
        # * Save the full answer. The character budget applies only to summary above.
        _write_text(output, answer or state.reason)
    except (OSError, UnicodeError) as exc:
        _artifact_error(result, exc)
    else:
        result["artifact"] = str(output)
    latest = state.attempts[-1] if state.attempts else {}
    logs: dict[str, Any] = {key: latest[key] for key in ("stdout", "stderr") if key in latest}
    if result.get("artifact"):
        logs["output"] = result["artifact"]
    if "report" in result:
        logs["report"] = result["report"]
    prompt = state.call_dir / "prompt.md"
    if prompt.is_file():
        logs["prompt"] = str(prompt)
    logs["attempts"] = state.attempts

    def document() -> dict[str, Any]:
        # * Provider argv stays in the deleted envelope. Metadata keeps paths, not log text or secrets.
        return {
            **result, "reasoning": state.reasoning, "requested_resume_id": state.resume_id,
            "relay_session_id": report.get("session_id"), "process_exit_code": state.exit_code,
            "timed_out": underlying == "timed_out", "retried_without_freehand_flags": len(state.attempts) > 1,
            "require_status": state.require_status, "answer_chars": len(answer),
            "max_output_chars": state.limit, "integrity": full, "audit_limitations": AUDIT_LIMITATIONS,
            "result": result, "logs": logs, "relay_run_dir": (state.attempts[-1].get("relay_run_dir")
                                                              if state.attempts else None),
        }

    def publish() -> str | None:
        result["metadata"] = str(metadata)
        try:
            _write_json(metadata, document())
        except (OSError, ValueError) as exc:
            return str(exc)[:500]
        return None

    def finish() -> str:
        if state.catalog_error:
            result["catalog_error"] = state.catalog_error[:500]
        return _dumps(result)

    # * Resume keeps the saved id. A new id is written only after output and metadata exist.
    if result["status"] == "ok" and state.resume_id is not None:
        result["resume_id"] = state.resume_id
    error = publish()
    if error is not None:
        result["metadata"] = None
        _artifact_error(result, OSError(error))
        return finish()
    if result["status"] != "ok" or state.resume_id is not None:
        return finish()
    created = _remember(agent, state)
    if not created:
        if state.catalog_error:
            result["catalog_error"] = state.catalog_error[:500]
            publish()
        return finish()
    result["resume_id"] = created
    error = publish()
    if error is None:
        return finish()
    try:
        _drop_binding(agent, created)
    except (OSError, ValueError) as exc:
        # * The id remains in the catalog, so the visible result keeps that same id.
        state.catalog_error = str(exc)[:500]
        if not result.get("artifact_error"):
            result["artifact_error"] = error[:500]
        return finish()
    result["resume_id"] = None
    _artifact_error(result, OSError(error))
    # * The id was removed. Rewrite metadata so it does not claim that id.
    if publish() is not None:
        try:
            exists = metadata.is_file()
        except OSError:
            exists = False
        if not exists:
            result["metadata"] = None
    return finish()


def _artifact_error(result: dict[str, Any], exc: Exception) -> None:
    text = str(exc).replace("\x00", "")
    if not isinstance(result.get("artifact_error"), str) or not result["artifact_error"]:
        result["artifact_error"] = text[:500]
    if result["status"] == "ok":
        result["underlying_status"] = "ok"
        result["status"] = "error"
        result["reason"] = "subagent artifacts could not be saved"
    result["resume_id"] = None


def validate_arguments(args: dict[str, Any], *, model_required: bool) -> None:
    for key in ("description", "prompt"):
        value = args.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} must be a non-empty string")
    if model_required or "model" in args:
        _plain(args.get("model"), "model", 128)
    if args.get("mode", "read_only") not in MODES:
        raise ValueError("mode must be read_only, no_tools, or read_write")
    if "require_status" in args and type(args["require_status"]) is not bool:
        raise ValueError("require_status must be a boolean")
    if "timeout_s" in args:
        _int_between(args["timeout_s"], "timeout_s", 1, 86400)
    if "resume_id" in args:
        _plain(args["resume_id"], "resume_id", 128)
    if "cwd" in args:
        _path_text(args["cwd"], "cwd", 32768)


def _parse_request(agent: Any, cfg: dict[str, Any], args: dict[str, Any], state: _Call) -> None:
    validate_arguments(args, model_required=not cfg["default_model"])
    state.prompt = args["prompt"]
    state.mode = args.get("mode", "read_only")
    state.require_status = args.get("require_status", False)
    saved = None
    resume_id = args.get("resume_id")
    if resume_id is not None:
        saved = _load_catalog(_catalog_path(agent)).get(resume_id)
        if not isinstance(saved, dict):
            raise ValueError(f"unknown resume id {resume_id!r}")
        for key in ("route", "provider", "model", "relay_session_id"):
            _plain(saved.get(key), f"saved {key}", 32768)
        _path_text(saved.get("cwd"), "saved cwd", 32768)
        state.resume_id = resume_id
        state.relay_session = saved["relay_session_id"]
    requested = args.get("model", saved["route"] if saved is not None else cfg["default_model"])
    entry = cfg["models"].get(requested)
    if entry is None:
        raise ValueError(f"unknown model route {requested!r}; available routes: {_aliases(cfg)}")
    if saved is not None and (
            saved["route"] != requested or saved["provider"] != entry["provider"] or saved["model"] != entry["model"]):
        raise ValueError("resume route, provider or model does not match the saved call")
    state.route, state.provider, state.model = requested, entry["provider"], entry["model"]
    state.reasoning = entry.get("reasoning") or "high"
    state.timeout_s = args.get("timeout_s", entry.get("timeout_s") or cfg["default_timeout_s"])
    state.cwd = _resolve_cwd(args.get("cwd"), str(agent.cfg.get("workdir") or os.getcwd()))
    if saved is not None and not _same_dir(state.cwd, saved["cwd"]):
        raise ValueError("resume cwd does not match the saved call")
    state.relay_script = _resolve_relay(cfg)
    state.shell = _resolve_shell(cfg)
    state.provider_args = _route_args(entry, state.mode)


def run(agent: Any, args: dict[str, Any], call_id: str, cancelled: type[Exception]) -> str:
    """Run a delegation and carry its recorded result through the parent stop path."""
    state = _Call()
    stop: BaseException | None = None
    status = "error"
    cfg = configuration(agent)
    if cfg is not None:
        state.limit = cfg["max_output_chars"]
    if cfg is None or not available(agent):
        state.reason = "subagent is unavailable for this session"
        return _compose(agent, state, status)
    try:
        if not isinstance(args, dict):
            raise ValueError("arguments must be a JSON object")
        _parse_request(agent, cfg, args, state)
        _wait_gate(agent)
        state.call_dir = _ensure_dir(agent, call_id)
        if state.mode in AUDITED:
            state.before = _scan(Path(state.cwd), state.call_dir, agent._check_cancel)
        status = _run_child(agent, state)
    except (KeyboardInterrupt, cancelled) as exc:
        stop, status, state.reason = exc, "cancelled", "cancelled"
    except Exception as exc:
        state.reason = str(exc)
    if state.before is not None and any(attempt.get("released") for attempt in state.attempts):
        try:
            state.after = _scan(Path(state.cwd), state.call_dir, lambda: None)
        except KeyboardInterrupt as exc:
            stop, status, state.reason = exc, "cancelled", "cancelled"
            state.after = _scan(Path(state.cwd), state.call_dir, lambda: None)
    if stop is None:
        try:
            agent._check_cancel()
        except cancelled as exc:
            stop, status, state.reason = exc, "cancelled", "cancelled"
    result = _compose(agent, state, status)
    if stop is not None:
        raise Interrupted(result, stop) from stop
    return result
