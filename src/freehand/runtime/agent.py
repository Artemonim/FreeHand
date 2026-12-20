#!/usr/bin/env python3
"""Freehand runtime: one ReAct loop; the model decides everything else, including what stays in its context.

A run lives in a session directory, $FREEHAND_SESSION (default /freehand):

  prompt.md         system prompt; loaded once at startup
  config.json       runtime settings; loaded at startup, with optional tools refreshed between user turns
  task.md           the task statement (first user message)
  todos.json        the optional session plan, kept across compaction and rewinds
  transcript.json   the input items sent to the model, rewritten after every turn; an edited file replaces the in-memory
                    transcript before the next call (reverted, with the error shown, if the API rejects it)
  src/              this code when the runtime is copied into a container; edits are not reloaded
  log/              journal.jsonl (every call/tool/note), harness.log, outputs/ (full tool outputs), result.md

The call trace (every request as sent, every outcome, every context edit: calltrace.py) is kept outside this tree, in
calltrace.trace_dir(root), where the model does not look for the context it removed.
  .state/           meta.json (counters, hashes), transcript.last_good.json, last_error.txt

Standard library only, Python 3.9+: the runtime is copied into task containers that only have a system python3.
"""
from __future__ import annotations

import base64
import contextlib
import copy
import errno
import getpass
import hashlib
import http.client
import json
import os
import random
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator, Sequence

try:                                   # imported as freehand.runtime.agent
    from . import atomicfile as _atomicfile
    from . import auth as _auth
    from . import bash_jobs as _bash_jobs
    from . import checkpointtool as _checkpointtool
    from . import filelock as _filelock
    from . import filetools as _filetools
    from . import imagetool as _imagetool
    from . import keepalive as _keepalive
    from . import keepalive_request as _keepalive_request
    from . import prompt_cache as _prompt_cache
    from . import providers as _providers
    from . import compaction as _compaction
    from . import progress as _progress
    from . import shellenv as _shellenv
    from . import winshell as _winshell
    from . import calltrace as _trace
    from . import subagent as _subagent
    from . import subagent_jobs as _subagent_jobs
    from . import subagent_usage as _subagent_usage
    from . import todotool as _todotool
except ImportError:                    # run as a script (container mode): its own directory holds the siblings
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import atomicfile as _atomicfile  # noqa: E402
    import auth as _auth  # noqa: E402
    import bash_jobs as _bash_jobs
    import checkpointtool as _checkpointtool
    import filelock as _filelock  # noqa: E402
    import filetools as _filetools
    import imagetool as _imagetool
    import keepalive as _keepalive  # noqa: E402
    import keepalive_request as _keepalive_request  # noqa: E402
    import prompt_cache as _prompt_cache  # noqa: E402
    import providers as _providers  # noqa: E402
    import compaction as _compaction  # noqa: E402
    import progress as _progress  # noqa: E402
    import shellenv as _shellenv  # noqa: E402
    import winshell as _winshell  # noqa: E402
    import calltrace as _trace  # noqa: E402
    import subagent as _subagent  # noqa: E402
    import subagent_jobs as _subagent_jobs
    import subagent_usage as _subagent_usage
    import todotool as _todotool

if os.name == "nt":
    if __package__:
        from . import winprocess as _winprocess
    else:
        import winprocess as _winprocess
# Re-exported: the stream helpers live with the providers.
StreamFailure, StreamInterrupted = _providers.StreamFailure, _providers.StreamInterrupted
iter_sse, read_stream = _providers.iter_sse, _providers.read_stream
image_mime = _providers.image_mime

VERSION = "0.1.5"
H = Path(os.environ.get("FREEHAND_SESSION", "/freehand"))
RUNTIME_DIR = Path(__file__).resolve().parent
RETRY_DELAY_S = 0.2
CONNECTION_RETRY_DELAY_S = 5.0
OVERLOAD_DELAYS_S = (30, 90, 180)
OVERLOAD_BUDGET_S = 900
OVERLOAD_SIGNALS = {"server_is_overloaded", "server_overloaded", "service_unavailable_error", "overloaded_error"}
NETWORK_ERRORS = (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException, OSError)
# Error codes that retrying cannot fix (Sign in with ChatGPT errors-and-recovery, plus API quota exhaustion).
NON_RETRYABLE_CODES = {
    "subscription_sharing_usage_limit_exceeded", "subscription_sharing_user_not_eligible",
    "subscription_sharing_unsupported_capability", "subscription_sharing_route_not_supported",
    "subscription_sharing_invalid_user", "chatpass_v2_scope_not_authorized",
    "chatpass_v2_invalid_authorization_context", "insufficient_quota",
    "quota_exceeded", "usage_limit_reached", "billing_hard_limit_reached", "invalid_api_key",
    "authentication_error", "permission_error", "invalid_request_error", "context_length_exceeded",
    "model_not_found", "content_policy_violation",
}
USAGE_LIMIT_CODE = "subscription_sharing_usage_limit_exceeded"

def _per_million(inp: float, cached: float, write: float, out: float) -> dict[str, float]:
    return {"input": inp / 1e6, "cached_input": cached / 1e6, "cache_write": write / 1e6, "output": out / 1e6}


# USD per token, the prices the model sees in its status line; unknown models show no cost rather than a wrong one.
# Official standard rates (developers.openai.com/api/docs/pricing, read 2026-10-11): input, cached input, cache write,
# output. A request with more than LONG_CONTEXT_ABOVE input tokens is billed entirely at its "long" rates.
# Benchmark runs pin flat gpt-6-astra rates instead (integrations/harbor.py). Prices change: pricing_per_token
# in a session's config.json overrides this table.
LONG_CONTEXT_ABOVE = 272_000
KEEPALIVE_PRICE_HOSTS = {
    "api.openai.com": ("openai", "gpt-", "o"), "api.anthropic.com": ("anthropic", "claude-"),
    "generativelanguage.googleapis.com": ("google", "gemini-"), "api.deepseek.com": ("deepseek", "deepseek-"),
    "api.moonshot.ai": ("moonshot", "kimi-"), "api.moonshot.cn": ("moonshot", "kimi-"),
    "dashscope-intl.aliyuncs.com": ("alibaba", "qwen"), "dashscope.aliyuncs.com": ("alibaba", "qwen"),
    "api.z.ai": ("zai", "glm-"), "open.bigmodel.cn": ("zhipu", "glm-"),
    "api.minimax.io": ("minimax", "minimax-"), "api.minimaxi.com": ("minimax", "minimax-"),
    "api.x.ai": ("xai", "grok-"), "api.mistral.ai": ("mistral", "mistral-"),
}
PRICING: dict[str, dict[str, Any]] = {
    "gpt-6.2-astra": {**_per_million(8, 0.40, 10, 40), "long": _per_million(16, 0.80, 20, 60)},
    "gpt-6.2-sol": {**_per_million(2, 0.10, 2.50, 10), "long": _per_million(4, 0.20, 5, 15)},
    "gpt-6.1-sol": {**_per_million(2, 0.10, 2.50, 10), "long": _per_million(4, 0.20, 5, 15)},
    "gpt-6.1-terra": {**_per_million(1, 0.05, 1.25, 5), "long": _per_million(2, 0.10, 2.50, 7.50)},
    "gpt-6-astra": {**_per_million(10, 1, 12.50, 50), "long": _per_million(20, 2, 25, 75)},
    "gpt-6-sol": {**_per_million(2, 0.20, 2.50, 10), "long": _per_million(4, 0.40, 5, 15)},
    "gpt-6-luna": {**_per_million(0.10, 0.01, 0.125, 0.50), "long": _per_million(0.20, 0.02, 0.25, 0.75)},
    "gpt-5.6-sol": {**_per_million(4, 0.40, 5, 20), "long": _per_million(8, 0.80, 10, 30)},   # promotional price
    "gpt-5.6-terra": {**_per_million(2, 0.20, 2.50, 12), "long": _per_million(4, 0.40, 5, 18)},
    "gpt-5.6-luna": {**_per_million(0.20, 0.02, 0.25, 1.20), "long": _per_million(0.40, 0.04, 0.50, 1.80)},
    # Anthropic list prices (read 2026-10-06): input, cache read, 5-minute cache write, output.
    "claude-fable-5-2": _per_million(8, 0.20, 10, 40),
    "claude-fable-5-1": _per_million(10, 0.25, 12.50, 50),
    "claude-fable-5": _per_million(10, 1, 12.50, 50),
    "claude-opus-5-5": _per_million(4, 0.20, 5, 20),
    "claude-opus-5": _per_million(5, 0.50, 6.25, 25),
    "claude-opus-4-8": _per_million(5, 0.50, 6.25, 25),
    "claude-opus-4-7": _per_million(5, 0.50, 6.25, 25),
    "claude-opus-4-6": _per_million(5, 0.50, 6.25, 25),
    "claude-sonnet-4-6": _per_million(3, 0.30, 3.75, 15),
    "claude-sonnet-5-5": _per_million(2, 0.20, 2.50, 10),
    "claude-sonnet-5": _per_million(2, 0.20, 2.50, 10),
    "claude-haiku-5-5": {**_per_million(0.10, 0.01, 0.125, 0.50), "long": _per_million(0.50, 0.05, 0.625, 2.50),
                         "long_above": 100_000},
    "claude-haiku-4-5": _per_million(1, 0.10, 1.25, 5),
    "claude-sonnet-4-5": _per_million(3, 0.30, 3.75, 15),
    "claude-opus-4-5": _per_million(5, 0.50, 6.25, 25),
    # Google Gemini, DeepSeek, Moonshot/Kimi, Z.ai/GLM, MiniMax, xAI: input, cache read, cache write, output.
    "gemini-4-neon": _per_million(3.00, 0.15, 3.00, 15.00),
    "gemini-4-hydrogen": _per_million(1.50, 0.075, 1.50, 7.50),
    "gemini-4-carbon": _per_million(2.00, 0.10, 2.00, 10.00),
    "gemini-4-argon": _per_million(2.00, 0.10, 2.00, 10.00),
    "gemini-2.5-pro": {**_per_million(1.25, 0.125, 1.25, 10), "long": _per_million(2.50, 0.25, 2.50, 15),
                       "long_above": 200_000},
    "gemini-2.5-flash": _per_million(0.30, 0.03, 0.30, 2.50),
    "gemini-2.5-flash-lite": _per_million(0.10, 0.01, 0.10, 0.40),
    "deepseek-v4-pro": _per_million(0.66, 0.022, 0.66, 1.98),
    "deepseek-v4.1-flash": _per_million(0.15, 0.003, 0.15, 0.60),
    "deepseek-v4-flash": _per_million(0.15, 0.003, 0.15, 0.60),
    "deepseek-chat": _per_million(0.28, 0.028, 0.28, 0.42),
    "deepseek-reasoner": _per_million(0.28, 0.028, 0.28, 0.42),
    "kimi-k3.1-pro": _per_million(2.00, 0.20, 2.00, 10.00),
    "kimi-k3": _per_million(2.00, 0.20, 3.00, 10.00),
    "kimi-k2.7-code": _per_million(0.60, 0.10, 0.60, 3.50),
    "kimi-k2.6": _per_million(0.60, 0.10, 0.60, 3.00),
    "qwen3.8-max": _per_million(2.00, 0.25, 2.50, 6.00),
    "qwen3.8-flash": _per_million(0.15, 0.016, 0.20, 0.47),
    "glm-5.3": _per_million(1.40, 0.26, 1.40, 4.40),
    "glm-5": _per_million(1.00, 0.20, 1.00, 3.20),
    "glm-4.7": _per_million(0.60, 0.11, 0.60, 2.20),
    "minimax-m3": {**_per_million(0.30, 0.06, 0.30, 1.20), "long": _per_million(0.60, 0.12, 0.60, 2.40),
                   "long_above": 512_000},
    "minimax-m3.1-flash": _per_million(0.15, 0.015, 0.15, 0.60),
    "mistral-large-4": _per_million(0.70, 0.07, 0.70, 2.10),
    "gpt-oss-120b": _per_million(0.15, 0.075, 0.15, 0.60),
    "grok-4.7": {**_per_million(2.00, 0.50, 2.00, 6.00), "long": _per_million(4.00, 1.00, 4.00, 12.00),
                 "long_above": 200_000},
    "grok-4": _per_million(3.00, 0.75, 3.00, 15.00),
}


def cached_pricing(model: str) -> dict[str, Any] | None:
    """Per-token pricing from models.json (populated by `freehand models --sync`), when not in PRICING."""
    try:
        data = json.loads((_auth.home() / "models.json").read_text(encoding="utf-8"))
        models = data.get("models") if isinstance(data, dict) else None
        if not isinstance(models, dict):
            return None
        bm = base_model(model)
        for key in (model, bm, bm.lower()):
            entry = models.get(key)
            if isinstance(entry, dict) and isinstance(entry.get("pricing"), dict):
                return entry["pricing"]
    except (OSError, ValueError):
        pass
    return None


def base_model(model: Any) -> str:
    """The model's own name without a gateway or provider prefix, for the built-in tables: gw-gpt-6-astra ->
    gpt-6-astra, deepseek/deepseek-reasoner -> deepseek-reasoner, my-gateway-claude-opus-5-5 -> claude-opus-5-5."""
    name = str(model or "").split("@", 1)[0]
    slug = name.rsplit("/", 1)[-1].split(":", 1)[0]
    low = slug.lower()
    if low in PRICING:
        return low
    for fam in ("claude-", "gemini-", "deepseek-", "kimi-", "qwen", "glm-", "minimax-", "grok-"):
        i = low.find(fam)
        if i >= 0:
            return low[i:]
    return max((k for k in PRICING if low.endswith("-" + k)), key=len, default=slug)

DEFAULT_CONFIG: dict[str, Any] = {
    "model": "gpt-6-astra",
    "api_base": "https://api.openai.com/v1",
    "provider": "openai-responses",
    "api_key_env": "OPENAI_API_KEY",
    "auth": "auto",
    "stream": True,
    "prompt_cache_key": True,
    "reasoning_effort": "high",
    "reasoning_summary": None,
    "service_tier": None,
    "progress_updates": False,
    "max_output_tokens": None,
    "parallel_tool_calls": True,
    "keep_reasoning_items": True,
    "compaction": dict(_compaction.DEFAULTS),
    "workdir": "/app",
    "bash_timeout_s": 120,
    "bash_jobs": dict(_bash_jobs.DEFAULTS),
    "tool_output_max_chars": 40000,
    "image_max_bytes": 4000000,
    "status_line": True,
    "max_turns": 1000,
    "max_cost_usd": None,
    "pricing_per_token": None,
    "context_window": None,
    "shell_environment_policy": None,
    "send_reasoning": "auto",
    "request_extra": None,
    "accounts": None,
    "subagent": json.loads(json.dumps(_subagent.DEFAULT_SUBAGENT)),
    "file_tools": dict(_filetools.DEFAULTS),
    "checkpoint_tool": dict(_checkpointtool.DEFAULTS),
    "todo_tool": dict(_todotool.DEFAULTS),
    "retry_budget_s": None,
    "request_max_retries": 4,
    "stream_max_retries": 5,
    "overload_max_retries": len(OVERLOAD_DELAYS_S),
    "unbounded_connection_retries": True,
    "stream_idle_timeout_ms": 300000,
    "_doc": {
        "model": "logical model name sent to the API (the proxy at api_base maps it to deployments)",
        "api_base": "OpenAI-compatible Responses API base URL including the version; POST {api_base}/responses",
        "provider": "openai-responses | anthropic | openai-chat: the API, and the native format of transcript.json",
        "api_key_env": "environment variable holding the API key; unset = no key (e.g. behind a proxy)",
        "auth": "auto | chatgpt | api_key | google | none: auto uses the ChatGPT sign-in (`freehand login`) when there "
                "is one, otherwise the API key from api_key_env, otherwise no Authorization header; google sends an "
                "access token from the Google Cloud sign-in (Vertex AI)",
        "stream": "stream responses as server-sent events; always on with a ChatGPT sign-in, which requires it",
        "prompt_cache_key": "send the session ID as prompt_cache_key and as the session_id header, so the provider "
                            "routes every turn of the session to the same prompt cache",
        "reasoning_effort": "low | medium | high: reasoning effort of every model call",
        "reasoning_summary": "auto | concise | detailed: ask for reasoning summaries to show the person; null = none",
        "service_tier": "openai-responses: processing tier sent unchanged, e.g. priority; null = omit the field",
        "progress_updates": "progress instructions and bounded silence reminders; interactive sessions default to true",
        "max_output_tokens": "cap on output tokens per model call; null = no cap",
        "parallel_tool_calls": "whether the model may emit several tool calls in one turn (they run in order)",
        "keep_reasoning_items": "keep encrypted reasoning items in the transcript "
                                "(continuity of reasoning across turns)",
        "workdir": "cwd of bash and the base for relative paths",
        "bash_timeout_s": "default foreground seconds before handoff or termination (overridable with timeout_s)",
        "bash_jobs": "enable background commands and handoff on timeout (both default true)",
        "tool_output_max_chars": "a tool result longer than this is truncated in the middle in the transcript; "
                                 "the full text is saved under log/outputs/",
        "image_max_bytes": "largest image file attached from a message or view_image",
        "status_line": "append turn, context, tokens, cost, local clock, run/session times and subagents each turn",
        "max_turns": "maximum loop iterations per run or user message; null = unlimited",
        "max_cost_usd": "the loop stops when the accumulated cost exceeds this; null = unlimited",
        "pricing_per_token": "override cost with USD rates for input, cached_input, output and optionally cache_write "
                             "(defaults to the input rate). With null, use the reported cost, then model rates",
        "context_window": "the model's context window in tokens, shown to you in the status line; null = not shown",
        "shell_environment_policy": "Subprocess env filter: inherit (all|core|none), "
                                    "ignore_default_excludes, exclude, include_only, set",
        "send_reasoning": "openai-chat: auto | true | false: send earlier reasoning back where the model expects it",
        "request_extra": "openai-chat: extra request fields for the service, "
                         "e.g. {\"reasoning\": {\"effort\": \"high\"}}",
        "retry_budget_s": "optional cap on accumulated retry waits per model call, excluding request time; "
                          "null = use retry counts and keep waiting for a lost network",
        "request_max_retries": "HTTP request retries (0-100, default 4)",
        "stream_max_retries": "stream reconnection retries per transport (0-100, default 5)",
        "overload_max_retries": "delayed retries for confirmed overload per turn (0-3, default 3)",
        "unbounded_connection_retries": "keep waiting for failed remote connections until cancelled",
        "stream_idle_timeout_ms": "milliseconds without response data before reconnecting (default 300000)",
        "accounts": "gateway prefix -> one account behind it, e.g. {\"gw-\": \"team-a\"}: gw-gpt-6-astra is "
                    "requested as gw/gpt-6-astra@team-a (LiteLLM deployment names); null = the gateway picks",
        "subagent": "optional AgentRelay delegation (enabled false, auto_background true). Unknown keys are kept",
        "file_tools": "enable write_file and edit_file for UTF-8 text (default true)",
        "checkpoint_tool": "enable model-requested checkpoints that retain original user messages (default true)",
        "todo_tool": "enable a persistent plan for this session (default true)",
    },
}

