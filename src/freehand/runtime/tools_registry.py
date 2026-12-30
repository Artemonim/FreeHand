"""Tool schemas, session tool composition and argument validation for the runtime."""
from __future__ import annotations

import json
import re
from typing import Any, Sequence

try:
    from . import bash_jobs as _bash_jobs
    from . import checkpointtool as _checkpointtool
    from . import filetools as _filetools
    from . import imagetool as _imagetool
    from . import route_policy as _route_policy
    from . import session_history as _session_history
    from . import shellenv as _shellenv
    from . import subagent as _subagent
    from . import timers as _timers
    from . import todotool as _todotool
    from . import winshell as _winshell
except ImportError:
    import bash_jobs as _bash_jobs
    import checkpointtool as _checkpointtool
    import filetools as _filetools
    import imagetool as _imagetool
    import route_policy as _route_policy
    import session_history as _session_history
    import shellenv as _shellenv
    import subagent as _subagent
    import timers as _timers
    import todotool as _todotool
    import winshell as _winshell

COMMAND_TOOLS = ("bash", "powershell", "cmd")
VANILLA_TOOLS = {
    "file_tools": {"enabled": False},
    "bash_jobs": {"enabled": False, "auto_background": False},
    "checkpoint_tool": {"enabled": False},
    "todo_tool": {"enabled": False},
    "timer_tool": {"enabled": False},
    "session_history": {"enabled": False},
}


def apply_vanilla(config: dict[str, Any]) -> None:
    """Apply the process policy to an in-memory configuration without changing its source settings."""
    if _shellenv.vanilla_enabled():
        config.update({name: dict(settings) for name, settings in VANILLA_TOOLS.items()})
        if isinstance(config.get("subagent"), dict):
            config["subagent"] = {**config["subagent"], "auto_background": False}


def tool_specs(user: str = "root", command_shell: str = "bash", *,
               background_capable: bool = False) -> list[dict[str, Any]]:
    """Describe the session's built-in tools."""
    specs = _tool_specs(user, background_capable)
    timeout = "" if background_capable else " The process tree is terminated on timeout_s."
    if command_shell in _winshell.POWERSHELLS:
        label = _winshell.POWERSHELLS[command_shell]
        specs[0].update(name="powershell", description=(
            f"Run a {label} command as {user} in the session working directory. Use PowerShell syntax, "
            "including single-quoted literal strings and & to invoke a quoted executable path. Returns combined "
            "stdout and stderr and the exit code. Use exit $LASTEXITCODE to pass through a native program's status."
            + timeout
        ))
    elif command_shell == "cmd":
        specs[0].update(name="cmd", description=(
            f"Run a Windows CMD batch command as {user} in the session working directory. Use CMD batch syntax, "
            "double quotes around paths with spaces, and double percent signs for FOR variables. Returns combined "
            "stdout and stderr and the exit code. Use exit /b to set a status." + timeout
        ))
    params = specs[0]["parameters"]
    params["properties"]["description"] = {
        "type": "string",
        "description": (
            "Required: a clear, concise description of what this command does, in active voice and in the "
            "person's language. Never use words like 'complex' or 'risk'; just describe what it does. "
            "Use plain words, not internal reasoning. Do not echo the command's text, flags or file paths: "
            "the person often reads this description without seeing the command. "
            "For simple commands (git, npm, standard CLI tools), keep it brief (about 5–10 English words, "
            "or similarly concise in the person's language): "
            "ls → 'List files in current directory'; git status → 'Show working tree status'; "
            "npm install → 'Install package dependencies'. "
            "For commands harder to parse at a glance (pipes, obscure flags, etc.), add enough context to "
            "clarify what they do: find . -name '*.tmp' -delete → 'Find and delete temporary files recursively'; "
            "git reset --hard origin/main → 'Discard all local changes and match remote main'; "
            "curl -s url | jq '.data[]' → 'Fetch JSON from URL and extract data array elements'."
        ),
    }
    params["required"].append("description")
    params["properties"]["cwd"] = {
        "type": "string",
        "description": "Existing directory for this command only, absolute or relative to the session workdir.",
    }
    if background_capable:
        params["properties"]["timeout_s"]["description"] = "Foreground timeout in seconds. Ignored in background."
        params["properties"]["background"] = {
            "type": "boolean", "description": "Return immediately with a job ID for bash_jobs. Default false.",
        }
    specs.append(_imagetool.tool_spec())
    return specs


def _tool_specs(user: str, background_capable: bool = False) -> list[dict[str, Any]]:
    timeout = "." if background_capable else (
        "; the process group is killed after timeout_s seconds (default from config.json). For a job that "
        "should keep running, start it detached and log to a file: nohup CMD > LOG 2>&1 &  then read LOG later."
    )
    return [
    {
        "type": "function",
        "name": "bash",
        "description": (
            f"Run a bash command (bash -lc) as {user} in the workdir from config.json. Returns combined "
            "stdout+stderr and the exit code" + timeout
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "timeout_s": {"type": "integer", "description": "seconds before the command is killed"},
            },
            "required": ["command"],
            "additionalProperties": False,
        },
    },
    ]


TOOLS: list[dict[str, Any]] = tool_specs("root")