COMMAND_TOOLS = ("bash", "powershell", "cmd")
VANILLA_TOOLS = {
    "file_tools": {"enabled": False},
    "bash_jobs": {"enabled": False, "auto_background": False},
    "checkpoint_tool": {"enabled": False},
    "todo_tool": {"enabled": False},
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


# ----------------------------------------------------------------------------------------------------------------- #
def now() -> float:
    return time.time()


def monotonic() -> float:
    return time.monotonic()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def _json_bytes(data: Any) -> bytes:
    return (json.dumps(data, indent=1, ensure_ascii=False) + "\n").encode("utf-8")


def write_json(path: Path, data: Any, *, expected_sha: str | None = None) -> bytes:
    raw = _json_bytes(data)
    if expected_sha is not None and sha(path.read_bytes()) != expected_sha:
        raise ValueError("checkpoint aborted because a concurrent manual edit to transcript.json took priority")
    _atomicfile.write_bytes(path, raw)
    return raw


def src_hash(src: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(src.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts:
            h.update(str(p.relative_to(src)).encode())
            h.update(p.read_bytes())
    return h.hexdigest()


def image_part(data: bytes) -> dict[str, Any] | None:
    """An input_image part for *data*, or None when it is not a png/jpeg/gif/webp image."""
    mime = image_mime(data)
    if not mime:
        return None
    return {"type": "input_image", "image_url": f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}",
            "detail": "auto"}


REQUIRED_ARGS = {name: ("command",) for name in COMMAND_TOOLS}
REQUIRED_ARGS["view_image"] = ("path",)
REQUIRED_ARGS["subagent"] = ("description", "prompt")
REQUIRED_ARGS["bash_jobs"] = ("action",)
REQUIRED_ARGS["write_file"] = ("description", "path", "content")
REQUIRED_ARGS["edit_file"] = ("description", "path", "edits")
REQUIRED_ARGS["checkpoint"] = ("summary",)
REQUIRED_ARGS["todo"] = ("action",)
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
        if name in ("subagent", "subagent_jobs", "bash_jobs", "view_image", "checkpoint", "todo", *_filetools.NAMES):
            return f"{name}: missing or invalid argument(s) {', '.join(missing)}; nothing was run"
        return (f"{name}: missing or invalid argument(s) {', '.join(missing)}; nothing was run. "
                f"Received: {json.dumps(args)[:500]}")
    if name == "view_image":
        try:
            _imagetool.validate_arguments(args)
        except ValueError as exc:
            return f"{name}: {exc}; nothing was run"
    if name in _filetools.NAMES:
        try:
            _filetools.validate_arguments(name, args)
        except ValueError as exc:
            return f"{name}: {exc}; nothing was run"
    if name == "checkpoint":
        try:
            _checkpointtool.validate_arguments(args)
        except ValueError as exc:
            return f"{name}: {exc}; nothing was run"
    if name == "todo":
        try:
            _todotool.validate_arguments(args)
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


@dataclass
class _ToolCall:
    number: int
    provider_id: Any
    name: str | None
    args: Any
    error: str | None
    prepared: list[_subagent._Call] | None = None
    job: _bash_jobs._Job | None = None

    @property
    def display_args(self) -> dict[str, Any]:
        if self.name == "view_image" and self.error:
            return {}
        if self.name in _filetools.NAMES:
            return _filetools.display_args(self.name, self.args)
        if self.name == "todo":
            # * Only committed items belong in the display. A proposal can be invalid or fail to save.
            action = self.args.get("action") if isinstance(self.args, dict) else None
            return {"action": action} if action in _todotool.ACTIONS else {}
        if self.name == "checkpoint":
            # * The full summary belongs only in the native call, outside the journal and display events.
            keep = self.args.get("keep_recent_turns") if isinstance(self.args, dict) else None
            return {"keep_recent_turns": keep} if type(keep) is int else {}
        return self.args if isinstance(self.args, dict) else {}

    @property
    def call_id(self) -> str:
        return str(self.provider_id or self.number)


@dataclass
class _Checkpoint:
    call: _ToolCall
    prefix: list[dict[str, Any]]


IMAGE_TOKENS_EST = 1500                # a rough per-image figure for the display's estimate (not billed, not sent)


def text_size(value: Any, provider: str | None = None) -> tuple[int, int]:
    """(JSON characters without image data, number of images) of transcript items. An image is hundreds of KB of
    base64 but only a thousand or two tokens, so a context estimate scaled by bytes must leave images out."""
    if isinstance(value, list) and provider in (_providers.ANTHROPIC, _providers.RESPONSES):
        value = _sendable_items(value, provider)
    images = {id(block) for block in _image_parts(value, provider)}
    count = 0

    def strip(v: Any) -> Any:
        nonlocal count
        if isinstance(v, dict):
            if id(v) in images:
                count += 1
                return {"type": v.get("type")}
            return {k: strip(x) for k, x in v.items()}
        if isinstance(v, list):
            return [strip(x) for x in v]
        return v

    return len(json.dumps(strip(value), ensure_ascii=False)), count


def estimate_tokens(t0: int, before: list[Any], after: list[Any]) -> tuple[int | None, int, int]:
    """The context after an edit, from the context before it (*t0* tokens): text scaled by its size, images counted.
    Returns (estimate, images before, images after)."""
    return estimate_from_sizes(t0, text_size(before), text_size(after))


def estimate_from_sizes(t0: int, before: tuple[int, int], after: tuple[int, int]) -> tuple[int | None, int, int]:
    (b, bi), (a, ai) = before, after
    if not t0 or not b:
        return None, bi, ai
    text = max(t0 - bi * IMAGE_TOKENS_EST, 0)
    return round(text * a / b + ai * IMAGE_TOKENS_EST), bi, ai


def _unscaled_tokens(size: tuple[int, int]) -> int:
    """Estimate transcript tokens independently of prompt and tool overhead."""
    chars, images = size
    return (chars + 3) // 4 + images * IMAGE_TOKENS_EST


IMAGE_TYPES = ("input_image", "image", "image_url")     # Responses, Messages, Chat Completions
TEXT_TYPES = (None, "text", "input_text", "output_text")
VIEW_LABEL_CHARS = 400                 # text a model may add beside the images it views ("[screenshot of ...]")


def _image_block(part: dict[str, Any]) -> bool:
    return part.get("type") in IMAGE_TYPES or isinstance(part.get("inlineData") or part.get("inline_data"), dict)


def image_payload(part: dict[str, Any]) -> str:
    """An image part's data (a data: URL, base64, or a URL), whichever of the three formats it is in."""
    src = part.get("source") or part.get("inlineData") or part.get("inline_data")
    if isinstance(src, dict):
        return str(src.get("data") or src.get("url") or "")
    url = part.get("image_url")
    while isinstance(url, dict):
        if isinstance(url.get("url"), str) and url["url"]:
            return url["url"]
        url = url.get("image_url")
    return str(url or part.get("path") or "")


def _image_identity(part: dict[str, Any]) -> tuple[str, bytes]:
    """Use the bytes across provider conversions. Never resolve a URL or path from an edit."""
    payload = image_payload(part)
    src = part.get("source") or part.get("inlineData") or part.get("inline_data")
    header, _, encoded = payload.partition(",")
    if not (header.startswith("data:image/") and header.endswith(";base64")):
        encoded = ""
    if isinstance(src, dict) and src.get("data") and src.get("type", "base64") == "base64":
        encoded = payload
    if encoded:
        try:
            data = base64.b64decode(encoded, validate=True)
            return "bytes:" + sha(data), data
        except ValueError:
            pass
    return "url:" + payload, b""


def _classify_image(part: dict[str, Any], provider: str | None) -> tuple[str, bytes, str]:
    """Use the adapter's input shape for both preservation checks and delivery reports."""
    if provider == _providers.CHAT:
        part = _providers.Chat.normalize_parts([{"content": [part]}])[0]["content"][0]
    if provider in (_providers.CHAT, _providers.COPILOT):
        wrapper = part.get("image_url")
        url = wrapper.get("url") if isinstance(wrapper, dict) else None
        if part.get("type") != "image_url" or not isinstance(url, str):
            return "excluded", b"", "excluded"
        if provider == _providers.COPILOT and not re.match(r"data:image/[\w.+-]+;base64,", url):
            return "url:" + url, b"", "unconfirmed"
        part = {"image_url": url}
    elif provider == _providers.ANTHROPIC:
        if part.get("type") != "image":
            return "excluded", b"", "excluded"
        source = part.get("source")
        if not _providers.Anthropic.valid_image_source(source):
            path = part.get("path")
            if isinstance(path, str) and path:
                return "path:" + path, b"", "unconfirmed"
            return "excluded", b"", "excluded"
        part = {"source": source}
    elif provider == _providers.RESPONSES:
        if part.get("type") != "input_image" or not isinstance(part.get("image_url"), str):
            return "excluded", b"", "excluded"
        part = {"image_url": part["image_url"]}
    key, data = _image_identity(part)
    return key, data, "inline" if data else "unconfirmed"


def _sendable_items(items: Sequence[Any], provider: str | None) -> list[dict[str, Any]]:
    """Apply the adapter's exclusions while preserving the block identities used by text_size."""
    messages = [item for item in items if isinstance(item, dict)]
    if provider == _providers.ANTHROPIC:
        return _providers.Anthropic.sendable(messages)
    if provider == _providers.RESPONSES:
        return _providers.Responses.sendable(messages)
    return messages


def user_digest(item: dict[str, Any], provider: str | None = None) -> str:
    """Fingerprint visible content independently of provider envelopes and block boundaries."""
    content = item.get("content", item.get("parts") if provider is None else None)
    parts = content if isinstance(content, list) else [content]
    texts, images = [], []
    for part in parts:
        if isinstance(part, str):
            texts.append(part)
        elif isinstance(part, dict):
            if _image_block(part):
                images.append(_classify_image(part, provider)[0])
            elif part.get("type") in TEXT_TYPES and isinstance(part.get("text"), str):
                texts.append(part["text"])
    return sha(json.dumps(["freehand:user:v1", "".join(texts), images], separators=(",", ":")).encode())


def _user_counts(items: list[dict[str, Any]], provider: str | None) -> Counter:
    return Counter(user_digest(item, provider) for item in _sendable_items(items, provider)
                   if item.get("role") == "user" and (provider is None or item.get("content") is not None))


def user_origins(meta: dict[str, Any], retained: list[dict[str, Any]] | None = None, *,
                 provider: str | None = None,
                 before_compaction: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Unknown history stays unverified. Only intentional cuts retire tracked occurrences."""
    registry = meta.get("user_origins")
    if (not isinstance(registry, dict) or registry.get("version") != 1
            or not isinstance(registry.get("digests"), list)):
        return {"version": 1, "complete": False, "digests": []}
    digests = [d for d in registry["digests"] if isinstance(d, str) and re.fullmatch("[0-9a-f]{64}", d)]
    complete = registry.get("complete") is True and len(digests) == len(registry["digests"])
    if retained is not None:
        remaining = _user_counts(retained, provider)
        if before_compaction is not None:
            # * An earlier manual deletion cannot be attributed to the summary.
            remaining.update(Counter(digests) - _user_counts(before_compaction, provider))
        kept = []
        for digest in digests:
            if remaining[digest]:
                kept.append(digest)
                remaining[digest] -= 1
        digests = kept
    return {"version": 1, "complete": complete, "digests": digests}


def _origin_status(registry: dict[str, Any], items: list[dict[str, Any]],
                   provider: str | None = None) -> tuple[str, dict[str, Any]]:
    needed = Counter(registry["digests"])
    count = len(registry["digests"])
    missing = sum((needed - _user_counts(items, provider)).values())
    lines = []
    if not registry["complete"]:
        lines.append("WARNING: original user messages: unverified (legacy history). "
                     "Cannot confirm earlier messages remain.")
    if missing:
        lines.append(f"WARNING: {missing} of {count} tracked original user messages are missing or changed")
    elif count or registry["complete"]:
        lines.append(f"Original user messages: preserved ({count}/{count})")
    return "\n".join(lines), dict(original_users_tracked=count, original_users_present=count - missing,
                                 original_users_missing=missing, original_users_complete=registry["complete"])


def _image_parts(items: Any, provider: str | None) -> Iterator[dict[str, Any]]:
    """Only content blocks can carry visual input. Tool arguments are opaque JSON."""
    def blocks(content: Any) -> Iterator[dict[str, Any]]:
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if _image_block(block):
                    yield block
                elif block.get("type") == "tool_result" and provider in (None, _providers.ANTHROPIC):
                    yield from blocks(block.get("content"))

    for item in _sendable_items(items if isinstance(items, list) else [items], provider):
        if item.get("role") == "user":
            yield from blocks(item.get("content", item.get("parts") if provider is None else None))
        elif item.get("type") == "function_call_output" and provider in (None, _providers.RESPONSES):
            yield from blocks(item.get("output"))


def _images(items: list[Any], provider: str) -> Iterator[tuple[str, bytes, str]]:
    for part in _image_parts(items, provider):
        yield _classify_image(part, provider)


def _added_images(before: list[Any], after: list[Any], provider: str) -> tuple[list[dict[str, Any]], list[str]]:
    remaining = Counter(key for key, _, _ in _images(before, provider))
    added = []
    keys = []
    for key, data, status in _images(after, provider):
        if remaining[key]:
            remaining[key] -= 1
            continue
        mime = _providers.image_mime(data)
        keys.append(sha(key.encode("utf-8", "surrogatepass")))
        added.append({"format": mime.split("/")[-1].upper() if mime else "unknown",
                      "bytes": len(data) if data else None, "status": status, **_imagetool.dimensions(data)})
    return added, keys


def _image_report(added: list[dict[str, Any]], total: int) -> list[str]:
    lines = []
    for info in added[:4]:
        size = f"{info['w']}x{info['h']}" if info.get("w") and info.get("h") else "unknown dimensions"
        amount = f"{info['bytes']} bytes" if info["bytes"] is not None else "unknown size"
        delivery = {"inline": "included in this request as an image input",
                    "excluded": "not included", "unconfirmed": "unresolved, inclusion unconfirmed"}[info["status"]]
        lines.append(f"Added image: {info['format']} {size}, {amount}, {delivery}.")
    if total > 4:
        lines.append(f"+{total - 4} more; total {total} added images.")
    return lines


def image_size(payload: str) -> dict[str, int]:
    """{"kb": size, "w": width, "h": height} of a base64 image (width and height when the header gives them)."""
    b64 = payload.partition("base64,")[2] if payload.startswith("data:") else payload
    out = {"kb": len(b64) * 3 // 4 // 1024}
    try:
        head = base64.b64decode(b64[:87_384] + "=" * (-len(b64[:87_384]) % 4))
    except ValueError:
        return out
    out.update(_imagetool.dimensions(head))
    return out


def _edit_tokens(value: Any, out: list[tuple[str, str]]) -> None:
    """A transcript flattened for comparing two versions of it: ("t", text), ("i", image data), ("u", a user
    message's own fields) and ("o", anything else's own fields). A string content and a list of one text block are
    the same text, so turning one into the other is not a change."""
    if isinstance(value, str):
        out.append(("t", value))
    elif isinstance(value, list):
        for v in value:
            _edit_tokens(v, out)
    elif isinstance(value, dict):
        if value.get("type") in IMAGE_TYPES:
            out.append(("i", image_payload(value)))
        elif value.get("type") in TEXT_TYPES and isinstance(value.get("text"), str) and "content" not in value:
            out.append(("t", value["text"]))
        else:
            own = {k: v for k, v in value.items() if k != "content"}
            out.append(("u" if own.get("role") == "user" and own.get("type") in (None, "message") else "o",
                        json.dumps(own, sort_keys=True, ensure_ascii=False)))
            _edit_tokens(value.get("content"), out)
    elif value is not None:
        out.append(("o", json.dumps(value)))


def viewed_images(before: list[Any], after: list[Any]) -> list[dict[str, int]] | None:
    """When an edit only puts images into the transcript, the way the prompt tells the model to view one, the new
    images' sizes; None when it changed anything else. Short labels beside the images, a user message holding them,
    and images taken out at the same time (swapping a screenshot for a newer one) still count as viewing."""
    a: list[tuple[str, str]] = []
    b: list[tuple[str, str]] = []
    _edit_tokens(before, a)
    _edit_tokens(after, b)
    had = {d for k, d in a if k == "i"}
    added = [d for k, d in b if k == "i" and d not in had]
    if not added:
        return None
    a, b = [t for t in a if t[0] != "i"], [t for t in b if t[0] != "i"]
    i, label = 0, 0
    for t in b:
        if i < len(a) and t == a[i]:
            i += 1
        elif t[0] == "t":
            label += len(t[1])
        elif t[0] != "u":
            return None
    if i < len(a) or label > VIEW_LABEL_CHARS:
        return None
    return [image_size(d) for d in added]


def strip_image_parts(items: list[dict[str, Any]]) -> int:
    """Replace every input_image part in *items* with a short text stand-in. Returns how many were removed."""
    removed = 0
    for it in items:
        content = it.get("content")
        if not isinstance(content, list):
            continue
        kept: list[dict[str, Any]] = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "input_image":
                removed += 1
                kept.append({"type": "input_text", "text": "[harness] an attached image was removed because the API "
                                                           "rejected it as invalid image data]"})
            else:
                kept.append(part)
        it["content"] = kept
    return removed


def strip_reasoning_items(items: list[dict[str, Any]]) -> int:
    """Remove every reasoning item from *items* in place. Returns how many were removed."""
    kept = [it for it in items if it.get("type") != "reasoning"]
    removed = len(items) - len(kept)
    items[:] = kept
    return removed


def dev_message(text: str) -> dict[str, Any]:
    return {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": text}]}


def user_message(parts: list[dict[str, Any]]) -> dict[str, Any]:
    return {"type": "message", "role": "user", "content": parts}


def message_origin(display: str | None, source: str | None) -> dict[str, str]:
    """Keep the original message and its editable prompt separate from the provider's expanded text."""
    return {k: v for k, v in (("display", display), ("source", source)) if v is not None}


def truncate_middle(text: str, limit: int, full_path: str | None) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head
    removed = len(text) - head - tail
    where = f"; full output: {full_path}" if full_path else ""
    return text[:head] + f"\n…[{removed} chars truncated{where}]…\n" + text[-tail:]


def _error_signals(body: str) -> set[str]:
    """Keep both code and type so an overload hint cannot mask an explicit terminal error."""
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return set()
    if not isinstance(data, dict):
        return set()
    return {value for obj in (data, data.get("error")) if isinstance(obj, dict)
            for value in (obj.get("code"), obj.get("type")) if isinstance(value, str)}


class ModelError(Exception):
    """An API call that failed for good. *status* 0: no answer at all (the connection, not the service)."""

    def __init__(self, status: int, body: str, *, stream_code: str | None = None):
        super().__init__(f"HTTP {status}: {body[:2000]}" if status else body[:2000])
        self.status = status
        self.body = body
        self.code = _auth.error_code(body)
        signals = _error_signals(body)
        if isinstance(stream_code, str):
            signals.add(stream_code)
        self.terminal = _non_retryable_code(self.code) or bool(signals & NON_RETRYABLE_CODES)
        self.policy_capacity = bool(signals & {"policy_capacity", "policy_capacity_unavailable"})
        self.overloaded = (not self.terminal and not self.policy_capacity and (status in (200, 429) or status >= 500)
                           and bool(signals & OVERLOAD_SIGNALS))
        self.retried_s = 0.0

    def rejects_transcript_edit(self) -> bool:
        if self.status == 400:
            return True
        if self.status == 422:
            # Only content-schema diagnostics identify the edited history, not tool definitions or model settings.
            message = error_detail(self.body)
            return bool(re.search(r"\b(?:messages|input)(?:\[\d+\]|\.\d+)(?:\.content)?(?=\s|:|$)", message, re.I)
                        and re.search(r"\b(?:missing field|invalid type|unknown variant|unknown field)\b",
                                      message, re.I))
        # A gateway can accept the HTTP request and reject its tool history inside the stream.
        if self.status != 200 or self.code not in ("validation_error", "invalid_request_error"):
            return False
        message = error_detail(self.body)
        return ("no tool call found for function call output" in message.lower()
                or bool(UNPAIRED.search(message)))


def _non_retryable_code(code: object) -> bool:
    return isinstance(code, str) and code in NON_RETRYABLE_CODES


def image_input_error(body: str) -> bool:
    """Some gateways report image validation as an HTTP 200 stream with an unknown error code."""
    return bool(re.search(r"input_image image_url normalization error|\binvalid_image(?:_[a-z]+)?\b|"
                          r"\binvalid image\b|\bimage data\b.*\b(?:invalid|valid image|decode)\b", body, re.I))


def _connection_problem(exc: BaseException | None) -> str:
    """What went wrong with a connection, in words rather than an exception's repr."""
    if isinstance(exc, _providers.InvalidToolJSON):
        return str(exc)
    if isinstance(exc, StreamInterrupted):
        return "the connection was cut before the reply was finished"
    if isinstance(exc, _providers.StreamStalled):
        return f"the service did not answer in time ({exc})"
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "the service did not answer in time"
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, ConnectionRefusedError):
            return "the connection was refused (is the service running at that address?)"
        if isinstance(reason, socket.gaierror):
            return "the service's address could not be found (DNS); check the network or api_base"
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return "the service did not answer in time"
        return f"could not reach the service: {reason}"
    if isinstance(exc, (ConnectionError, http.client.HTTPException)):
        return f"the connection failed ({type(exc).__name__}: {exc})" if str(exc) else "the connection failed"
    return str(exc) if exc else "no answer"


LOCAL_REFUSED_TRIES = 3          # attempts at an address on this machine that refuses, before the turn says so


def refused_here(exc: BaseException, api_base: Any) -> bool:
    """A connection refused by an address on this machine (localhost, 127.x, ::1): nothing listens there."""
    from urllib.parse import urlparse
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    refused = isinstance(reason, ConnectionRefusedError) or "connection refused" in str(exc).lower() \
        or "errno 61" in str(exc).lower() or "errno 111" in str(exc).lower()
    host = (urlparse(str(api_base or "")).hostname or "").lower()
    return refused and (host in ("localhost", "::1", "0.0.0.0") or host.startswith("127."))


def error_detail(body: str) -> str:
    """The message inside a service's error body: {"error": {"message"}} (OpenAI, Anthropic, most gateways), a list
    of those (Google), {"message"} or {"detail"}; an HTML page by its title; anything else as it came, cut short."""
    text = (body or "").strip()
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, list) and data:
        data = data[0]
    if isinstance(data, dict):
        inner = data.get("error", data)
        if isinstance(inner, str):
            return _innermost(inner)
        if isinstance(inner, dict):
            for key in ("message", "detail", "error_description"):
                if isinstance(inner.get(key), str) and inner[key].strip():
                    return _innermost(inner[key])
        if isinstance(data.get("detail"), str):
            return _innermost(data["detail"])
    title = re.search(r"<title>(.*?)</title>", text, re.I | re.S)
    if title:
        return title.group(1).strip()[:200]
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()
    return text[:400] or "no details"


def _innermost(message: str) -> str:
    """A gateway (LiteLLM, say) puts the service's whole error body inside its own message: "litellm.APIError: …
    {"error": {"message": "You have exceeded your monthly quota"}} … model group failed". The service's message is
    the one that says what is wrong."""
    start = message.find("{")
    if start >= 0:
        try:
            inner, _ = json.JSONDecoder().raw_decode(message[start:])
        except ValueError:
            inner = None
        if isinstance(inner, (dict, list)):
            deeper = error_detail(json.dumps(inner))
            if deeper != "no details" and not deeper.startswith("{"):
                return deeper
    return re.sub(r"\s+", " ", message).strip()[:400]


def retry_delay(attempt: int) -> float:
    return RETRY_DELAY_S * 2 ** min(attempt, 32) * random.uniform(0.9, 1.1)


def connection_failure(exc: BaseException) -> bool:
    cause = getattr(exc, "reason", exc)
    return isinstance(cause, (ConnectionError, socket.gaierror)) or getattr(cause, "errno", None) in (
        errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH)


def network_error(exc: BaseException) -> bool:
    return connection_failure(exc) or isinstance(exc, (
        urllib.error.URLError, TimeoutError, http.client.HTTPException, ssl.SSLError))


class Cancelled(Exception):
    """The person stopped the turn (Agent.cancel from another thread)."""


class SessionBusy(RuntimeError):
    """Another Freehand process is currently running a turn in this session directory."""


class SessionConfigError(ValueError):
    """The saved route cannot safely be used to append to the conversation."""


# ----------------------------------------------------------------------------------------------------------------- #
def plan_signs(cfg: dict[str, Any]) -> bool:
    """Whether the ChatGPT sign-in signs this config's calls. Only OpenAI's own address gets it, and not when the
    config names a key of its own (`--api-key-env`): a gateway or a local server set as api_base must never be sent
    the person's ChatGPT token. auth "chatgpt" asks for it outright."""
    if str(cfg.get("provider") or _providers.RESPONSES) != _providers.RESPONSES:
        return False
    mode = str(cfg.get("auth") or "auto")
    if mode != "auto":
        return mode == "chatgpt"
    default = _providers.get(_providers.RESPONSES)
    if str(cfg.get("api_base") or default.api_base).rstrip("/") != default.api_base.rstrip("/"):
        return False
    env = cfg.get("api_key_env")
    if env and env != default.api_key_env and _providers.api_key(str(env)):
        return False
    return _auth.Store().has_login()


class Agent:
    # Session metadata can retain an older version after an upgrade.
    user_agent = f"freehand/{VERSION}"

    def __init__(self, root: Path = H, *, keepalive_clock: Any = None, subagent_clock: Any = None) -> None:
        self.h = root
        self._run_started: float | None = None
        self.log_dir = root / "log"
        self.state_dir = root / ".state"
        self._last_good = self.state_dir / "transcript.last_good.json"
        self.out_dir = self.log_dir / "outputs"
        local_windows = os.name == "nt" and root.parent.resolve() == _auth.home().resolve() / "sessions"
        if local_windows and not (root / "session.json").is_file():
            raise FileNotFoundError(root)
        for d in (self.log_dir, self.state_dir, self.out_dir):
            d.mkdir(parents=not local_windows, exist_ok=True)
        self.cfg: dict[str, Any] = {**DEFAULT_CONFIG, "file_tools": dict(DEFAULT_CONFIG["file_tools"]),
                                    "checkpoint_tool": dict(_checkpointtool.DEFAULTS),
                                    "todo_tool": dict(_todotool.DEFAULTS),
                                    "bash_jobs": dict(_bash_jobs.DEFAULTS)}
        apply_vanilla(self.cfg)
        self._stored_model: str | None = None
        self._subagent_loaded = False
        self._base_prompt = ""
        self._prompt_prefix = ""
        self.prompt: str = ""
        self.items: list[dict[str, Any]] = []
        self._first_image: dict[str, Any] | None = None
        self.transcript_sha: str = ""
        self.saved_len: int = 0             # number of items in the transcript.json we last wrote
        self.saved_bytes: int = 0           # its size
        self.edited_pending: bool = False   # an edited transcript has not yet been accepted by the API
        self.context_est: int | None = None # the estimated context after an edit, until a request reports usage
        self.notes: list[str] = []          # harness notes queued for the next turn
        self.state_loaded = False           # start() has read the session's transcript and metadata
        self._saved_origins: dict[str, Any] | None = None
        # * A delegated session's directory UUID also identifies its metadata after an interrupted first turn.
        child_id = re.fullmatch(r"[0-9a-f]{32}", root.name) and (root / "session.json").is_file()
        self.meta: dict[str, Any] = {
            "user_origins": {"version": 1, "complete": True, "digests": []},
            "turn": 0, "t0": now(), "status": "running", "finish_summary": None, "model_calls": 0,
            "input_tokens": 0, "cached_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0,
            "cost_usd": 0.0,
            "last_context_tokens": 0, "model_latency_s": 0.0, "throttle_waits": 0, "throttle_wait_s": 0.0,
            "tool_calls": 0, "bash_calls": 0, "patches": 0, "images": 0,
            "restarts": 0, "crashes": 0, "transcript_edits": 0, "config_reloads": 0, "prompt_reloads": 0,
            "src_hash": "", "transcript_sha": "", "version": VERSION, "cost_known": True,
            "subagents_count": 0, "subagents_priced_count": 0, "subagents_unpriced_count": 0,
            "session_id": root.name if child_id else uuid.uuid4().hex, "auth": None,
        }
        self.stream_listener: Callable[[str, dict[str, Any]], Any] | None = None   # sees every streamed event
        self._pending_summaries: list[str] = []
        self._cancel = threading.Event()     # set by cancel() from another thread; checked at every step
        self._cancel_lock = threading.Lock()
        self._journal_lock = threading.Lock()
        self._meta_lock = threading.Lock()
        self._delegations = _subagent_usage.Ledger(self.log_dir / "journal.jsonl")
        # * The provider ID and planned log belong only to the thread executing this tool call.
        self._shell_call = threading.local()
        self._proc: subprocess.Popen | _winprocess.WindowsBashProcess | None = None
        self._proc_job: _bash_jobs._Job | None = None
        self._resp: Any = None                         # the open model response, so cancel() can cut it
        self._network_abort: Callable[[], None] | None = None
        self._foreground = threading.Lock()
        self._foreground_owner: int | None = None
        self._prepared_submit: int | None = None
        self._prepared_retry: dict[str, Any] | None = None
        self._unreported_origins: str | None = None
        self._failed_request = False
        self._session_guard = threading.Lock()
        self._session_refs = 0
        self._session_stack = contextlib.ExitStack()
        self.subagent_jobs = _subagent_jobs.Manager(self, Cancelled, subagent_clock)
        self.bash_jobs = _bash_jobs.Manager(self)
        self._steer: Any = None                        # while a steerable call runs: sends a message into it
        self.tools_gate: Any = None                    # an Event set once the files' snapshot is taken (see ui)
        self.steerable = False                         # set by an interface someone types into (see Responses)
        self._ws_off = False                           # the service refused WebSocket mode: HTTP for the session
        self._inbox: list[tuple[str, list[dict[str, Any]]]] = []  # keep each message paired with its images
        self._inbox_meta: list[dict[str, str]] = []
        self._inbox_lock = threading.Lock()
        self.trace = _trace.Trace(_trace.trace_dir(root))   # what each call sent and got back; out of the model's view
        self._req: int | None = None                    # the request being sent in this attempt (trace number)
        self._summary = ""                              # the reasoning summary part being streamed
        self._compacting = False
        self._overload_waits: list[float] | None = None
        self._summary_request: Any = None
        self.request_ends: list[int] = []               # message counts of the last requests (Claude cache points)
        self.observer: Callable[[str, dict[str, Any]], Any] | None = None   # a display: model calls, tools, edits, logs
        self.pre_bash_hook: Callable[[str], str | None] | None = None
        self.post_bash_hook: Callable[[str, int, float], Any] | None = None
        self.log_to_stderr = True
        self.login_hint = "`freehand login`"          # how the person signs in again where they are (ui: /login)
        try:
            self.user = getpass.getuser()
        except Exception:  # noqa: BLE001
            self.user = "the current user"
        self.provider: Any = _providers.get(None)
        self.keepalive = _keepalive.Manager(self.log_dir / "journal.jsonl", self.journal,
                                            lambda: self.observe("keepalive"), clock=keepalive_clock)
        self.keepalive_idle = False
        self._keepalive_in_turn = False
        self._keepalive_wire: tuple[dict[str, Any], str, dict[str, str]] | None = None
        self._keepalive_policy: _keepalive.Policy | None = None
        self._keepalive_reply: tuple[int, float, str | None, str] | None = None

    @property
    def command_shell(self) -> str:
        return self.cfg.get("command_shell", "bash") if os.name == "nt" else "bash"

    @property
    def command_tool(self) -> str:
        return "powershell" if self.command_shell in _winshell.POWERSHELLS else self.command_shell

    @property
    def tools(self) -> list[dict[str, Any]]:
        if _subagent.tools_disabled():
            return []
        background = self.cfg["bash_jobs"]["enabled"]
        specs = tool_specs(self.user, self.command_shell, background_capable=background)
        if background:
            specs.append(_bash_jobs.tool_spec())
        if _subagent.available(self):
            specs.append(_subagent.tool_spec(self))
            specs.append(_subagent.jobs_spec())
        if self.cfg["file_tools"]["enabled"]:
            specs.extend(_filetools.tool_specs())
        if self.cfg["checkpoint_tool"]["enabled"]:
            specs.append(_checkpointtool.tool_spec())
        if self.todo_enabled:
            specs.append(_todotool.tool_spec())
        return specs

    @property
    def todo_enabled(self) -> bool:
        return self.cfg["todo_tool"]["enabled"] and not _subagent.tools_disabled() and not _shellenv.vanilla_enabled()

    def todo_state(self, *, committed: list[dict[str, str]] | None = None) -> dict[str, Any]:
        """The saved plan can change between leases, independently of the transcript."""
        if not self.todo_enabled:
            committed = []
        elif committed is None:
            try:
                committed = _todotool.read(self.h)
            except ValueError:
                return {"todos": [], "todos_error": True, "todos_preserved": False}
        return {"todos": committed, "todos_error": False,
                "todos_preserved": bool(committed and self.meta.get("todos_preserved"))}

    # ---- files -------------------------------------------------------------------------------------------------- #
    def log(self, msg: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        with open(self.log_dir / "harness.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")
        if self.log_to_stderr:
            print(line, file=sys.stderr, flush=True)
        self.observe("log", message=msg)

    def observe(self, kind: str, **data: Any) -> None:
        if self.observer:
            try:
                self.observer(kind, data)
            except Exception:  # noqa: BLE001  (a display problem must never stop the agent)
                pass

    # ---- control from another thread (interactive UI) ------------------------------------------------------------ #
    def reset_cancel(self) -> None:
        with self._cancel_lock:
            self._cancel.clear()

    def _set_abort(self, fn: Callable[[], None] | None) -> None:
        with self._cancel_lock:
            self._network_abort = fn
            cancelled = self._cancel.is_set()
        if fn is not None and cancelled:
            self._notify_abort(fn)

    @staticmethod
    def _notify_abort(fn: Callable[[], None]) -> None:
        try:
            fn()
        except Exception:  # noqa: BLE001
            pass

    def cancel(self, *, wait: bool = True) -> None:
        """Stop the running turn: cut the model response, kill the running command; submit() raises Cancelled."""
        with self._cancel_lock:
            self._cancel.set()
            proc, resp, network_abort = self._proc, self._resp, self._network_abort
            job = self._proc_job
        self.subagent_jobs.stop()
        self.bash_jobs.stop()
        self.keepalive.invalidate()
        if proc is not None:
            try:
                if job is None:
                    self._stop_bash(proc)
                else:
                    # * Handoff can run while stop requests propagate. Only the monitor may signal after transfer.
                    with self._cancel_lock:
                        if self._proc is proc and proc.returncode is None:
                            self.bash_jobs.stop_foreground(proc, job)
            except (ProcessLookupError, PermissionError):
                pass
        if network_abort is not None:
            self._notify_abort(network_abort)
        elif resp is not None:
            try:
                resp.fp.raw._sock.shutdown(socket.SHUT_RDWR)   # unblocks a read that is waiting on the network
            except Exception:  # noqa: BLE001
                try:
                    resp.close()
                except Exception:  # noqa: BLE001
                    pass
        if wait:
            self.drain_background_jobs()

    def has_background_jobs(self) -> bool:
        return self.subagent_jobs.active() or self.bash_jobs.active()

    def drain_background_jobs(self, *, cancel: bool = False) -> None:
        if cancel:
            self.bash_jobs.stop()
        self.drain_subagents(cancel=cancel)
        self.bash_jobs.drain(cancel=cancel)

    def drain_subagents(self, *, cancel: bool = False) -> None:
        """Wait outside UI locks until every background child has reaped and published its result."""
        self.subagent_jobs.drain(cancel=cancel)

    def subagent_activity(self, path: Path) -> Any:
        """Mark an interval in which a parent command or edit can affect a concurrent audit."""
        return self.subagent_jobs.workspace.parent(path)

    def _check_cancel(self) -> None:
        if self._cancel.is_set():
            raise Cancelled()

    def _sleep(self, seconds: float) -> None:
        if self._cancel.wait(seconds):
            raise Cancelled()

    def queue_message(self, text: str, images: list[dict[str, Any]] | None = None, *,
                      meta: dict[str, str] | None = None) -> None:
        """Keep a whole message for the next call. Only text-only messages use the live steering transport."""
        self.keepalive.invalidate()
        origin = message_origin(meta.get("display"), meta.get("source")) if meta else {}
        with self._inbox_lock:
            self._inbox.append((text, list(images or [])))
            self._inbox_meta.append(origin)
            # Do not let a later text steer overtake an image waiting for the next call.
            steer = self._steer if not any(parts for _, parts in self._inbox) else None
        if steer is not None:
            steer(text)

    def _human_message(self, text: str, images: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Register only at delivery. A pending edit's rollback must keep subsequent human input too."""
        item = self.provider.user([{"type": "input_text", "text": text}, *(images or [])])
        digest = user_digest(item, self.provider.name)
        if self.edited_pending:
            self._snapshot_origins()
        rollback = self._pending_rollback()
        if rollback is not None:
            rollback["items"].append(item)
            write_json(self._last_good, rollback)
            if "rollback_user_origins" in self.meta:
                self.meta["rollback_user_origins"]["digests"].append(digest)
        self.meta["user_origins"]["digests"].append(digest)
        return item

    def steered(self, texts: list[str]) -> list[dict[str, Any]]:
        """Messages the running response took in mid-turn: out of the inbox, into the journal where they went in."""
        delivered = []
        with self._inbox_lock:
            for text in texts:
                try:
                    index = self._inbox.index((text, []))
                except ValueError:
                    delivered.append((text, {}))
                else:
                    del self._inbox[index]
                    delivered.append((text, self._inbox_meta.pop(index)))
        items = []
        for text, meta in delivered:
            items.append(self._human_message(text))
            self.journal("user", text=text, queued=True, steered=True, **meta)
            self.observe("delivered", text=text, steered=True)
        return items

    def _snapshot_origins(self) -> None:
        """Keep the accepted registry independent of all subsequent draft mutations."""
        self.meta.setdefault("rollback_user_origins", copy.deepcopy(self.meta["user_origins"]))

    def _strip_images(self) -> int:
        """Rekey only occurrences that actually lost a rejected attachment."""
        provider = self.provider.name
        # * Anthropic.sendable can return copies. Only the original messages reflect in-place image removal.
        items = [item for item in self.items if isinstance(item, dict)]
        users = [(item, user_digest(item, provider)) for item in items
                 if item.get("role") == "user" and _sendable_items([item], provider)]
        removed = self.provider.strip_images(items)
        if removed:
            if self.edited_pending:
                self._snapshot_origins()
            changes: dict[str, list[str]] = {}
            for item, old in users:
                new = user_digest(item, provider)
                if old != new:
                    changes.setdefault(old, []).append(new)
            registry = self.meta["user_origins"]
            registry["digests"] = [changes[d].pop() if changes.get(d) else d for d in registry["digests"]]
        return removed

    def unqueue(self, text: str) -> bool:
        """Take back the latest matching message, unless the live transport may already have it."""
        with self._inbox_lock:
            for i in range(len(self._inbox) - 1, -1, -1):
                queued, images = self._inbox[i]
                if queued == text:
                    if self._steer is not None and not images:
                        return False
                    del self._inbox[i]
                    del self._inbox_meta[i]
                    return True
            return False

    def take_pending(self, limit: int | None = None) -> list[tuple[str, list[dict[str, Any]]]]:
        """Take queued messages with their image parts, in delivery order."""
        return [(text, images) for text, images, _ in self.take_pending_with_meta(limit)]

    def take_pending_with_meta(
        self, limit: int | None = None,
    ) -> list[tuple[str, list[dict[str, Any]], dict[str, str]]]:
        """Take each message together with its own origin, even for identical expanded text."""
        with self._inbox_lock:
            taken = [(text, images, self._inbox_meta[i]) for i, (text, images) in enumerate(self._inbox[:limit])]
            del self._inbox[:limit]
            del self._inbox_meta[:limit]
            return taken

    def take_inbox(self) -> list[str]:
        """The terminal interface's text-only inbox."""
        return [text for text, _ in self.take_pending()]

    def _on_stream(self, kind: str, data: dict[str, Any]) -> None:
        self._check_cancel()
        if self._compacting:
            return
        if kind == "response.reasoning_summary_text.delta":
            self._summary += str(data.get("delta") or "")
        elif kind == "response.reasoning_summary_part.done" and self._summary:
            self.trace.note(self._req, "summary", text=self._summary)
            # A failed attempt's thoughts must not reappear after reloading the conversation.
            self._pending_summaries.append(self._summary[:20000])
            self._summary = ""
        if self.stream_listener:
            self.stream_listener(kind, data)
        self.observe("stream", event=kind, data=data)

    def journal(self, kind: str, **fields: Any) -> int:
        with self._journal_lock:
            rec = {"ts": round(now(), 3), "turn": self.meta["turn"], "kind": kind, **fields}
            with open(self.log_dir / "journal.jsonl", "a", encoding="utf-8") as f:
                offset = f.tell()
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if kind == "subagent_job" and fields.get("state") == "terminal":
            try:
                self.subagent_totals(persist=True)
            except (OSError, ValueError, RecursionError) as exc:
                # * The terminal offset remains valid for pending delivery even if the snapshot write failed.
                self.log(f"cannot save subagent usage: {type(exc).__name__}")
        return offset

    def load_config(self) -> None:
        p = self.h / "config.json"
        try:
            try:
                raw = p.read_bytes()
            except FileNotFoundError:
                if not _shellenv.vanilla_enabled():
                    write_json(p, DEFAULT_CONFIG)
                data = copy.deepcopy(DEFAULT_CONFIG)
            else:
                data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("config.json must be a JSON object")
            _compaction.validate(data.get("compaction"))
            if data.get("command_shell", "bash") not in ("bash", *_winshell.WINDOWS_COMMAND_SHELLS):
                raise ValueError("unknown command_shell")
            if "progress_updates" in data and type(data["progress_updates"]) is not bool:
                raise ValueError("progress_updates must be true or false")
        except (OSError, UnicodeError, RecursionError):
            self.notes.append("[harness] config.json could not be read; the previous settings stay in effect.")
            return
        except ValueError as exc:
            self.notes.append(f"[harness] config.json is not valid JSON ({exc}); the previous settings stay in effect.")
            return
        try:
            local = _subagent.merge_config(data.get("subagent"))
        except ValueError:
            self._subagent_config_note("session")
            return
        effective = self._effective_subagent(data, local)
        self.cfg = {**DEFAULT_CONFIG, **data, "subagent": effective, "api_key_env": data.get("api_key_env"),
                    "file_tools": self._optional_settings(data, "file_tools", _filetools.settings),
                    "checkpoint_tool": self._optional_settings(data, "checkpoint_tool", _checkpointtool.settings),
                    "todo_tool": self._optional_settings(data, "todo_tool", _todotool.settings),
                    "bash_jobs": self._optional_settings(data, "bash_jobs", _bash_jobs.settings)}
        self._stored_model = self.cfg["model"]
        self._subagent_loaded = True

    def _optional_settings(self, session: dict[str, Any], name: str,
                           validate: Callable[[Any], dict[str, bool]]) -> dict[str, bool]:
        if _shellenv.vanilla_enabled():
            return dict(VANILLA_TOOLS[name])
        try:
            source = session
            if name not in session:
                home = _auth.home()
                if self.h.parent.resolve() == (home / "sessions").resolve() and (self.h / "session.json").is_file():
                    source = read_json(home / "config.json", {})
                    if not isinstance(source, dict):
                        raise ValueError("config.json must be a JSON object")
            return validate(source.get(name, {}))
        except (OSError, ValueError, RecursionError):
            self.notes.append(f"[harness] Invalid or unreadable {name} settings. Previous settings stay in effect.")
            return self.cfg[name]

    def _effective_subagent(self, session: dict[str, Any], local: dict[str, Any]) -> dict[str, Any]:
        try:
            resolved = self._resolve_subagent(session, local)
        except (OSError, ValueError, RecursionError):
            self._subagent_config_note("home")
            resolved = self.cfg["subagent"] if self._subagent_loaded else local
        if _shellenv.vanilla_enabled():
            return {**resolved, "auto_background": False}
        return resolved

    def _resolve_subagent(self, session: dict[str, Any], local: dict[str, Any]) -> dict[str, Any]:
        source = session.get("subagent_source")
        raw = session.get("subagent")
        if source == "session" or ("subagent" in session and (source == "settings" or raw is None)):
            return local
        home = _auth.home()
        if self.h.parent.resolve() != (home / "sessions").resolve() or not (self.h / "session.json").is_file():
            return local
        settings = read_json(home / "config.json", {})
        if not isinstance(settings, dict):
            raise ValueError("config.json must be a JSON object")
        if isinstance(raw, dict):
            # * Only matching stored objects establish that a legacy section was copied from home settings.
            snapshot = settings.get(_subagent.LEGACY_SNAPSHOT)
            if not isinstance(snapshot, str) or snapshot != _subagent.snapshot_digest(raw):
                return local
        return _subagent.merge_config(settings.get("subagent"))

    def _subagent_config_note(self, source: str) -> None:
        self.notes.append(f"[harness] Subagent settings in the {source} config.json could not be read or validated. "
                          "The previous settings stay in effect.")

    def refresh_bash_jobs(self) -> None:
        """Pick up another client's settings without changing tool availability during a local turn."""
        if self._foreground_owner is None:
            self._refresh_optional_tools(only="bash_jobs")

    def refresh_todo_tool(self) -> None:
        if self._foreground_owner is None:
            self._refresh_optional_tools(only="todo_tool")

    def _refresh_optional_tools(self, *, only: str | None = None) -> None:
        try:
            data = read_json(self.h / "config.json", DEFAULT_CONFIG if _shellenv.vanilla_enabled() else None)
            if not isinstance(data, dict):
                raise ValueError("config.json must be a JSON object")
            for name, validate in (("file_tools", _filetools.settings), ("bash_jobs", _bash_jobs.settings),
                                   ("checkpoint_tool", _checkpointtool.settings), ("todo_tool", _todotool.settings)):
                if only is not None and name != only:
                    continue
                effective_settings = self._optional_settings(data, name, validate)
                if effective_settings != self.cfg[name]:
                    self.cfg[name] = effective_settings
                    if name == "todo_tool":
                        # * External history already carries the plan in its snapshot.
                        self._refresh_todo_prompt(publish=only is None)
                    else:
                        self._apply_prompt_notes()
            if only is not None:
                return
            local = _subagent.merge_config(data.get("subagent"))
        except (OSError, ValueError, RecursionError):
            self._subagent_config_note("session")
            return
        effective = self._effective_subagent(data, local)
        if effective != self.cfg["subagent"]:
            was_available = _subagent.available(self)
            self.cfg["subagent"] = effective
            if was_available != _subagent.available(self):
                self._apply_prompt_notes()

    def load_prompt(self) -> None:
        p = self.h / "prompt.md"
        try:
            raw = p.read_bytes()
        except FileNotFoundError:
            raw = b"You are a coding agent.\n"
            p.write_bytes(raw)
        # The prompt names the transcript by its real path, wherever this session lives, and an image in the words of
        # the API whose format transcript.json is in.
        self._base_prompt = (raw.decode("utf-8").replace("{transcript_path}", str(self.h / "transcript.json"))
                             .replace("{image_part}", self.provider.image_part))
        self._apply_prompt_notes()

    def _apply_prompt_notes(self) -> None:
        self.prompt = self._base_prompt
        disabled = _subagent.tools_disabled()
        tools = "Tools are disabled for this process." if disabled else f"Tools: {self.command_tool}, view_image."
        self.prompt = self.prompt.replace("Tools: bash, view_image.", tools, 1).replace("Tool: bash.", tools, 1)
        if disabled:
            self.prompt = self.prompt.replace("Using view_image or adding", "Adding")
            self.prompt = "".join(line for line in self.prompt.splitlines(keepends=True)
                                  if not line.startswith("Use view_image("))
        if _subagent.available(self):
            self.prompt += _subagent.PROMPT_NOTE
        if not disabled and self.cfg["file_tools"]["enabled"]:
            self.prompt += _filetools.PROMPT_NOTE
        if not disabled and self.cfg["bash_jobs"]["enabled"]:
            self.prompt += _bash_jobs.prompt_note(self.cfg["bash_jobs"]["auto_background"])
        if not disabled and self.cfg["checkpoint_tool"]["enabled"]:
            self.prompt += _checkpointtool.PROMPT_NOTE
        if self.cfg.get("progress_updates") is True:
            self.prompt += _progress.PROMPT
        self._prompt_prefix = self.prompt
        self._refresh_todo_prompt()

    def _refresh_todo_prompt(self, *, committed: list[dict[str, str]] | None = None, publish: bool = False) -> None:
        state = self.todo_state(committed=committed)
        note = _todotool.prompt_note(state["todos"], preserved=state["todos_preserved"])
        prompt = self._prompt_prefix + note
        if prompt != self.prompt:
            # * Claude's previous cache breakpoints refer to a different system prefix.
            self.request_ends = []
            self.prompt = prompt
        if publish:
            self.observe("todos", **state)

    def _sync_route(self, meta: dict[str, Any]) -> None:
        """Follow a previous lease holder's conversion, including one already seen by a history watcher."""
        try:
            disk = read_json(self.h / "config.json", None)
        except (OSError, ValueError, RecursionError):
            disk = None
        current = self.provider.name
        provider = (disk.get("provider") or _providers.RESPONSES) if isinstance(disk, dict) else None
        model = disk.get("model", DEFAULT_CONFIG["model"]) if isinstance(disk, dict) else None
        if (not isinstance(provider, str) or provider not in _providers.PROVIDERS
                or not isinstance(model, str) or not model.strip()):
            # * Ordinary config errors keep the previous settings unless another writer changed the item format.
            if meta.get("transcript_provider", current) != current:
                raise SessionConfigError("Cannot load the saved API settings for this session.")
            return
        if meta.get("transcript_provider", provider) != provider:
            raise SessionConfigError("The saved API and transcript format disagree. Check the session settings.")
        # * A CLI model override applies to this process until the stored selection actually changes.
        if provider == current and model == self._stored_model:
            return
        saved = meta.get("transcript_sha")
        if provider != current and (self.items or saved):
            # * A configuration edit alone cannot establish that existing items were converted.
            if (not saved or saved == self.transcript_sha and "transcript_provider" not in meta
                    or sha((self.h / "transcript.json").read_bytes()) != saved):
                raise SessionConfigError("Cannot verify the converted conversation. Review it before continuing.")
        replacement = _providers.get(provider) if provider != current else None
        self.keepalive.invalidate()
        self.load_config()
        if (self.cfg.get("provider") or _providers.RESPONSES) != provider:
            raise SessionConfigError("Could not load the saved model settings. Check the session configuration.")
        if replacement is not None:
            if hasattr(self.provider, "close"):
                self.provider.close()
            self.provider = replacement
            self.request_ends = []
        self.load_prompt()

    @contextlib.contextmanager
    def configuring(self) -> Iterator[None]:
        """Keep route selection, transcript conversion and the configuration write under one lease."""
        with self._session_lock():
            self.sync()
            previous = self.cfg["model"]
            yield
            if self.cfg["model"] != previous:
                self._stored_model = self.cfg["model"]

    def switch_api(self, model: str, provider: str, **settings: Any) -> None:
        with self.configuring():
            self._switch_api_locked(model, provider, **settings)
            path = self.h / "config.json"
            write_json(path, {**read_json(path, {}), "model": model, "provider": provider, **settings})

    def _switch_api_locked(self, model: str, provider: str, **settings: Any) -> None:
        """Interactive, between turns: move the session to another API (a /model pick of a model that another API
        serves, e.g. Claude after GPT through one gateway). transcript.json is converted to that API's format, earlier
        reasoning is left out (it only verifies for the model that wrote it), and the model is told."""
        if self._foreground_owner != threading.get_ident():
            raise SessionBusy("API conversion requires the session lease")
        self.keepalive.invalidate()
        self.load_transcript_if_edited(when="between turns")
        self.bash_jobs.confirm_before_conversion()
        old = self.provider.name
        items = _providers.convert(self.items, old, provider)
        if items is None:
            raise ValueError(f"a session cannot move from {old} to {provider}; start a new one with /new")
        # * Switching formats cannot validate an edit. Keep the rollback transcript in the same format as the draft.
        rollback = self._pending_rollback()
        if rollback is not None:
            rollback["items"] = _providers.convert(rollback["items"], old, provider)
        before, previous = len(self.items), self.cfg.get("model")
        self.items = items
        self.cfg.update(model=model, provider=provider, **settings)
        if hasattr(self.provider, "close"):
            self.provider.close()
        self.provider = _providers.get(provider)
        self.load_prompt()                               # the image note names the new format
        self.request_ends = []
        if before:
            self.notes.append(f"[harness] the person switched the model from {previous} to {model}. "
                              f"{self.h / 'transcript.json'} was converted to the "
                              f"{_providers.FORMAT_NAMES.get(provider, provider)} API format; earlier reasoning could "
                              f"not be carried over.")
            self.journal("api_switch", model=model, before=old, after=provider, items_before=before,
                         items_after=len(items))
        if before or self.edited_pending or "transcript_provider" in self.meta:
            if rollback is not None:
                write_json(self._last_good, rollback)
            # * A failed configuration write must leave an identifiable format for the next owner.
            self.meta["transcript_provider"] = provider
            self.save_transcript()
            self.save_meta()

    def append_note(self, text: str) -> None:
        """A harness note to the model: a developer message, on Claude a mid-conversation system message where the
        model takes one (else user text), on Chat Completions user text."""
        self.provider.add_note(self, text)

    def _pending_rollback(self) -> dict[str, Any] | None:
        return read_json(self._last_good, None) if self.edited_pending else None

    def save_job_note(self, text: str) -> None:
        """Persist a background delivery in both possible histories before acknowledging the jobs."""
        self.append_note(text)
        self.save_transcript()
        # * An unvalidated edit can outlive the turn and process. Only the generated note belongs in both histories.
        rollback = self._pending_rollback()
        if rollback is not None:
            self.save_job_rollback(rollback, [text])

    def save_job_rollback(self, rollback: dict[str, Any], notes: list[str]) -> None:
        """Append provider-native notices without adding unpaired tool outputs to the rollback transcript."""
        context = SimpleNamespace(cfg=self.cfg, items=rollback["items"])
        for text in notes:
            self.provider.add_note(context, text)
        write_json(self._last_good, rollback)

    def flush_notes(self) -> None:
        if self.notes:
            self.append_note("\n".join(self.notes))
            self.notes = []

    @contextlib.contextmanager
    def _with_edit_report(self, *, retry: bool = False) -> Iterator[None]:
        """Only commit the report after a main request succeeds. Overflow retries may summarize again."""
        # * A cold load schedules a fresh origin check even if the failed request already followed a report.
        # * Defer only that empty check for the identical registry. It remains due on the next ordinary request.
        origins = sha(json.dumps(self.meta["user_origins"], sort_keys=True).encode())
        deferred = (retry and self._prepared_retry is not None and self.meta.get("pending_edit_report") == []
                    and self._prepared_retry.get("unreported_origins") == origins)
        self._unreported_origins = None
        if "pending_edit_report" not in self.meta or deferred:
            self._unreported_origins = origins
            yield
            return
        original = self.items
        # * Anthropic can merge a note into the final system message in place.
        self.items = original.copy()
        if self.items:
            self.items[-1] = dict(self.items[-1])
        try:
            self._deliver_edit_report(self.meta["pending_edit_report"])
            yield
        except BaseException:
            self.items = original
            raise
        self.meta.pop("pending_edit_report", None)

    def _deliver_edit_report(self, reports: list[dict[str, Any]]) -> None:
        """Check the final main request after summaries, provider switches and further edits."""
        lines = []
        images = {}
        if any(report["images"] for report in reports):
            for key, _, state in _images(self.items, self.provider.name):
                fingerprint = sha(key.encode("utf-8", "surrogatepass"))
                images.setdefault(fingerprint, []).append(state)
        for report in reports:
            lines.extend(report["lines"])
            added = []
            for key, info in zip(report["keys"], report["images"]):
                state = images[key].pop() if images.get(key) else "excluded"
                added.append({**info, "status": state})
            lines.extend(_image_report(added, report["total"]))
        status, _ = _origin_status(self.meta["user_origins"], self.items, self.provider.name)
        lines.append(status if lines else "[harness] " + status)
        self.append_note("\n".join(lines))

    def repair_tool_pairs(self) -> int:
        """Give tool calls left without a result (a crash mid-turn) an error result, so the next request is valid."""
        added = self.provider.pair_calls(self.items, NO_RESULT)
        if added:
            self.notes.append(f"[harness] {added} tool call(s) had no result because the agent process stopped "
                              "before they returned; each got an error result. Re-run them if still needed.")
            self.journal("tool_result_repair", added=added)
            self.save_transcript()
            self.save_meta()
        return added

    # ---- classifier refusals ------------------------------------------------------------------------------------- #
    def handle_refusal(self, resp: dict[str, Any]) -> str | None:
        """A response that a safety classifier stopped ends the turn: none of it is
        kept in the transcript or run, and the request is not retried or sent to another model. Returns what the
        person is told, or None when the response is not a refusal."""
        details = resp.get("refusal")
        output = resp.get("output")
        if details is None and isinstance(output, list):
            for item in output:
                if item.get("type") == "message" and any(
                        part.get("type") == "refusal" for part in item.get("content") or []):
                    details = {"type": "refusal"}
                    break
        if details is None:
            return None
        category = details.get("category") if isinstance(details, dict) else None
        self.journal("refusal", details=details, discarded_blocks=len(resp.get("output") or []))
        self.trace.note(self._req, "refusal", category=category, discarded_blocks=len(resp.get("output") or []))
        self.log(f"classifier refusal [{category or 'unknown'}] on {self.cfg['model']}: stopped")
        return ("the model's safety classifier declined this turn" + (f" ({category})" if category else "")
                + "; nothing from that response was kept or run")

    def save_transcript(self, good: bool = True, *, checkpoint: bool = False) -> None:
        # * A checkpoint draft has a shorter prefix, so only the original history can merge a competing edit.
        if self.bash_jobs.staged and not good and not checkpoint:
            self.load_transcript_if_edited(when="mid-turn")
        self.meta["transcript_edit_pending"] = self.edited_pending
        with self.bash_jobs.saving():
            raw = write_json(self.h / "transcript.json", {"items": self.items},
                             expected_sha=self.transcript_sha if checkpoint else None)
            self.saved_bytes = len(raw)
            self.transcript_sha = sha(raw)
            self.saved_len = len(self.items)
            self.meta["transcript_sha"] = self.transcript_sha
            self.meta.pop("model_retry", None)
            # * An edited transcript becomes "last good" only once the API has accepted it. A crashed turn never does.
            if good and not self.edited_pending:
                shutil.copyfile(self.h / "transcript.json", self._last_good)

    def _transcript_provider(self) -> str:
        """Cold resume reads the transcript before startup selects the configured adapter."""
        if "transcript_provider" in self.meta:
            return self.meta["transcript_provider"]
        if not self.state_loaded:
            try:
                cfg = read_json(self.h / "config.json", {})
            except (OSError, ValueError, RecursionError):
                cfg = {}
            if isinstance(cfg, dict):
                return cfg.get("provider") or self.provider.name
        return self.provider.name

    def _history_size(self, items: list[dict[str, Any]], provider: str) -> tuple[int, int]:
        if provider == _providers.CHAT:
            # * Cold resume adopts disk edits before loading the session adapter and its reasoning policy.
            cfg = self.cfg if self.state_loaded else {**DEFAULT_CONFIG, **read_json(self.h / "config.json", {})}
            items = _providers.Chat().history(cfg, items)
        elif provider == _providers.RESPONSES:
            items = [{k: v for k, v in it.items() if k != "id"}
                     if it.get("type") in _providers.Responses.UNSENT_ID and "id" in it else it for it in items]
        return text_size(items, provider)

    def _edit_sizes(self, items: list[dict[str, Any]], provider: str, *, pending: bool) -> dict[str, Any]:
        fields: dict[str, Any] = {"edit_pending_before": pending}
        try:
            fields["history_tokens_after_est"] = _unscaled_tokens(self._history_size(items, provider))
        except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError, OverflowError):
            # * Optional journal diagnostics must not prevent adoption of a manual edit.
            pass
        if not pending:
            return fields
        try:
            rollback = self._pending_rollback()
            if isinstance(rollback, dict) and items == rollback.get("items"):
                fields["restored_last_good"] = True
        except (OSError, ValueError, RecursionError):
            # * The size remains usable even if the rollback snapshot is unavailable.
            pass
        return fields

    def load_transcript_if_edited(self, when: str = "before the call", *, baseline: str = "") -> bool:
        """Adopt an edited transcript.json. Items appended since the file was written (this turn's model output and tool
        results, when the edit happened mid-turn through bash) are kept after the edited items."""
        p = self.h / "transcript.json"
        try:
            raw = p.read_bytes()
        except FileNotFoundError:
            return False
        if sha(raw) == self.transcript_sha:
            return False
        self.keepalive.invalidate()
        tail = self.items[self.saved_len:]
        try:
            data = json.loads(raw.decode("utf-8"))
            items = data["items"] if isinstance(data, dict) else data
            if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
                raise ValueError("expected {\"items\": [ {...}, ... ]}")
        except Exception as exc:  # noqa: BLE001
            self.notes.append(f"[harness] transcript.json was edited but could not be loaded ({exc}); "
                              "the previous transcript is used.")
            self.transcript_sha = sha(raw)
            return False
        before = self.saved_len
        old = self.items[:before]
        pending = self.edited_pending
        previous_sha = self.transcript_sha
        self.trace.edit(self.meta["turn"], when, old, items)
        self.items = items + tail
        self.transcript_sha = sha(raw)
        self._snapshot_origins()
        self.edited_pending = True
        self.meta["transcript_edits"] += 1
        self.saved_len = len(items)
        # tokens: the context before the edit (the last request's real input, or the previous edit's estimate when
        # two edits come before the next request), and an estimate of the edited context until the next request
        t0 = self.context_est or int(self.meta.get("last_context_tokens") or 0)
        provider = self._transcript_provider()
        size_before, size_after = text_size(old, provider), text_size(items, provider)
        t1, i0, i1 = estimate_from_sizes(t0, size_before, size_after)
        if t1 is None:
            t1 = _unscaled_tokens(size_after)
        self.context_est = t1
        _, fields = _origin_status(self.meta["user_origins"], self.items, provider)
        added, keys = _added_images(old, items, provider)
        lines = [f"[harness] loaded your edited transcript.json ({baseline}items {before} -> {len(items)}, "
                 f"images {i0} -> {i1}, estimated ~{t1:,} input tokens for edited history)."]
        if tail:
            lines.append(f"Appended {len(tail)} unsaved items after edited history, excluded from the estimate.")
        self.meta.setdefault("pending_edit_report", []).append({
            "lines": lines, "images": added[:4], "keys": keys[:4], "total": len(added),
        })
        # the model viewing images (adding them, as the prompt says to) rather than editing what it has seen
        viewed = viewed_images(old, items) if when != "between turns" else None
        sizes = self._edit_sizes(items, provider, pending=pending)
        if not baseline and old == items:
            sizes["history_unchanged"] = True
        elif baseline and pending and not sizes.get("restored_last_good"):
            # * On cold resume, only the saved digest identifies the draft including any partial response.
            try:
                if sha(_json_bytes({"items": items})) == previous_sha:
                    sizes["history_unchanged"] = True
            except (ValueError, TypeError, RecursionError, OverflowError):
                # * Keep the size estimate when the draft bytes cannot be reconstructed.
                pass
        self.journal("transcript_edit", when=when, items_before=before, items_after=len(items), tail=len(tail),
                     chars_before=size_before[0], chars_after=size_after[0],
                     bytes_before=self.saved_bytes, bytes_after=len(raw), tokens_before=t0 or None, tokens_after_est=t1,
                     images_before=i0, images_after=i1, viewed=viewed, added_images=added, **fields, **sizes)
        self.observe("transcript_edit", when=when, before=before, after=len(items), bytes_before=self.saved_bytes,
                     bytes_after=len(raw), tokens_before=t0 or None, tokens_after_est=t1, images_before=i0,
                     images_after=i1, viewed=viewed, added_images=added, tail=len(tail), **fields)
        self.saved_bytes = len(raw)
        return True

    def sync(self) -> bool:
        """Between turns: take up what another Freehand process did with this session since this one last saved it
        (the terminal and the browser both open on it). That process saved its transcript and, with it, its hash in
        meta.json; a person's edit of transcript.json leaves meta.json as it was, and is taken up as an edit."""
        try:
            changed = self._sync_state()
            # * A history reader may already hold the lease when it adopts another client's turn.
            if changed and self._foreground_owner in (None, threading.get_ident()):
                self._refresh_optional_tools(only="todo_tool")
            self.subagent_totals()
            if not self.cfg["bash_jobs"]["enabled"] and self.bash_jobs.pending.path.exists():
                self.refresh_bash_jobs()
            # * A command can finish or be collected without a change to the transcript.
            self._restore_bash_jobs()
            return changed
        except SessionConfigError:
            raise
        except (OSError, ValueError, RecursionError) as exc:
            raise SessionConfigError("Cannot read the saved conversation. Check the session files.") from exc

    def _restore_bash_jobs(self) -> None:
        if self.cfg["bash_jobs"]["enabled"] and not _subagent.tools_disabled():
            self.bash_jobs.restore()

    def _saved_session_id(self, meta: Any) -> str:
        # * Clients can open a new session with different provisional UUIDs before the first writer saves one.
        session_id = meta.get("session_id") if isinstance(meta, dict) else None
        return session_id if isinstance(session_id, str) and session_id.strip() else self.meta["session_id"]

    def _sync_state(self) -> bool:
        disk = read_json(self.state_dir / "meta.json", None)
        if isinstance(disk, dict) and "todos_preserved" in disk:
            # * A files-only rewind keeps the same transcript hash.
            self.meta["todos_preserved"] = disk["todos_preserved"] is True
        if (self._foreground_owner != threading.get_ident() and isinstance(disk, dict)
                and disk.get("transcript_provider", self.provider.name) != self.provider.name):
            # * A history watcher can observe the conversion before its configuration write completes.
            try:
                with self._session_lock():
                    return self._sync_state()
            except SessionBusy:
                return False
        if self._foreground_owner == threading.get_ident():
            self.meta["session_id"] = self._saved_session_id(disk)
            self._sync_route(disk if isinstance(disk, dict) else {})
            if isinstance(disk, dict) and "transcript_provider" in disk:
                self.meta["transcript_provider"] = disk["transcript_provider"]
        theirs = disk.get("transcript_sha") if isinstance(disk, dict) else None
        foreground = self._foreground_owner == threading.get_ident()
        changed_origins = foreground and theirs and disk.get("user_origins") != self._saved_origins
        # * A retry can fail again without changing a single transcript item.
        changed_retry = theirs and disk.get("model_retry") != self.meta.get("model_retry")
        if not theirs or (theirs == self.transcript_sha and not changed_origins and not changed_retry):
            return False
        try:
            if sha((self.h / "transcript.json").read_bytes()) != theirs:
                # * Only the lease holder can adopt another client's snapshot and then apply a manual edit.
                if not foreground or (theirs == self.meta.get("transcript_sha") and not changed_origins):
                    return False
        except FileNotFoundError:
            return False
        self.keepalive.invalidate()
        self.load_state()
        return True

    def subagent_totals(self, *, persist: bool = False) -> dict[str, Any]:
        with self._meta_lock:
            totals = self._delegations.snapshot()
            self.meta.update(totals)
            if persist:
                # * The foreground may be midway through a turn. Patch only the last committed root snapshot.
                path = self.state_dir / "meta.json"
                disk = read_json(path, None)
                write_json(path, {**(disk if isinstance(disk, dict) else self.meta), **totals})
                if not isinstance(disk, dict):
                    self._saved_origins = copy.deepcopy(self.meta["user_origins"])
            return totals

    def save_meta(self) -> None:
        with self._meta_lock:
            path = self.state_dir / "meta.json"
            disk = read_json(path, None)
            if (isinstance(disk, dict)
                    and disk.get("user_origins") not in (self._saved_origins, self.meta["user_origins"])):
                raise SessionConfigError("Another client changed the conversation. Reload it before saving.")
            self.meta["session_id"] = self._saved_session_id(disk)
            self.meta["elapsed_s"] = round(now() - self.meta["t0"], 1)
            self.meta.update(self._delegations.snapshot())
            write_json(path, self.meta)
            self._saved_origins = copy.deepcopy(self.meta["user_origins"])

    def load_state(self) -> bool:
        """Resume after a restart. Returns True when a previous state existed."""
        meta = read_json(self.state_dir / "meta.json", None)
        if not meta:
            return False
        self._saved_origins = meta.get("user_origins")
        self.meta.pop("pending_edit_report", None)
        self.meta.pop("model_retry", None)
        self.meta.update(meta, session_id=self._saved_session_id(meta))
        self.meta["user_origins"] = user_origins(meta)
        self.meta.pop("rollback_user_origins", None)
        if "rollback_user_origins" in meta:
            self.meta["rollback_user_origins"] = user_origins({"user_origins": meta["rollback_user_origins"]})
        self.subagent_totals()
        self.edited_pending = bool(self.meta.get("transcript_edit_pending"))
        self.context_est = None
        p = self.h / "transcript.json"
        if p.exists():
            raw = p.read_bytes()
            if meta.get("transcript_sha") and sha(raw) != meta["transcript_sha"] and self._last_good.is_file():
                good = self._last_good.read_bytes()
                self.items = json.loads(good)["items"]
                self.transcript_sha = meta["transcript_sha"]
                self.saved_len, self.saved_bytes = len(self.items), len(good)
                baseline = "compared with last accepted history: " if sha(good) != self.transcript_sha else ""
                self.load_transcript_if_edited(when="between turns", baseline=baseline)
                return True
            try:
                data = json.loads(raw.decode("utf-8"))
                self.items = data["items"] if isinstance(data, dict) else data
                if not isinstance(self.items, list) or not all(isinstance(i, dict) for i in self.items):
                    raise ValueError("invalid transcript items")
                self.transcript_sha = sha(raw)
            except Exception:  # noqa: BLE001
                self.items = json.loads(self._last_good.read_text(encoding="utf-8"))["items"]
                self.transcript_sha = ""
            self.saved_len = len(self.items)
            self.saved_bytes = len(raw)
            _, fields = _origin_status(self.meta["user_origins"], self.items, self._transcript_provider())
            if fields["original_users_missing"] or not fields["original_users_complete"]:
                self.meta.setdefault("pending_edit_report", [])
                self.journal("user_origin_check", **fields)
        return True

    # * Model
    def credentials(self, force_refresh: bool = False) -> tuple[str | None, str]:
        """The secret for the next call and which credential it is: "chatgpt", "google", "api_key" or "none"."""
        if self.provider.name == _providers.COPILOT:
            return None, "copilot"
        mode = str(self.cfg.get("auth") or "auto")
        if mode == "google":
            return _auth.google_token(force_refresh), "google"
        if plan_signs(self.cfg):
            return _auth.Store().access_token(force_refresh), "chatgpt"
        if mode in ("auto", "api_key"):
            key = _providers.api_key(_providers.key_env(self.cfg, self.provider))
            if key:
                return key, "api_key"
        return None, "none"

    def _retry_limit(self, key: str) -> int:
        value = self.cfg.get(key)
        default = DEFAULT_CONFIG[key]
        if key == "overload_max_retries":
            return min(len(OVERLOAD_DELAYS_S), max(0, value)) if type(value) is int else default
        return min(100, max(0, int(default if value is None else value)))

    def _backoff(self, wait: float, reason: str, attempt: int, status: int | None = None, detail: str = "",
                 *, layer: str = "stream", max_retries: int | None = None) -> bool:
        # An explicitly configured legacy budget remains an additional cap on waits, not a request deadline.
        budget = self.cfg.get("retry_budget_s")
        if budget is not None and self._retry_waited + wait > float(budget):
            return False
        self.log(f"model call failed ({reason}); retrying in {wait:g}s ({layer} retry {attempt + 1})")
        self.observe("retry", reason=reason, status=status, wait_s=wait, attempt=attempt + 1,
                     detail=detail[:2000], layer=layer, max_retries=max_retries,
                     retry_at=time.time() + wait, waiting_for_network=layer == "connection")
        self._sleep(wait)
        self._retry_waited += wait
        if layer == "overload" or status == 429 or (status is not None and status >= 500):
            self.meta["throttle_waits"] += 1
            self.meta["throttle_wait_s"] += wait
        return True

    def fallback_http(self, detail: str) -> None:
        self._ws_off = True
        message = "Falling back from WebSockets to HTTPS transport."
        self.log(f"{message} {detail}")
        self.observe("transport_fallback", message=message, detail=detail[:2000])

    def _send_once(self, token: str | None, kind: str) -> dict[str, Any]:
        self._req, self._summary = None, ""
        self._pending_summaries = []
        self._response_started = False
        self._response_retry_after: float | None = None
        self._last_transport = "http"
        self._keepalive_reply = self._keepalive_wire = None
        self._keepalive_policy = None
        generation = self.keepalive.invalidate()
        if self._keepalive_in_turn and not self._compacting and not self.keepalive.closed:
            self._keepalive_policy = self.keepalive_policy()
        t1 = now()
        try:
            out = self.provider.send(self._summary_request or self, token, kind)
        except BaseException as exc:
            if isinstance(exc, StreamFailure) and self._response_retry_after is not None:
                exc.retry_after = max(self._response_retry_after, exc.retry_after or 0)
            self._keepalive_wire = None
            self._outcome(False, latency_s=round(now() - t1, 3), error_type=type(exc).__name__,
                          status=getattr(exc, "status", None), code=getattr(exc, "code", None),
                          error=str(getattr(exc, "body", None) or exc))
            raise
        if self._keepalive_policy is not None:
            self._keepalive_reply = (generation, self.keepalive.clock.monotonic(), token, kind)
        out["_latency_s"] = now() - t1
        self._outcome(True, latency_s=round(out["_latency_s"], 3), status=out.get("status"),
                      output=out.get("output"), usage=out.get("usage"),
                      **{k: out[k] for k in ("incomplete_details", "refusal", "stop_reason") if out.get(k)})
        for summary in self._pending_summaries:
            self.journal("reasoning", text=summary)
        self._pending_summaries = []
        return out

    def _send_request(self, token: str | None, kind: str, *, delayed: bool = False) -> dict[str, Any]:
        limit = 0 if delayed else self._retry_limit("request_max_retries")
        for attempt in range(limit + 1):
            self._check_cancel()
            try:
                return self._send_once(token, kind)
            except _providers.HTTPStatusError as exc:
                err = ModelError(exc.status, exc.body)
                # Some servers (Apple's `fm serve`) report an overflow as a 5xx; resending cannot make it fit.
                if (exc.status < 500 or err.terminal or _compaction.overflow(err) or attempt == limit
                        or err.policy_capacity and exc.retry_after is None):
                    raise
                wait = exc.retry_after if exc.retry_after is not None else retry_delay(attempt)
                if not self._backoff(wait, f"HTTP {exc.status}", attempt, exc.status, error_detail(exc.body),
                                     layer="request", max_retries=limit):
                    raise self._gave_up(err) from None
            except NETWORK_ERRORS as exc:
                self._check_cancel()
                if not network_error(exc):
                    raise
                cause = getattr(exc, "reason", exc)
                if isinstance(cause, ssl.SSLCertVerificationError):
                    raise ModelError(0, _connection_problem(exc)) from None
                if self._response_started:
                    raise StreamInterrupted(_connection_problem(exc)) from None
                local = refused_here(exc, self.cfg.get("api_base"))
                if local and attempt >= LOCAL_REFUSED_TRIES - 1:
                    raise self._gave_up(exc, local=True) from None
                if attempt == limit:
                    raise
                if not self._backoff(retry_delay(attempt), _connection_problem(exc), attempt,
                                     layer="request", max_retries=min(limit, 2) if local else limit):
                    raise self._gave_up(exc) from None
        raise AssertionError("request retry loop exhausted")

    def _gave_up(self, last: Exception | None, local: bool = False) -> ModelError:
        waited = f"after retrying for {self._retry_waited:.0f}s"
        if isinstance(last, ModelError):
            err = ModelError(last.status, last.body)
        elif local:
            from urllib.parse import urlparse
            where = urlparse(str(self.cfg.get("api_base") or ""))
            err = ModelError(0, f"nothing is listening at {where.netloc or where.path} (the connection was refused). "
                                "That address is on this machine: start the server there (a gateway such as LiteLLM, "
                                "or Ollama), or point api_base at the right port. Not retried for longer, because "
                                "waiting does not start a server")
        else:
            err = ModelError(0, _connection_problem(last))
        err.retried_s = self._retry_waited
        self.log(f"model call failed {waited}: {err}")
        return err

    def failure_text(self, exc: ModelError) -> str:
        """A failed model call in words the person can act on: who answered, what it means, the service's own
        message, and what to do; the raw body stays in the call trace."""
        from urllib.parse import urlparse
        host = urlparse(str(self.cfg.get("api_base") or "")).hostname or "the service"
        detail = error_detail(exc.body) if exc.status else exc.body
        # a sentence ends with a full stop, unless it ends with a link, which the stop would break when clicked
        detail = detail if detail.endswith((".", "!", "?")) or re.search(r"https?://\S+$", detail) else detail + "."
        chatgpt = self.meta.get("auth") == "chatgpt"
        env = _providers.key_env(self.cfg, self.provider)
        retried = f", still after retrying for {exc.retried_s:.0f}s" if exc.retried_s else ""
        status = exc.status
        if status == 0:
            return f"No answer from {host}{retried}: {detail}"
        if status == 401 and self.provider.name == _providers.COPILOT:
            return "GitHub Copilot sign-in was not accepted. Run `freehand login copilot` to sign in again."
        if status == 401:
            if not chatgpt and not env:
                # nothing was sent to refuse: the provider's own key stays with the provider's own address
                return (f"{host} asked for an API key and none was sent (HTTP 401): {detail} Name the variable that "
                        'holds the key for this address with --api-key-env (or "api_key_env" in config.json).')
            fix = (f"Run {self.login_hint} to sign in again." if chatgpt else
                   f"Check the key in ${env}, or save a new one with {self.login_hint}.")
            return f"{host} did not accept the {'ChatGPT sign-in' if chatgpt else 'API key'} (HTTP 401): {detail} {fix}"
        if status == 402 or exc.code == "insufficient_quota":
            return f"{host} says the account has no credit or quota left (HTTP {status}): {detail}"
        if status == 403:
            return f"{host} refused the request (HTTP 403): {detail}"
        if status == 404:
            return (f"{host} does not know the model {self.cfg.get('model')!s} or the address (HTTP 404): {detail} "
                    "Pick another model with /model, or check api_base.")
        if status == 413:
            return f"The request is too large for {host} (HTTP 413): {detail}"
        if status == 429:
            return f"{host} is limiting requests from this account (HTTP 429){retried}: {detail}"
        if status >= 500:
            return f"{host} is failing (HTTP {status}){retried}: {detail}"
        if status == 200:
            return f"{host} sent a reply that could not be read{retried}: {detail}"
        return f"{host} answered HTTP {status}: {detail}"

    def call_model(self) -> dict[str, Any]:
        force_refresh = refreshed = False
        delayed = False
        waits = self._overload_waits if self._overload_waits is not None else []
        overload_limit = 0 if self._compacting else self._retry_limit("overload_max_retries")
        unreadable = retries = connection_retries = 0
        limit = self._retry_limit("stream_max_retries")
        self._retry_waited = 0.0
        last: Exception | None = None
        while True:
            self._check_cancel()
            retry_after, status, detail = None, None, ""
            self._req = None
            try:
                token, kind = self.credentials(force_refresh)
            except _auth.NeedLogin:
                raise
            except _auth.AuthError as exc:
                self._check_cancel()
                if delayed or retries >= limit or not self._backoff(
                        retry_delay(retries), f"sign-in refresh: {exc}", retries, max_retries=limit):
                    raise self._gave_up(exc) from None
                retries += 1
                continue
            force_refresh = False
            self.meta["auth"] = kind
            try:
                return self._send_request(token, kind, delayed=delayed)
            except json.JSONDecodeError as exc:
                self._check_cancel()
                unreadable += 1
                last = ModelError(200, f"the API returned a response that could not be parsed ({exc})")
                if unreadable > 1:
                    raise last from None
                reason, status = "the response could not be read", 200
            except _providers.HTTPStatusError as exc:
                self._check_cancel()
                last = ModelError(exc.status, exc.body)
                if exc.status == 401 and kind in ("chatgpt", "google") and not refreshed and not delayed:
                    refreshed = force_refresh = True
                    continue
                if last.terminal or _compaction.overflow(last) or (last.policy_capacity and exc.retry_after is None):
                    raise last from None
                # * HTTP 5xx has already used its request retries. Only server advice permits another batch.
                if not (exc.status in (408, 409, 429) or exc.status >= 500 and exc.retry_after is not None):
                    if not last.overloaded:
                        raise self._gave_up(last) from None
                    retries = limit
                retry_after, status = exc.retry_after, exc.status
                reason, detail = f"HTTP {status}", error_detail(exc.body)
            except StreamFailure as exc:
                self._check_cancel()
                last = ModelError(429 if exc.code == USAGE_LIMIT_CODE else 200, exc.body, stream_code=exc.code)
                if (last.terminal or image_input_error(exc.body) or _compaction.overflow(last)
                        or (self.edited_pending and last.rejects_transcript_edit())):
                    raise last from None
                retry_after = exc.retry_after
                if retry_after is None and (last.policy_capacity
                                            or (not overload_limit and exc.code == "server_overloaded")):
                    raise last from None
                status, reason = last.status, f"the stream failed ({exc.code or last.code or 'error'})"
                detail = error_detail(exc.body)
            except StreamInterrupted as exc:
                self._check_cancel()
                last, reason = exc, _connection_problem(exc)
                detail = str(exc)
            except Cancelled:
                raise
            except NETWORK_ERRORS as exc:
                self._check_cancel()
                last, reason = exc, _connection_problem(exc)
                if refused_here(exc, self.cfg.get("api_base")):
                    raise self._gave_up(exc, local=True) from None
                if not network_error(exc):
                    raise
                # Timeouts have a bounded stream budget; a lost network can recover without a new user turn.
                if not delayed and connection_failure(exc) and self.cfg.get("unbounded_connection_retries", True):
                    wait = min(CONNECTION_RETRY_DELAY_S * 2 ** min(connection_retries, 4), 60.0)
                    if not self._backoff(wait, reason, connection_retries, detail=reason, layer="connection"):
                        break
                    connection_retries += 1
                    continue
            except Exception:
                self._check_cancel()
                raise
            self._check_cancel()
            if delayed or retries >= limit:
                if not delayed and self._last_transport == "websocket" and not getattr(self, "_ws_off", False):
                    if retry_after is not None:
                        if not self._backoff(retry_after, reason, retries, status, detail, max_retries=limit):
                            break
                    self.fallback_http(detail or reason)
                    retries = 0
                    continue
                # * Each delayed attempt sends exactly once. Later tool steps share the turn's remaining waits.
                if isinstance(last, ModelError) and last.overloaded and len(waits) < overload_limit:
                    wait = max(OVERLOAD_DELAYS_S[len(waits)], retry_after or 0)
                    if sum(waits) + wait <= OVERLOAD_BUDGET_S and self._backoff(
                            wait, "service overloaded", len(waits), status, detail,
                            layer="overload", max_retries=overload_limit):
                        waits.append(wait)
                        delayed = True
                        continue
                break
            wait = retry_after if retry_after is not None else retry_delay(retries)
            if not self._backoff(wait, reason, retries, status, detail, max_retries=limit):
                break
            retries += 1
        raise self._gave_up(last)

    def sending(self, body: dict[str, Any], key: str, cache_points: list[int] | None = None) -> None:
        """Called by the provider with the request exactly as it is about to go out; `key` names its item list, and
        `cache_points` the items sent with a prompt-cache breakpoint on their last block (Claude)."""
        self._req = self.trace.request(body, key, self.meta["turn"], cache_points)

    def _prompt_cache_block(self) -> dict[str, Any]:
        home = read_json(_auth.home() / "config.json", {})
        shared = home.get("prompt_cache", {}) if isinstance(home, dict) else {}
        local = self.cfg.get("prompt_cache", {})
        _prompt_cache.profiles(shared)
        _prompt_cache.profiles(local)
        return {key: {**local.get(key, {}), **shared.get(key, {})} for key in ("profiles", "keepalive")}

    def keepalive_policy(self) -> _keepalive.Policy | None:
        try:
            policy = _keepalive.Policy.resolve(self._prompt_cache_block(), self.cfg)
            return policy if policy and (policy.options.auto_tools or self.keepalive_idle) else None
        except (OSError, UnicodeError, ValueError, TypeError, KeyError, RecursionError):
            return None

    def keepalive_profile_notice(self) -> dict[str, Any]:
        """Expose only the TTL decision, without route identifiers or request settings."""
        model = self.cfg.get("model")
        if not isinstance(model, str) or not model.strip():
            return {}
        try:
            resolution = _prompt_cache.profile_resolution(self._prompt_cache_block(), self.cfg)
        except (OSError, UnicodeError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            return {}
        if resolution["warning"] is None:
            # * Expose unconfigured models in state JSON without adding a noisy banner in Web UI.
            return {"profile_source": "none"} if resolution["source"] == "none" else {}
        notice = {"profile_warning": resolution["warning"], "profile_source": resolution["source"]}
        if resolution["ttl_s"] is not None:
            notice["profile_ttl_s"] = resolution["ttl_s"]
        if len(resolution["ttl_candidates"]) >= 2:
            notice["profile_ttl_candidates"] = list(resolution["ttl_candidates"])
        return notice

    def capture_keepalive(self, body: dict[str, Any], url: str, headers: dict[str, str]) -> None:
        if self._keepalive_policy is not None and self.meta.get("auth") != "chatgpt":
            try:
                self._keepalive_wire = copy.deepcopy(body), url, dict(headers)
            except (TypeError, ValueError, RecursionError):
                self._keepalive_wire = None

    def _keepalive_prices(self, endpoint: str, body: dict[str, Any]) -> dict[str, Any]:
        override = self.cfg.get("pricing_per_token")
        if isinstance(override, dict):
            return copy.deepcopy(override)
        host = urllib.parse.urlsplit(endpoint).hostname
        direct = KEEPALIVE_PRICE_HOSTS.get(host)
        if not direct or self.cfg.get("gateway") or body.get("service_tier") not in (None, "default"):
            return {}
        model = str(body.get("model"))
        name = base_model(model)
        builtin = PRICING.get(name, {}) if model.lower() == name and name.startswith(direct[1:]) else {}
        try:
            catalog = read_json(_auth.home() / "models.json", {})
        except (OSError, UnicodeError, ValueError):
            return builtin
        tables = catalog.get("prompt_cache_pricing", {}) if isinstance(catalog, dict) else {}
        for source in (host, direct[0]):
            entries = tables.get(source) if isinstance(tables, dict) else None
            prices = entries.get(model) if isinstance(entries, dict) else None
            if isinstance(prices, dict) and _keepalive.Rates.parse(prices):
                return {**builtin, **prices}
        return builtin

    def _retain_keepalive(self, response: dict[str, Any], mode: str) -> None:
        policy, self._keepalive_policy = self._keepalive_policy, None
        wire, self._keepalive_wire = self._keepalive_wire, None
        reply, self._keepalive_reply = self._keepalive_reply, None
        tokens = _keepalive.context_tokens(response)
        if (not policy or reply is None or tokens < policy.options.min_context_tokens or self._cancel.is_set()
                or (mode == "idle" and not self.keepalive_idle) or (mode == "tools" and not policy.options.auto_tools)):
            return
        generation, ended, token, auth = reply
        request, reason, prices = None, None, {}
        if auth in ("chatgpt", "copilot") or self.provider.name == _providers.COPILOT:
            reason = "output_cap_unsupported"
        elif wire is not None:
            body, endpoint, headers = wire
            try:
                request = _keepalive_request.Request.build(self.provider, self.cfg, policy.profile, endpoint, headers,
                                                           body, token, auth, self.user_agent, response, mode,
                                                           effort_catalog=_auth.home() / "models.json")
                prices = self._keepalive_prices(endpoint, body)
            except _keepalive_request.Unsupported as exc:
                reason = str(exc)
            except (OSError, ValueError, UnicodeError, TypeError, KeyError, RecursionError):
                request, reason = None, "request_unavailable"
        else:
            reason = "request_unavailable"
        self.keepalive.retain(generation, _keepalive.Prefix(policy, request, mode, ended, tokens, self.cfg["model"],
                                                           self.meta["turn"], prices, reason))
        if reason and mode == "tools":
            try:
                self.journal("keepalive", mode=mode, reason=reason, dispatched=False, model=self.cfg["model"])
            except OSError:
                pass
            self.observe("keepalive")

    def _outcome(self, ok: bool, **fields: Any) -> None:
        if self._req is not None:
            self.trace.response(self._req, ok, **fields)

    def account(self, resp: dict[str, Any]) -> None:
        u = resp.get("usage") or {}
        inp = int(u.get("input_tokens") or 0)
        cached = int(((u.get("input_tokens_details") or {}).get("cached_tokens")) or 0)
        written = int(((u.get("input_tokens_details") or {}).get("cache_write_tokens")) or 0)
        out = int(u.get("output_tokens") or 0)
        reasoning = int(((u.get("output_tokens_details") or {}).get("reasoning_tokens")) or 0)
        priced = str(self.cfg.get("model"))
        pr = self.cfg.get("pricing_per_token")
        reported_cost = None if pr else _providers.usd_amount(u.get("cost_usd"))
        if not pr and reported_cost is None:
            pr = PRICING.get(base_model(priced)) or cached_pricing(priced)
        m = self.meta
        if pr:
            rate = pr["long"] if pr.get("long") and inp > int(pr.get("long_above") or LONG_CONTEXT_ABOVE) else pr
            plain = max(inp - cached - written, 0)          # input tokens neither read from nor written to the cache
            cost = (plain * float(rate.get("input", 0)) + cached * float(rate.get("cached_input", 0))
                    + written * float(rate.get("cache_write", rate.get("input", 0)))
                    + out * float(rate.get("output", 0)))
            has_cost = True
        elif reported_cost is not None:
            cost = reported_cost
            has_cost = True
        else:
            cost = 0.0
            has_cost = False
            m["cost_known"] = False
        m["model_calls"] += 1
        m["input_tokens"] += inp
        m["cached_tokens"] += cached
        m["cache_write_tokens"] = m.get("cache_write_tokens", 0) + written
        m["output_tokens"] += out
        m["reasoning_tokens"] += reasoning
        m["cost_usd"] = round(m["cost_usd"] + cost, 6)
        if m.get("run_cost_usd") is not None:
            m["run_cost_usd"] = round(m["run_cost_usd"] + cost, 6) if has_cost else None
        m["last_context_tokens"] = inp
        self.context_est = None
        m["model_latency_s"] = round(m["model_latency_s"] + float(resp.get("_latency_s") or 0), 1)
        self.journal("model_call", request=self._req, model=resp.get("model"), request_model=priced,
                     **({"purpose": "compaction"} if self._compacting else {}),
                     status=resp.get("status"), input_tokens=inp, cached_tokens=cached,
                     cache_write_tokens=written,
                     output_tokens=out, reasoning_tokens=reasoning, cost_usd=round(cost, 6) if has_cost else None,
                     latency_s=round(float(resp.get("_latency_s") or 0), 1), incomplete=resp.get("incomplete_details"))
        if not self._compacting:
            self.observe("usage")

    def compaction_event(self, kind: str, **fields: Any) -> None:
        self.journal(kind, **fields)
        self.observe(kind, **fields)

    def compact_context(self, *, force: bool = False) -> bool:
        opts = _compaction.settings(self.cfg)
        before = _compaction.context_tokens(self)
        # Off, compaction is still a last resort at the window's edge: a turn that overflows is lost anyway, and a
        # model that keeps its own context short never gets there. The person's start point is for opting in.
        limit = _compaction.threshold(self.cfg, opts if opts["enabled"] else {**opts, "threshold_tokens": None})
        if not force and (limit is None or before <= limit):
            return False
        prepared = _compaction.prepare(self.items, opts["keep_recent_tokens"])
        if prepared is None:
            return False
        self._check_cancel()
        self.keepalive.invalidate()
        original, original_cfg = self.items, self.cfg
        last_context, context_est = self.meta["last_context_tokens"], self.context_est
        original_sha = self.transcript_sha
        reason = "overflow" if force else "threshold" if opts["enabled"] else "fallback"
        self.observe("compaction_start", tokens_before=before, reason=reason)
        summary = ""
        try:
            self._compacting = True
            request = self._summary_request = _compaction.SummaryRequest(self)
            parts = []
            tasks = [(prepared["history"], prepared["previous"], False)]
            if prepared["prefix"]:
                tasks.append((prepared["prefix"], "", True))
            for messages, previous, split in tasks:
                if not messages and not previous:
                    continue
                content = _compaction.prompt(messages, self.provider, previous, split)
                request.items = [self.provider.user([{"type": "input_text", "text": content}])]
                cap = int(original_cfg.get("max_output_tokens") or 16384)
                window = original_cfg.get("context_window")
                if window:
                    cap = min(cap, int(window) - _compaction.estimate(request.items)
                              - _compaction.estimate(request.prompt) - 1024)
                if cap < 256:
                    raise ValueError("not enough context space to generate a summary")
                extra = dict(original_cfg.get("request_extra") or {})
                for key in ("tools", "tool_choice", "parallel_tool_calls", "messages", "input", "system",
                            "instructions", "max_tokens", "max_completion_tokens", "max_output_tokens",
                            "response_format", "text"):
                    extra.pop(key, None)
                request.cfg = {**original_cfg, "max_output_tokens": cap, "mid_turn_steering": "off",
                               "parallel_tool_calls": True, "request_extra": extra}
                resp = self.call_model()
                self.account(resp)
                self.meta["last_context_tokens"], self.context_est = last_context, context_est
                _, calls, reply = self.provider.digest(resp, False)
                if (resp.get("status") != "completed" or calls or not reply.strip()
                        or resp.get("refusal") or resp.get("stop_reason") == "refusal"
                        or any(p.get("type") == "refusal" for item in resp.get("output") or []
                               if isinstance(item, dict) for p in item.get("content") or []
                               if isinstance(p, dict))):
                    raise ValueError("the summary was empty, incomplete, refused, or contained tool calls")
                parts.append(("## Current Task (Early Messages)\n" if split else "") + reply.strip())
            summary = "\n\n".join(parts)
        except Cancelled:
            raise
        except (ModelError, _auth.NeedLogin, ValueError, OSError) as exc:
            # Keep the error out of model context; the person's original history remains authoritative.
            error = self.failure_text(exc) if isinstance(exc, ModelError) else str(exc)
            self.compaction_event("compaction_failed", error=error)
            return False
        finally:
            self._compacting = False
            self._summary_request = None
            self.meta["last_context_tokens"], self.context_est = last_context, context_est
            self.save_meta()
            # * An edit during a failed or ineffective summary also belongs in the next main request.
            self.load_transcript_if_edited()
            self._refresh_todo_prompt()
        self._check_cancel()
        replacement = [self.provider.user([{"type": "input_text", "text":
                                           _compaction.PREFIX + summary + _compaction.SUFFIX}]), *prepared["kept"]]
        if not summary or _compaction.estimate(replacement) >= _compaction.estimate(original):
            self.compaction_event("compaction_failed", error="the summary would not reduce the context")
            return False
        # * A concurrent transcript edit must win over the summary of the old version.
        if self.transcript_sha != original_sha:
            self.compaction_event("compaction_failed", error="the transcript changed while summarizing; kept the edit")
            return False
        try:
            self.bash_jobs.confirm_before_conversion()
        except (OSError, ValueError, RecursionError) as exc:
            self.compaction_event("compaction_failed", error=str(exc))
            return False
        archive = self.out_dir / f"compaction-{self.meta['turn']:04d}-{uuid.uuid4().hex[:8]}.json"
        write_json(archive, {"items": original})
        self.trace.edit(self.meta["turn"], "compaction", original, replacement)
        self.items = replacement
        self._snapshot_origins()
        self.meta["user_origins"] = user_origins(self.meta, prepared["kept"], provider=self.provider.name,
                                                 before_compaction=original)
        self.request_ends = []
        self.meta.pop("compaction_usage", None)
        self.context_est = _compaction.context_tokens(self)
        self.edited_pending = True
        self.save_transcript()
        self.save_meta()
        chars, images = text_size(original)
        self.compaction_event("compaction", tokens_before=before, estimated_tokens_after=self.context_est,
                              chars_before=chars, images_before=images,
                              old_items=len(original), new_items=len(replacement), archive=str(archive),
                              reason=reason, fallback=not opts["enabled"])
        return True

    # * Tools
    def out_path(self, k: int) -> Path:
        return self.out_dir / f"t{self.meta['turn']:03d}_c{k}.txt"

    @staticmethod
    def _stop_bash(proc: subprocess.Popen | _winprocess.WindowsBashProcess) -> None:
        if os.name == "nt":
            proc.terminate_tree()
        else:
            os.killpg(proc.pid, signal.SIGKILL)

    def _plan_bash(self, args: dict[str, Any]) -> _bash_jobs._Job | None:
        options = self.cfg["bash_jobs"]
        if options["enabled"] and (args.get("background") or options.get("auto_background")):
            return self.bash_jobs.reserve()
        return None

    def tool_bash(self, args: dict[str, Any], k: int) -> str:
        call = getattr(self._shell_call, "current", None)
        call_id = call.call_id if call else None

        def reject(message: str) -> str:
            if call_id is not None:
                self.journal("tool_error", tool=self.command_tool, error=message[:3000], call_id=call_id)
            return message

        if _subagent.tools_disabled():
            return reject(f"{self.command_tool}: tools are disabled for this process; nothing was run")
        options = self.cfg["bash_jobs"]
        if not call and options["enabled"] and ("background" in args or options.get("auto_background")):
            error = invalid_arguments(self.command_tool, args, background_capable=True)
            if error:
                return reject(error)
        background = options["enabled"] and args.get("background", False)
        gate = self.tools_gate
        while gate is not None and not gate.wait(0.2):   # no command before the snapshot it could be undone to
            self._check_cancel()
        cmd = str(args.get("command") or "")
        tool_name = self.command_tool
        raw_timeout = args.get("timeout_s") if args.get("timeout_s") is not None else (
            self.cfg.get("bash_timeout_s") or 120)
        try:
            timeout = 120 if background else int(float(raw_timeout))
        except (TypeError, ValueError):
            return reject(f"{tool_name}: timeout_s must be a number of seconds, got {json.dumps(raw_timeout)[:200]}; "
                          "the command was not run")
        if timeout < 1 or timeout > 86400:
            return reject(f"{tool_name}: timeout_s must be between 1 and 86400 seconds, got {timeout}; "
                          "the command was not run")
        windows = os.name == "nt"
        cwd = self.cfg.get("workdir") or (os.getcwd() if windows else "/app")
        job = call.job if call else self._plan_bash(args)
        if job is None:
            Path(cwd).mkdir(parents=True, exist_ok=True)
        outfile = self.out_path(k)
        env = _shellenv.filter_env(dict(os.environ), self.cfg.get("shell_environment_policy"))
        env["FREEHAND_SESSION"] = str(self.h)
        if self.pre_bash_hook:
            blocked = self.pre_bash_hook(cmd)
            if blocked:
                return reject(f"{tool_name}: blocked by hook: {blocked}")
        if job:
            Path(cwd).mkdir(parents=True, exist_ok=True)
        t1 = now()
        with contextlib.ExitStack() as activity, contextlib.ExitStack() as shell_args:
            activity.enter_context(self.subagent_activity(Path(cwd)))
            if job:
                activity.enter_context(self.subagent_jobs.workspace.artifact(job.directory))
                job.directory.mkdir(parents=True)
                outfile = job.log_path
            shell_args.enter_context(self.subagent_jobs.workspace.artifact(outfile))
            f = shell_args.enter_context(open(outfile, "wb"))
            f.write(f"$ {cmd}\n".encode())
            f.flush()
            raw_tail = None
            if tool_name == "powershell":
                shell = _winshell.resolve_powershell(self.command_shell, os.environ)
                argv = shell_args.enter_context(_winshell.powershell_command(shell, self.command_shell, cmd))
            elif tool_name == "cmd":
                shell = _winshell.resolve_cmd(os.environ)
                argv, raw_tail, source = shell_args.enter_context(_winshell.cmd_command(shell, cmd))
                env = {key: value for key, value in env.items() if key.upper() != "FREEHAND_CMD_SCRIPT"}
                env["FREEHAND_CMD_SCRIPT"] = source
            elif windows:
                shell = _shellenv.resolve_windows_bash(os.environ)
                argv = _shellenv.windows_bash_command(shell, cmd, stack=shell_args)
            else:
                argv = [shutil.which("bash") or shutil.which("sh") or "bash", "-lc", cmd]
            p = None
            killed = False
            try:
                if windows:
                    if tool_name != "bash":
                        label = _winshell.POWERSHELLS.get(self.command_shell, "CMD")
                        p = _winprocess.start_native(argv, cwd=os.path.abspath(cwd), env=env, output=f,
                                                     label=label, raw_tail=raw_tail)
                    else:
                        win_env = _shellenv.windows_bash_environment(shell, env)
                        p = _winprocess.start_bash(argv, cwd=os.path.abspath(cwd), env=win_env, output=f)
                else:
                    p = subprocess.Popen(argv, cwd=cwd, stdout=f, stderr=subprocess.STDOUT,
                                         stdin=subprocess.DEVNULL, start_new_session=True, env=env)
                with self._cancel_lock:
                    self._proc = p
                    self._proc_job = job
                    cancelled = self._cancel.is_set()
                if cancelled:
                    try:
                        self._stop_bash(p)
                    except (ProcessLookupError, PermissionError):
                        pass
                if job and not cancelled:
                    if background:
                        rc, progress = None, time.monotonic()
                    else:
                        rc, progress = _bash_jobs.foreground_wait(p, f, timeout)
                    if rc is None:
                        receipt = self.bash_jobs.start(
                            job, p, shell_args, f, activity=activity, parent=call_id or str(k), command=cmd,
                            description=args.get("description"), cwd=cwd, started=t1, progress=progress)
                        self.meta["bash_calls"] += 1
                        self.journal("tool_result", call_id=call_id or str(k), background=True,
                                     output=receipt["output_log"], **receipt)
                        self._check_cancel()
                        return json.dumps(receipt, ensure_ascii=False)
                else:
                    rc = p.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                killed = True
                try:
                    self._stop_bash(p)
                except ProcessLookupError:
                    pass
                rc = p.wait()
            except BaseException as exc:
                # * The foreground owns the process until the manager takes the open log and shell resources.
                if p is not None and (not job.handed_off if job else isinstance(exc, KeyboardInterrupt)):
                    with contextlib.suppress(ProcessLookupError):
                        self._stop_bash(p)
                    p.wait()
                raise
            finally:
                if not (job and job.handed_off):
                    with self._cancel_lock:
                        self._proc = self._proc_job = None
                        cancelled = self._cancel.is_set()
                    if windows and p is not None:
                        try:
                            # * A concurrent cancel may have recorded its intent without reaching the Job yet.
                            if cancelled:
                                self._stop_bash(p)
                        finally:
                            p.close()
        if job:
            # * A short command keeps the usual journal path once the process and output handles are closed.
            destination = self.out_path(k)
            try:
                with self.subagent_jobs.workspace.artifact(destination):
                    _atomicfile.replace(outfile, destination)
            except OSError as exc:
                self.observe("log", message=f"Cannot move command log from {outfile}: {exc}")
            else:
                outfile = destination
                with contextlib.suppress(OSError):
                    job.directory.rmdir()
        self._check_cancel()                   # cancel() killed it: the turn ends, the output is not shown to the model
        dur = now() - t1
        if self.post_bash_hook:
            try:
                self.post_bash_hook(cmd, rc, dur)
            except Exception:  # noqa: BLE001
                pass
        size = outfile.stat().st_size
        with open(outfile, "rb") as f:
            if size <= 4_000_000:
                raw = f.read()
            else:
                raw = f.read(2_000_000) + (
                    f"\n…[{size - 4_000_000} bytes omitted here; full output: {outfile}]…\n".encode())
                f.seek(size - 2_000_000)
                raw += f.read()
        text = raw.decode("utf-8", errors="replace")
        prefix = f"$ {cmd}\n"
        text = text[len(prefix):] if text.startswith(prefix) else text
        self.meta["bash_calls"] += 1
        self.journal("tool_result", tool=tool_name, exit_code=rc, killed=killed, duration_s=round(dur, 1),
                     chars=len(text), output=str(outfile), call_id=call_id or str(k))
        shown = truncate_middle(text, int(self.cfg.get("tool_output_max_chars") or 40000), str(outfile))
        tail = f"[killed after {timeout}s timeout]" if killed else f"[exit {rc}, {dur:.1f}s]"
        return (shown.rstrip("\n") + "\n" if shown.strip() else "") + tail

    def _retain_session(self) -> None:
        # * The last child can outlive its submitting thread. Keep the same OS lock across that handoff.
        with self._session_guard:
            if not self._session_refs:
                path = _filelock.session_lock_path(self.h)
                if os.name != "nt":
                    path.parent.mkdir(parents=True, exist_ok=True)
                with contextlib.ExitStack() as lease:
                    try:
                        lease.enter_context(_filelock.hold(path, blocking=False))
                    except BlockingIOError:
                        message = f"session {self.h.name} is already running in another Freehand process"
                        raise SessionBusy(message) from None
                    if os.name == "nt" and not self.h.is_dir():
                        raise FileNotFoundError(self.h)
                    self._session_stack = lease.pop_all()
            self._session_refs += 1

    def _release_session(self) -> None:
        with self._session_guard:
            self._session_refs -= 1
            if not self._session_refs:
                self._session_stack.close()

    def session_in_use_elsewhere(self) -> bool:
        """Probe for another owner without mistaking this Agent's background work for an external process."""
        with self._session_guard:
            return not self._session_refs and _filelock.session_in_use(self.h)

    @contextlib.contextmanager
    def _session_lock(self, *, submitting: bool = False) -> Iterator[None]:
        """Only one foreground writer may share the lease retained by this Agent's background jobs."""
        if submitting and self._prepared_submit == threading.get_ident():
            # * Only the preparing thread can hand the foreground to submit, and only once per turn.
            self._prepared_submit = None
            yield
            return
        if not self._foreground.acquire(blocking=False):
            raise SessionBusy(f"session {self.h.name} is already running in this Freehand process")
        try:
            self._retain_session()
            try:
                self._foreground_owner = threading.get_ident()
                yield
            finally:
                self._foreground_owner = None
                self._release_session()
        finally:
            self._foreground.release()

    def model_retry_id(self, *, verify_items: bool = False) -> str | None:
        """Only an intact, durably failed model request can be continued, even across a lease handoff."""
        retry = self.meta.get("model_retry")
        if (not isinstance(retry, dict) or self.meta.get("status") != "error" or self.notes
                or retry.get("session") != self.h.name or retry.get("turn") != self.meta["turn"]
                or not self.transcript_sha or retry.get("sha") != self.transcript_sha
                or not isinstance(retry.get("id"), str) or type(retry.get("offset")) is not int):
            return None
        try:
            disk = read_json(self.state_dir / "meta.json", {})
            if (not isinstance(disk, dict) or disk.get("model_retry") != retry or disk.get("status") != "error"
                    or disk.get("turn") != retry["turn"] or disk.get("transcript_sha") != self.transcript_sha
                    or disk.get("user_origins") != self._saved_origins):
                return None
            with (self.log_dir / "journal.jsonl").open("rb") as journal:
                journal.seek(retry["offset"])
                end = json.loads(journal.readline())
                if (end.get("kind") != "turn_end" or end.get("status") != "error"
                        or end.get("retry_id") != retry["id"] or end.get("turn") != retry["turn"]):
                    return None
                # * File reports follow turn_end. A later user, tool, Stop or rewind supersedes the receipt.
                passive = ("changes", "user_origin_check", "keepalive", "bash_job", "subagent_job")
                if any(json.loads(line).get("kind") not in passive for line in journal):
                    return None
            raw = (self.h / "transcript.json").read_bytes()
            if sha(raw) != self.transcript_sha or (verify_items and json.loads(raw).get("items") != self.items):
                return None
            return retry["id"]
        except (OSError, ValueError, OverflowError, AttributeError, RecursionError):
            return None

    @contextlib.contextmanager
    def submission(self, *, retry_id: str | None = None) -> Iterator[None]:
        """Keep message preparation, submit and checkpoint finalization under one foreground lease."""
        with self._session_lock():
            if retry_id is not None and retry_id != self.model_retry_id(verify_items=True):
                raise SessionConfigError("This failed request is no longer current. Reload the conversation.")
            # * Reject a stale or unusable route before the interface persists attachments or a checkpoint.
            self.sync()
            self._prepared_submit = threading.get_ident()
            self._prepared_retry = self.meta["model_retry"] if retry_id is not None else None
            try:
                yield
            finally:
                self._prepared_submit = None
                self._prepared_retry = None

    # * Loop
    def status_line(self) -> str:
        m = self.meta
        cost = f" | ${m['cost_usd']:.2f}" if m.get("cost_known", True) else ""
        window = f"/{int(self.cfg['context_window']):,}" if self.cfg.get("context_window") else ""
        edited = ""
        if self.edited_pending:
            estimate = f"; est. ~{self.context_est:,} tokens" if self.context_est is not None else ""
            edited = f" (transcript edited since{estimate})"
        wall = now()
        hhmm = time.strftime("%H:%M", time.localtime(wall))
        run_min = max(0.0, monotonic() - self._run_started) / 60.0 if self._run_started is not None else 0.0
        session_min = max(0.0, wall - m["t0"]) / 60.0
        line = (f"[harness] turn {m['turn']} | prev request: {m['last_context_tokens']:,}{window} input tokens{edited}"
                f" | total in {m['input_tokens']:,} (cached {m['cached_tokens']:,}) out {m['output_tokens']:,}{cost}"
                f" | {hhmm} | run {run_min:.1f}m (session {session_min:.1f}m)")
        count = m.get("subagents_count") or 0
        if count > 0:
            duration_min = (m.get("subagents_duration_s") or 0.0) / 60.0
            price = _subagent_usage.delegation_cost(m)
            line += f" | subagents {count} ({duration_min:.1f}m, {price})"
        return line

    def finish(self, status: str, summary: str) -> None:
        self.meta["status"] = status
        self.meta["finish_summary"] = summary
        (self.log_dir / "result.md").write_text(f"# {status}\n\n{summary}\n", encoding="utf-8")
        self.journal("finish", status=status, summary=summary[:2000])
        self.save_transcript()
        self.save_meta()
        cost = f"${self.meta['cost_usd']:.2f}" if self.meta.get("cost_known", True) else "cost unknown"
        self.log(f"finished: {status} after {self.meta['turn']} turns, {cost}")

    def start(self) -> bool:
        """Load state, config and prompt. Returns whether an earlier run of this session was resumed."""
        resumed = self.load_state()
        self.state_loaded = True
        self.load_config()
        self._restore_bash_jobs()
        previous = getattr(self, "provider", None)
        if hasattr(previous, "close"):
            previous.close()
        self.provider = _providers.get(self.cfg.get("provider"))
        self.load_prompt()
        self.meta["src_hash"] = src_hash(RUNTIME_DIR)   # the code running now is what is on disk
        return resumed

    def run(self) -> int:
        """Headless: work on task.md until the model replies without a tool call or a stop condition is reached."""
        with self._session_lock():
            resumed = self.start()
            if not resumed:
                tf = self.h / "task.md"
                task = tf.read_text(encoding="utf-8") if tf.exists() else "No task given."
                self.items = [self._human_message(task)]
                self.save_transcript()
                self.save_meta()
                self.log(f"start: model={self.cfg['model']} effort={self.cfg['reasoning_effort']} "
                         f"api={self.cfg['api_base']}")
            else:
                self.repair_tool_pairs()
                self.log(f"resumed at turn {self.meta['turn']} ({len(self.items)} items)")
            status, summary = self.run_turn(interactive=False)
            self.finish(status, summary)
            return 1 if status in ("error", "stopped_usage_limit") else 0

    def add_user_context(self, text: str) -> None:
        """Interactive, between turns: something the person shares without asking for a turn (e.g. `!command`).
        Raises SessionBusy while another Freehand process runs a turn of this session."""
        self.keepalive.invalidate()
        with self._session_lock():
            self.sync()
            self.load_transcript_if_edited(when="between turns")
            self.items.append(self._human_message(text))
            self.journal("user", text=text, context_only=True)
            self.save_transcript()
            self.save_meta()

    def submit(self, text: str | None, images: list[dict[str, Any]] | None = None, clear_cancel: bool = True,
               on_cancel: Callable[[], None] | None = None, *, follow_up: bool = False,
               interactive: bool = True, display: str | None = None, source: str | None = None) -> tuple[str, str]:
        """Add the person's message or continue a validated failed request (text=None). Return (status, summary or
        reply text). A turn the person stops is tidied here (*on_cancel*, by default interrupted()) before Cancelled or
        KeyboardInterrupt goes on to the caller."""
        prepared = self._prepared_submit == threading.get_ident()
        if (text is None) != (prepared and self._prepared_retry is not None):
            raise SessionConfigError("A retry requires a current failed request.")
        self.keepalive.invalidate()
        with self._session_lock(submitting=True):
            if not prepared:
                self.sync()
            try:
                if text is not None and not follow_up:
                    self.meta["run_cost_usd"] = 0.0
                if clear_cancel:
                    self.reset_cancel()
                self._check_cancel()
                self._refresh_optional_tools()
                if text is not None:
                    self.load_transcript_if_edited(when="between turns")
                    self.repair_tool_pairs()
                    self.flush_notes()
                    self.items.append(self._human_message(text, images))
                    self.journal("user", text=text, images=len(images or []), **message_origin(display, source))
                    self.save_transcript()
                else:
                    # * Another window watches the journal for a lease handoff, even before any output arrives.
                    self.journal("model_retry", retry_id=self.meta["model_retry"]["id"])
                self.meta["status"] = "running"
                self.meta.pop("model_retry", None)
                self.save_meta()
                status, summary = self.run_turn(interactive=interactive)
            except (Cancelled, KeyboardInterrupt):
                self.drain_background_jobs(cancel=True)
                # Saved while the lock is still held: once it is free another process may start a turn, and a save
                # from here after that would put this process's older transcript over that turn's.
                (on_cancel or self.interrupted)()
                raise
            self.meta["status"] = "idle" if status in ("replied", "done") else status
            self.meta["finish_summary"] = None if status in ("replied", "done") else summary
            if status == "error":
                retry = self._retry_receipt() if self._failed_request and self._req is not None else None
                offset = self.journal("turn_end", status=status, summary=summary,
                                      **({"retry_id": retry["id"]} if retry else {}))
                if retry:
                    self.meta["model_retry"] = {**retry, "offset": offset}
            self.save_meta()
            return status, summary

    def _retry_receipt(self) -> dict[str, Any] | None:
        """A partial tool batch cannot be safely resumed or repaired as a model retry."""
        try:
            if not _checkpointtool.validate_pairs(self.items) or self.transcript_sha != self.meta["transcript_sha"]:
                return None
            # * An empty or rejected checkpoint can leave a completed tool pair in the unsaved tail.
            if len(self.items) != self.saved_len:
                self.save_transcript(checkpoint=True)
        except (ValueError, TypeError, RecursionError):
            return None
        return {"id": uuid.uuid4().hex, "session": self.h.name, "turn": self.meta["turn"],
                "sha": self.transcript_sha, "unreported_origins": self._unreported_origins}

    def interrupted(self) -> None:
        """The person stopped the turn. Close tool calls left without a result so the transcript stays valid.
        submit() calls this itself, under the session lock; call it only for a turn that did not go through it."""
        if self.bash_jobs.staged:
            self.load_transcript_if_edited(when="mid-turn")
        self._close_interrupted_calls()
        self.notes.append("[harness] the user interrupted your previous turn.")
        self.journal("interrupt")
        self.meta["status"] = "idle"
        self._cancel.clear()
        self.save_transcript()
        self.save_meta()

    def _read_tool_call(self, number: int, call: dict[str, Any]) -> _ToolCall:
        name = call.get("name")
        try:
            args = json.loads(call.get("arguments") or "{}",
                              object_pairs_hook=_todotool.unique_fields if name == "todo" else None)
        except (ValueError, TypeError, RecursionError) as exc:
            args, error = {}, f"{name}: arguments are not valid JSON ({exc})"
        else:
            needs_model = _subagent.model_required(self) if name == "subagent" else True
            error = call.get("invalid") or invalid_arguments(name, args, subagent_model_required=needs_model,
                                                              background_capable=self.cfg["bash_jobs"]["enabled"])
        parsed = _ToolCall(number, call.get("call_id"), name, args, error)
        if name == self.command_tool and error is None and not _subagent.tools_disabled():
            parsed.job = self._plan_bash(args)
        return parsed

    def _parallel_subagent(self, call: _ToolCall) -> bool:
        if (call.name != "subagent" or call.error or call.args.get("background")
                or call.args.get("execution") != "parallel"):
            return False
        self._check_cancel()
        call.prepared = _subagent.prepare(self, call.args)
        return not call.prepared[0].reason

    def _tool_start(self, call: _ToolCall) -> None:
        self.meta["tool_calls"] += 1
        args = call.display_args
        logged = args if call.name in (*_filetools.NAMES, "view_image", "checkpoint", "todo") else call.args
        self.journal("tool_call", tool=call.name, args=json.dumps(logged, ensure_ascii=False), call_id=call.call_id)
        output = None
        if call.name == self.command_tool and call.error is None:
            output = str(call.job.log_path if call.job else self.out_path(call.number))
        self.observe("tool_start", name=call.name, args=args, output=output, call_id=call.call_id)

    def _tool_end(self, call: _ToolCall, result: str, *, cancelled: bool = False,
                  append_result: bool = True, **metadata: Any) -> str:
        if call.name in ("subagent", "subagent_jobs", "bash_jobs"):
            result, structured = _subagent.pair_result(result)
            if (call.name == "subagent" and call.prepared and len(call.prepared) == 1
                    and not call.prepared[0].background):
                # * Display and replay see usage without adding telemetry to the provider tool result.
                metadata["usage"] = call.prepared[0].usage
                structured = dict(structured, usage=metadata["usage"])
            self.journal("tool_result", tool=call.name, result=structured, call_id=call.call_id)
        if append_result:
            item = self.provider.tool_result(call.provider_id, result)
            if call.name == "bash_jobs":
                self.bash_jobs.stage(call.display_args.get("action"), structured, item)
            self._insert_result(item)
        self.observe("tool_end", name=call.name, args=call.display_args, result=result, call_id=call.call_id,
                     cancelled=cancelled, **metadata)
        return result

    def _insert_result(self, item: dict[str, Any], image: dict[str, Any] | None = None) -> None:
        # * Keep every result in the call group contiguous, even across mid-turn transcript edits.
        index = len(self.items)
        if self._first_image is not None:
            index = next((i for i in range(index - 1, -1, -1) if self.items[i] is self._first_image), index)
        if image is None:
            self.items.insert(index, item)
        else:
            if self._first_image is None:
                self._first_image = image
            # * A single slice publishes the confirmation and its image together.
            self.items[index:] = [item, *self.items[index:], image]

    def _close_interrupted_calls(self) -> None:
        for call_id in self.provider.open_calls(self.items):
            self._insert_result(self.provider.tool_result(call_id, "[interrupted by the user before this finished]"))

    def _run_image_tool(self, call: _ToolCall) -> None:
        error = call.error
        if _subagent.tools_disabled():
            error = "view_image: tools are disabled for this process; nothing was run"
        if not error:
            try:
                cwd = self.cfg.get("workdir") or (os.getcwd() if os.name == "nt" else "/app")
                path = call.args["path"]
                limit = int(self.cfg.get("image_max_bytes") or 4_000_000)
                data, metadata = _imagetool.read(Path(cwd) / path, limit)
                part = image_part(data)
                if part is None:
                    raise ValueError("unsupported image format")
                image = self.provider.user([{"type": "input_text", "text": f"[harness] view_image {path}"}, part])
                result = _imagetool.summary(path, metadata)
            except (OSError, ValueError, TypeError, OverflowError) as exc:
                error = f"view_image: {exc}"
        if error:
            self.journal("tool_error", tool=call.name, error=error[:3000], call_id=call.call_id)
            self._tool_end(call, error, ok=False)
            return
        self._insert_result(self.provider.tool_result(call.provider_id, result), image)
        self.journal("tool_result", tool=call.name, ok=True, call_id=call.call_id, **metadata)
        self._tool_end(call, result, append_result=False, ok=True)

    def _run_file_tool(self, call: _ToolCall) -> BaseException | None:
        stop = None
        error = call.error
        if _subagent.tools_disabled():
            error = f"{call.name}: tools are disabled for this process; nothing was run"
        elif not self.cfg["file_tools"]["enabled"]:
            error = f"{call.name}: file tools are disabled; nothing was run"
        if not error:
            try:
                limit = int(self.cfg.get("tool_output_max_chars") or 40000)
                gate = self.tools_gate
                while gate is not None and not gate.wait(0.2):
                    self._check_cancel()
                self._check_cancel()
                cwd = self.cfg.get("workdir") or (os.getcwd() if os.name == "nt" else "/app")
                with self.subagent_activity(Path(cwd) / call.args["path"]):
                    details = _filetools.run(call.name, call.args, Path(cwd), self._check_cancel)
            except (Cancelled, KeyboardInterrupt) as exc:
                error, stop = f"{call.name}: interrupted", exc
            except (ValueError, OSError, RuntimeError, TypeError, OverflowError) as exc:
                error = f"{call.name}: {exc}"
        if error:
            details = dict(path=call.display_args.get("path", ""), added=0, removed=0, diff="", summary=error,
                           status="cancelled" if stop is not None else "error", error=error)
        elif details["diff"] and 0 < limit < len(details["summary"]) + 1 + len(details["diff"]):
            # * Keep the summary visible, even when the configured limit is shorter than the path.
            limit = max(1, limit - len(details["summary"]) - 1)
            output = self.out_dir / f"edit-{uuid.uuid4().hex}.txt"
            try:
                with self.subagent_jobs.workspace.artifact(output):
                    _atomicfile.write_bytes(output, (details["summary"] + "\n" + details["diff"]).encode("utf-8"))
            except OSError:
                # * The edit has already committed. A logging failure must not invite a retry.
                details["summary"] += " (could not save full diff)"
                details["diff"] = truncate_middle(details["diff"], limit, None)
            else:
                details["diff"] = truncate_middle(details["diff"], limit, str(output))
        result = details["summary"] + ("\n" + details["diff"] if details["diff"] else "")
        self.journal("tool_error" if error else "tool_result", tool=call.name, call_id=call.call_id, **details)
        self._tool_end(call, result, cancelled=stop is not None, **details)
        return stop

    def _checkpoint_end(self, call: _ToolCall, details: dict[str, Any], *, append_result: bool = True,
                        **sizes: int | None) -> None:
        ok = details["status"] != "error"
        self.journal("tool_result" if ok else "tool_error", tool=call.name, call_id=call.call_id, ok=ok,
                     **details, **sizes)
        self._tool_end(call, details["summary"], append_result=append_result, ok=ok, **details)

    def _run_checkpoint_tool(self, call: _ToolCall) -> _Checkpoint | None:
        error = call.error
        if _subagent.tools_disabled() or not self.cfg["checkpoint_tool"]["enabled"]:
            error = "checkpoint is disabled"
        elif self.edited_pending:
            error = "the API must accept the pending transcript edit before checkpointing"
        if not error:
            try:
                provider = self.provider.name
                origins = self.meta["user_origins"]
                needed = Counter(origins["digests"])
                # * A steered user message can already be registered while still in the unsaved tail.
                if needed - _user_counts(self.items, provider):
                    raise ValueError("original user messages are missing or changed")
                prefix = _checkpointtool.build_prefix(
                    self.items[:self.saved_len], call.args.get("keep_recent_turns", 0), complete=origins["complete"],
                    is_original=lambda item: user_digest(item, provider) in needed)
                tail = self.items[self.saved_len:]
                _checkpointtool.validate_pairs([*tail, self.provider.tool_result(call.provider_id, "")])
                if needed - _user_counts(prefix + tail, provider):
                    raise ValueError("checkpoint would lose original user messages")
                return _Checkpoint(call, prefix)
            except (ValueError, TypeError, RecursionError) as exc:
                error = str(exc)
        self._checkpoint_end(call, _checkpointtool.receipt(error=error))
        return None

    def _turn_notes(self, *, checkpoint: bool = False) -> None:
        self.flush_notes()
        if checkpoint:
            self.context_est = _compaction.context_tokens(self)
        if self.cfg.get("status_line", True):
            self.append_note(self.status_line())

    def _checkpoint_sizes(self, original: list[dict[str, Any]], before: int, after: int) -> dict[str, int]:
        try:
            # * The current tool pair, steering and notes belong to both snapshots, including after a later edit.
            old = self._history_size(original[:before] + self.items[after:], self.provider.name)
            new = self._history_size(self.items, self.provider.name)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError, OverflowError):
            # * A diagnostic failure after publication leaves a valid checkpoint with no recorded estimate.
            return {}
        return dict(tokens_before=_unscaled_tokens(old), tokens_after_est=_unscaled_tokens(new),
                    chars_before=old[0], chars_after=new[0], images_before=old[1], images_after=new[1])

    def _apply_checkpoint(self, plan: _Checkpoint) -> bool:
        """Publish the shorter history and the current pair together, or leave the saved prefix intact."""
        before = self.saved_len
        removed = before - len(plan.prefix)
        try:
            # * Check the actual bytes before replacement. The normal edit loader adopts a competing edit on failure.
            raw = (self.h / "transcript.json").read_bytes()
            if sha(raw) != self.transcript_sha or self.edited_pending:
                raise ValueError("checkpoint aborted because a concurrent manual edit to transcript.json took priority")
            if removed:
                self.bash_jobs.confirm_before_conversion()
                if not self._last_good.exists():
                    write_json(self._last_good, {"items": self.items[:before]})
        except (OSError, ValueError, RecursionError) as exc:
            self._checkpoint_end(plan.call, _checkpointtool.receipt(error=str(exc)))
            return False
        details = _checkpointtool.receipt(removed)
        if not removed:
            self._checkpoint_end(plan.call, details)
            return False
        self.keepalive.invalidate()
        original, notes, estimate = self.items, self.notes, self.context_est
        self.items = plan.prefix + original[before:]
        self._insert_result(self.provider.tool_result(plan.call.provider_id, details["summary"]))
        self.edited_pending = True
        self._snapshot_origins()
        try:
            self._turn_notes(checkpoint=True)
            self.save_transcript(good=False, checkpoint=True)
        except (OSError, ValueError, RecursionError) as exc:
            # * A failed atomic replacement must not leak the draft into a later ordinary save.
            self.items, self.notes, self.context_est = original, notes, estimate
            self.edited_pending = self.meta["transcript_edit_pending"] = False
            self.meta.pop("rollback_user_origins", None)
            self._checkpoint_end(plan.call, _checkpointtool.receipt(error=str(exc)))
            return False
        self.request_ends = []
        self.meta.pop("compaction_usage", None)
        self.save_meta()
        self.trace.edit(self.meta["turn"], "checkpoint", original[:before], plan.prefix)
        sizes = self._checkpoint_sizes(original, before, len(plan.prefix))
        self._checkpoint_end(plan.call, details, append_result=False, **sizes)
        return True

    def _run_todo_tool(self, call: _ToolCall) -> None:
        error = call.error if self.todo_enabled else "todo is disabled"
        if not error:
            try:
                owned = self._foreground_owner == threading.get_ident()
                with contextlib.nullcontext() if owned else self._session_lock():
                    todos = _todotool.run(self.h, call.args)
            except (OSError, ValueError, SessionBusy) as exc:
                error = f"todo: {exc}"
        if error:
            receipt = {"status": "error", "error": error[:3000]}
            result = receipt
        else:
            receipt = {"status": "ok", "count": len(todos)}
            if call.args["action"] in ("read", "list"):
                result = {**receipt, "todos": todos}
            else:
                # * A subsequent tool in the same reply must not warm the old plan's prefix.
                self.keepalive.invalidate()
                self.meta["todos_preserved"] = False
                self._refresh_todo_prompt(committed=todos, publish=True)
                result = receipt
        details = {"ok": not error, "summary": json.dumps(receipt, ensure_ascii=False), **receipt}
        self.journal("tool_error" if error else "tool_result", tool=call.name, call_id=call.call_id, **details)
        self._tool_end(call, json.dumps(result, ensure_ascii=False), **details)

    def _run_tool(self, call: _ToolCall) -> BaseException | _Checkpoint | None:
        self._tool_start(call)
        if call.name == "todo":
            self._run_todo_tool(call)
            return None
        if call.name == "checkpoint":
            return self._run_checkpoint_tool(call)
        if call.name == "view_image":
            self._run_image_tool(call)
            return None
        if call.name in _filetools.NAMES:
            return self._run_file_tool(call)
        result = error = call.error
        stop = None
        if result is None:
            warming = None
            try:
                if _subagent.tools_disabled() and call.name not in ("subagent", "subagent_jobs"):
                    result = error = f"{call.name}: tools are disabled for this process; nothing was run"
                elif call.name == self.command_tool:
                    warming = self.keepalive.start_tools()
                    try:
                        self._shell_call.current = call
                        result = self.tool_bash(call.args, call.number)
                    finally:
                        self._shell_call.current = None
                elif call.name == "subagent":
                    if not call.args.get("background"):
                        warming = self.keepalive.start_tools()
                    if call.prepared is None:
                        call.prepared = _subagent.prepare(self, call.args)
                    result = _subagent.run(self, call.args, call.call_id, Cancelled, prepared=call.prepared)
                elif call.name == "subagent_jobs":
                    if call.args["action"] == "wait" and call.args.get("timeout_s") != 0:
                        warming = self.keepalive.start_tools()
                    result = self.subagent_jobs.tool(call.args)
                    if self._cancel.is_set():
                        stop = Cancelled()
                elif call.name == "bash_jobs":
                    if not self.cfg["bash_jobs"]["enabled"]:
                        result = error = "bash_jobs is disabled for this session"
                    else:
                        if call.args["action"] == "wait" and call.args.get("timeout_s") != 0:
                            warming = self.keepalive.start_tools()
                        result = self.bash_jobs.tool(call.args, defer=True)
                        if self._cancel.is_set():
                            stop = Cancelled()
                else:
                    result = error = f"unknown tool {call.name}"
            except _subagent.Interrupted as exc:
                result, stop = exc.result, exc.stop
            except (Cancelled, KeyboardInterrupt):
                # A shell stop stays an open call. A synthetic result would replay as finished and hide crash repair.
                raise
            except Exception as exc:  # noqa: BLE001
                result = error = f"{call.name}: the tool call failed ({exc.__class__.__name__}: {exc})"
            finally:
                self.keepalive.stop_tools(warming)
        if error is not None and call.name == "bash_jobs":
            result = json.dumps({"status": "error", "reason": str(error)[:3000]}, ensure_ascii=False)
        elif error is not None and call.name not in ("subagent", "subagent_jobs"):
            self.journal("tool_error", tool=call.name, error=error[:3000], call_id=call.call_id)
        self._tool_end(call, result, cancelled=stop is not None)
        return stop

    def _run_subagent_wave(self, wave: list[_ToolCall]) -> BaseException | None:
        for call in wave:
            self._tool_start(call)
        requests = [(call.call_id, call.args, call.prepared) for call in wave if call.prepared is not None]
        assert len(requests) == len(wave)
        results: dict[int, str] = {}

        def publish(index: int, result: str, cancelled: bool) -> None:
            results[index] = self._tool_end(wave[index], result, cancelled=cancelled, append_result=False)

        warming = self.keepalive.start_tools()
        try:
            stop = self.subagent_jobs.foreground(requests, publish)
        finally:
            self.keepalive.stop_tools(warming)
        # * Live ends can arrive in completion order. Provider tool results follow the request order.
        for i, call in enumerate(wave):
            self._insert_result(self.provider.tool_result(call.provider_id, results[i]))
        return stop

    def _run_tools(self, calls: list[dict[str, Any]]) -> _Checkpoint | None:
        try:
            return self._run_tool_series(calls)
        except (Cancelled, KeyboardInterrupt):
            if self._first_image is not None:
                self.load_transcript_if_edited(when="mid-turn")
                self._close_interrupted_calls()
                self.flush_notes()
                self.save_transcript()
                self.save_meta()
            raise
        except BaseException:
            if self._first_image is not None:
                self.load_transcript_if_edited(when="mid-turn")
                self.save_transcript(good=False)
                self.save_meta()
            raise
        finally:
            self._first_image = None

    def _run_tool_series(self, calls: list[dict[str, Any]]) -> _Checkpoint | None:
        cursor = 0
        barrier = -1
        while cursor < len(calls):
            self._check_cancel()
            first = self._read_tool_call(cursor + 1, calls[cursor])
            if first.name == "checkpoint" and len(calls) != 1:
                first.error = "invoke checkpoint alone, without any other tool calls in the same response"
            cursor += 1
            wave = [first]
            if first.number - 1 != barrier and self._parallel_subagent(first):
                while cursor < len(calls):
                    next_call = self._read_tool_call(cursor + 1, calls[cursor])
                    if not self._parallel_subagent(next_call):
                        barrier = cursor
                        break
                    wave.append(next_call)
                    cursor += 1
            if len(wave) == 1:
                stop = self._run_tool(first)
                if isinstance(stop, _Checkpoint):
                    return stop
            else:
                stop = self._run_subagent_wave(wave)
            if stop is not None:
                if self._first_image is not None:
                    raise stop
                self.load_transcript_if_edited(when="mid-turn")
                self.flush_notes()
                self.save_transcript()
                self.save_meta()
                raise stop

    def run_turn(self, interactive: bool = False) -> tuple[str, str]:
        """Call the model and run its tools until the turn ends; returns (status, summary). A turn ends when the model
        replies without a tool call (summary = the reply; status "done" headless, "replied" interactive) or a stop
        condition is reached."""
        completed = False
        self._failed_request = False
        self._overload_waits = []
        self._keepalive_in_turn = True
        try:
            status, summary = self._run_turn(interactive)
            if status != "replied":
                # * Headless runs have no continuing owner to receive or stop command trees.
                self.bash_jobs.drain(cancel=True)
                self.drain_subagents(cancel=status != "done")
                self._check_cancel()
            completed = status == "replied" and self.keepalive_idle
            return status, summary
        except BaseException:
            self.drain_background_jobs(cancel=True)
            raise
        finally:
            self._overload_waits = None
            self._keepalive_in_turn = False
            self._keepalive_reply = self._keepalive_wire = self._keepalive_policy = None
            if not completed:
                self.keepalive.invalidate()

    def _run_turn(self, interactive: bool) -> tuple[str, str]:
        if self._run_started is None:
            self._run_started = monotonic()
        # Keep session-wide turn numbers while giving each run its own loop budget.
        start_turn = self.meta["turn"]
        retry = self._prepared_retry is not None
        reopen = True
        empty_replies = 0
        progress = _progress.Reminder() if self.cfg.get("progress_updates") is True else None
        overflow_compacted = False
        while True:
            m = self.meta
            if m["turn"] - start_turn >= int(self.cfg.get("max_turns") or 10**9):
                return "stopped_max_turns", f"max_turns={self.cfg.get('max_turns')} reached"
            if self.cfg.get("max_cost_usd") and m["cost_usd"] >= float(self.cfg["max_cost_usd"]):
                return "stopped_max_cost", f"max_cost_usd={self.cfg.get('max_cost_usd')} reached"
            self._check_cancel()
            # * The failed request already includes its delivered messages, notices and compaction.
            if not retry:
                self.load_transcript_if_edited()
                self.flush_notes()
            pending = [] if retry else self.take_pending_with_meta()
            for text, images, meta in pending:
                self.items.append(self._human_message(text, images))
                self.journal("user", text=text, queued=True, images=len(images), **meta)
                self.observe("delivered", text=text, images=images)
            if pending:
                self.save_transcript()
                self.save_meta()
            m["turn"] += 1
            # * Budget the same system prefix that the main request uses, even after a tool or a lease handoff.
            self._refresh_todo_prompt()
            if not retry and not overflow_compacted:
                self.compact_context()
            if self.cfg.get("max_cost_usd") and m["cost_usd"] >= float(self.cfg["max_cost_usd"]):
                return "stopped_max_cost", f"max_cost_usd={self.cfg.get('max_cost_usd')} reached"
            if not retry and progress is not None:
                note = progress.continuation(self.has_background_jobs())
                if note:
                    self.append_note(note)
                    self.journal("progress_reminder", count=progress.sent)
                    self.save_transcript()
            if not retry:
                self.subagent_jobs.deliver(reopen=reopen)
                if not _subagent.tools_disabled():
                    self.bash_jobs.deliver(reopen=reopen)
                reopen = False
            first_retry, retry = retry, False
            try:
                self.observe("model_call", turn=m["turn"])
                with self._with_edit_report(retry=first_retry):
                    enabled = _compaction.settings(self.cfg)["enabled"]
                    checkpoint = _compaction.usage_checkpoint(self) if enabled else None
                    resp = self.call_model()
            except ModelError as exc:
                # An effort validation error cannot be repaired by rewriting the conversation or dropping thinking.
                if exc.status == 400 and re.search(r"\beffort\b|\breasoning_effort\b", exc.body, re.I):
                    self._failed_request = True
                    return "error", self.failure_text(exc)
                if _compaction.overflow(exc):
                    if not overflow_compacted and self.compact_context(force=True):
                        overflow_compacted = True
                        continue
                    window = f" of {int(self.cfg['context_window']):,}" if self.cfg.get("context_window") else ""
                    return "context_full", (f"the context no longer fits the model's window{window} tokens "
                                            f"(last request: {m['last_context_tokens']:,} tokens before this turn)")
                if self.edited_pending and exc.rejects_transcript_edit() and self._last_good.is_file():
                    # * The rejection applies only to the submitted revision. Validate a newer edit separately.
                    if self.load_transcript_if_edited(when="mid-turn"):
                        continue
                    self.items = json.loads(self._last_good.read_text(encoding="utf-8"))["items"]
                    self.meta["user_origins"] = m.pop("rollback_user_origins", m["user_origins"])
                    m.pop("pending_edit_report", None)
                    self.context_est = None
                    reason = f"HTTP {exc.status}" if exc.status in (400, 422) else "stream validation"
                    self.append_note(f"[harness] the API rejected your edited transcript ({reason}); "
                                     "the last accepted transcript was restored.")
                    self.journal("transcript_revert", error=reason)
                    self.edited_pending = False
                    self.save_transcript()
                    self.save_meta()
                    continue
                if exc.status == 400 and UNPAIRED.search(exc.body) and self.repair_tool_pairs():
                    continue
                image_rejected = ((exc.status in (400, 422)
                                   and (re.search(r"\b(?:image|vision|multimodal)\b", exc.body, re.I)
                                        or image_input_error(exc.body)))
                                  or (exc.status == 200 and image_input_error(exc.body)))
                if image_rejected and self._strip_images():
                    # A rejected image part poisons every later request, including crash resumes: drop the attachments
                    # and keep going rather than losing the run.
                    # strip_images already leaves the existing rejection marker in place of each image.
                    if exc.status in (400, 422):
                        self.append_note(f"[harness] the API rejected an attached image (HTTP {exc.status}), "
                                         "so every image attached so far was removed from your transcript. "
                                         "Inspect such files with bash before viewing them.")
                    self.journal("image_strip", error=f"HTTP {exc.status}")
                    self.save_transcript()
                    self.save_meta()
                    continue
                if (exc.status == 400 and re.search(r"reasoning|encrypted|thinking|signature|thought", exc.body, re.I)
                        and self.provider.strip_reasoning(self.items)):
                    # Encrypted reasoning only verifies for the model that produced it, e.g. after /model.
                    self.append_note("[harness] the API rejected earlier reasoning items (HTTP 400), so "
                                     "they were removed from your transcript. Error: " + exc.body[:1000])
                    self.journal("reasoning_strip", error=exc.body[:1000])
                    self.save_transcript()
                    self.save_meta()
                    continue
                if exc.code == USAGE_LIMIT_CODE:
                    return "stopped_usage_limit", ("Usage limit reached on your ChatGPT plan (or on Freehand's share "
                                                   f"of it). Manage usage: {_auth.USAGE_URL}")
                if exc.code == "context_length_exceeded" or re.search(
                        r"context (length|window)|maximum context|prompt is too long|input token count.*exceeds|"
                        r"exceeded the model's context size",
                        exc.body, re.I):
                    window = f" of {int(self.cfg['context_window']):,}" if self.cfg.get("context_window") else ""
                    return "context_full", (f"the context no longer fits the model's window{window} tokens "
                                            f"(last request: {m['last_context_tokens']:,} tokens before this turn)")
                self._failed_request = True
                return "error", self.failure_text(exc)
            except _auth.NeedLogin as exc:
                return "error", f"{exc}"
            accepted_edit = self.edited_pending
            self.edited_pending = False      # the API accepted what we sent
            m.pop("rollback_user_origins", None)
            steering = self.steered(list(resp["_steered"])) if resp.get("_steered") else []
            if accepted_edit or steering:
                # * A tool can edit history before the next save. Unfinished calls never belong in rollback.
                write_json(self._last_good, {"items": [*self.items, *steering]})
            self.account(resp)
            overflow_compacted = False
            if checkpoint is not None:
                self.meta["compaction_usage"] = {**checkpoint, "tokens": m["last_context_tokens"]}
            refused = self.handle_refusal(resp)
            if refused:
                # * A refused response discards model output, but accepted steering is still human input.
                self.items.extend(steering)
                self.save_transcript()
                self.save_meta()
                return "stopped_refusal", refused
            new_items, calls, reply = self.provider.digest(resp, bool(self.cfg.get("keep_reasoning_items", True)))
            if not calls and not reply.strip() and resp.get("status") != "incomplete":
                # A completed API request can still contain no answer. Retry without adding empty assistant turns
                # or extra harness notes to the context; the trace and usage keep every attempt.
                empty_replies += 1
                self.items.extend(item for item in new_items if item.get("role") == "user")
                self.save_transcript()
                self.save_meta()
                if empty_replies >= 3:
                    return "error", ("the model returned no assistant text or tool calls in 3 consecutive responses; "
                                     "no final answer was received")
                self.log(f"model returned no assistant text or tool calls; retrying in {RETRY_DELAY_S:g}s "
                         f"({empty_replies}/2)")
                self.observe("retry", reason="the model sent an empty reply", status=None, wait_s=RETRY_DELAY_S,
                             attempt=empty_replies, max_retries=2, layer="empty")
                self._sleep(RETRY_DELAY_S)
                continue
            empty_replies = 0
            if progress is not None:
                progress.observe(reply)
            self.items.extend(new_items)
            if resp.get("status") == "incomplete":
                self.notes.append(f"[harness] the model response was cut off: "
                                  f"{json.dumps(resp.get('incomplete_details'))}")
            if reply:
                self.journal("assistant", text=reply)
            if resp.get("input_transformations"):        # Anthropic: thinking blocks the API dropped (e.g. after edits)
                self.journal("input_transformations", entries=resp["input_transformations"])
            if calls or resp.get("status") != "incomplete":
                self._retain_keepalive(resp, "tools" if calls else "idle")
            with progress.tool_work(self.has_background_jobs) if progress is not None else contextlib.nullcontext():
                plan = self._run_tools(calls)
            if plan is None or not self._apply_checkpoint(plan):
                self.load_transcript_if_edited(when="mid-turn")
                self._turn_notes()
                # * A rejected or empty checkpoint stays in the unsaved tail until the next normal save.
                # * Accepted steering and other tools still require their ordinary durable delivery.
                if steering or len(calls) != 1 or calls[0].get("name") != "checkpoint":
                    self.save_transcript()
                    self.save_meta()
            self.log(self.status_line()[10:] + f" | {len(calls)} tool calls | {len(self.items)} items")
            # A reply cut off by the output limit is not the model's decision to stop: it gets another call.
            if not calls and resp.get("status") != "incomplete":
                return ("replied" if interactive else "done"), reply


def main() -> int:
    agent = Agent()
    try:
        return agent.run()
    except SystemExit:
        raise
    except SessionBusy as exc:
        # Another process owns the session. Its files are current; this process loaded nothing to save.
        agent.log(f"not started: {exc}")
        return 2
    except BaseException:  # noqa: BLE001
        tb = traceback.format_exc()
        agent.log("crash:\n" + tb)
        agent.meta["status"] = "error"
        agent.meta["crashes"] += 1
        agent.meta["finish_summary"] = "harness process crashed; see .state/last_error.txt"
        if agent.state_loaded:
            try:
                agent.save_transcript(good=False)
                agent.save_meta()
            except Exception:  # noqa: BLE001
                pass
        (agent.state_dir / "last_error.txt").write_text(tb, encoding="utf-8")
        return 1


if __name__ == "__main__":
    sys.exit(main())