REQUIRED_ARGS = {name: ("command",) for name in COMMAND_TOOLS}
REQUIRED_ARGS["view_image"] = ("path",)
REQUIRED_ARGS["subagent"] = ("description", "prompt")
REQUIRED_ARGS["bash_jobs"] = ("action",)
REQUIRED_ARGS["write_file"] = ("description", "path", "content")
REQUIRED_ARGS["edit_file"] = ("description", "path", "edits")
REQUIRED_ARGS["read_file"] = ("description", "path")
REQUIRED_ARGS["grep"] = REQUIRED_ARGS["glob"] = ("description", "pattern")
REQUIRED_ARGS["checkpoint"] = ()
REQUIRED_ARGS["todo"] = ("action",)
REQUIRED_ARGS["timer"] = ("action",)
NO_RESULT = "[harness] this tool call has no result: the agent process stopped before it returned"
# The APIs' answers to a tool call without a result (Messages, Responses, Chat Completions).
UNPAIRED = re.compile(r"`tool_use` ids were found without `tool_result` blocks|No tool output found for function call|"
                      r"must be followed by tool messages responding to each|number of function response parts|"
                      r"not the same number of function calls and responses", re.I)


def invalid_arguments(name: str | None, args: Any, *, subagent_model_required: bool = True,
                      background_capable: bool = False) -> str | None:
    """Why a tool call cannot run as given, or None. Streamed tool inputs can arrive truncated or mistyped."""
    if not isinstance(args, dict):
        return f"{name}: arguments must be a JSON object; nothing was run"
    missing = [k for k in REQUIRED_ARGS.get(str(name), ())
               if not isinstance(args.get(k), list if k == "edits" else str)]
    if missing:
        if name in ("subagent", "subagent_jobs", "bash_jobs", "view_image", "checkpoint", "todo", "timer",
                    *_filetools.ALL_NAMES):
            return f"{name}: missing or invalid argument(s) {', '.join(missing)}; nothing was run"
        return (f"{name}: missing or invalid argument(s) {', '.join(missing)}; nothing was run. "
                f"Received: {json.dumps(args)[:500]}")
    if name == "view_image":
        try:
            _imagetool.validate_arguments(args)
        except ValueError as exc:
            return f"{name}: {exc}; nothing was run"
    if name in _filetools.ALL_NAMES:
        try:
            _filetools.validate_arguments(name, args)
        except ValueError as exc:
            return f"{name}: {exc}; nothing was run"
    if name == "checkpoint":
        try:
            _checkpointtool.validate_arguments(args)
        except ValueError as exc:
            return f"{name}: {exc}; nothing was run"
    if name == "session_history":
        try:
            _session_history.validate_arguments(args)
        except ValueError as exc:
            return f"{name}: {exc}; nothing was run"
    if name == "todo":
        try:
            _todotool.validate_arguments(args)
        except ValueError as exc:
            return f"{name}: {exc}; nothing was run"
    if name == "timer":
        try:
            _timers.validate_arguments(args)
        except ValueError as exc:
            return f"{name}: {exc}; nothing was run"
    if name == "subagent":
        try:
            _subagent.validate_arguments(args, model_required=subagent_model_required)
        except ValueError as exc:
            return f"{name}: {exc}; nothing was run"
    if name == "subagent_jobs":
        try:
            _subagent.validate_jobs(args)
        except ValueError as exc:
            return f"{name}: {exc}; nothing was run"
    if name == "bash_jobs":
        try:
            _bash_jobs.validate_arguments(args)
        except ValueError as exc:
            return f"{name}: {exc}; nothing was run"
    if background_capable and name in COMMAND_TOOLS and "background" in args:
        if type(args["background"]) is not bool:
            return f"{name}: background must be true or false; nothing was run"
        if args["background"]:
            return None
    t = args.get("timeout_s") if name in COMMAND_TOOLS else None
    if t is not None and not (isinstance(t, (int, float)) or (isinstance(t, str) and t.strip().isdigit())):
        return f"{name}: timeout_s must be a number of seconds; nothing was run"
    return None


def compose_session_tools(
    user: str,
    command_shell: str,
    *,
    background_capable: bool,
    subagent_specs: Sequence[dict[str, Any]] | None,
    file_tools: tuple[str, ...],
    checkpoint_tool: bool,
    todo_tool: bool,
    timer_tool: bool,
    session_history: bool,
    allowed_tools: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Compose one session's tool list in wire order from explicit availability."""
    specs = tool_specs(user, command_shell, background_capable=background_capable)
    if background_capable:
        specs.append(_bash_jobs.tool_spec())
    if subagent_specs is not None:
        specs.extend(subagent_specs)
    if file_tools:
        specs.extend(spec for spec in _filetools.tool_specs() if spec["name"] in file_tools)
    if checkpoint_tool:
        specs.append(_checkpointtool.tool_spec())
    if todo_tool:
        specs.append(_todotool.tool_spec())
    if session_history:
        specs.append(_session_history.tool_spec())
    if timer_tool:
        specs.append(_timers.tool_spec())
    if allowed_tools is not None:
        specs = [spec for spec in specs if _route_policy.tool_allowed(allowed_tools, spec["name"], COMMAND_TOOLS)]
    return specs
