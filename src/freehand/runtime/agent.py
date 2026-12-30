#!/usr/bin/env python3
"""Freehand runtime: one ReAct loop; the model decides everything else, including what stays in its context.

A run lives in a session directory, $FREEHAND_SESSION (default /freehand):

  prompt.md         system prompt; loaded once at startup
  config.json       runtime settings; loaded at startup, with optional tools refreshed between user turns
  task.md           the task statement (first user message)
  todos.json        the optional session plan, kept across compaction and rewinds
  checkpoints.json  named memory blocks, included in context on explicit checkpoint compaction
  transcript.json   the input items sent to the model, rewritten after every turn; an edited file replaces the in-memory
                    transcript before the next call (reverted, with the error shown, if the API rejects it)
  src/              this code when the runtime is copied into a container; edits are not reloaded
  log/              journal.jsonl (every call/tool/note), harness.log, outputs/ (full tool outputs), result.md

The call trace (every request as sent, every outcome, every context edit: calltrace.py) is kept outside this tree, in
calltrace.trace_dir(root), where the model does not look for the context it removed.
  .state/           meta.json (counters, hashes), transcript.last_good.json, last_error.txt

Standard library only, Python 3.12+. Harbor copies this runtime into task containers without the installed package.
"""
from __future__ import annotations

import contextlib
import copy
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
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator

try:                                   # imported as freehand.runtime.agent
    from . import attachments as _attachments
    from . import atomicfile as _atomicfile
    from . import auth as _auth
    from . import bash_jobs as _bash_jobs
    from . import checkpoint_store as _checkpoint_store
    from . import checkpoint_summaries as _checkpoint_summaries
    from . import checkpointtool as _checkpointtool
    from . import cliff as _cliff
    from . import content as _content
    from . import context_updates as _context_updates
    from . import errors as _errors
    from . import filelock as _filelock
    from . import filetools as _filetools
    from . import keepalive as _keepalive
    from . import keepalive_request as _keepalive_request
    from . import prompt_cache as _prompt_cache
    from . import route_policy as _route_policy
    from . import legacy as _legacy
    from . import loop as _loop
    from . import manual_images as _manual_images
    from . import message_ids as _message_ids
    from . import model_pricing as _model_pricing
    from . import payload as _payload
    from . import providers as _providers
    from . import repetition as _repetition
    from . import rolling as _rolling
    from . import routes as _routes
    from . import compaction as _compaction
    from . import progress as _progress
    from . import session_history as _session_history
    from . import shellenv as _shellenv
    from . import winshell as _winshell
    from . import calltrace as _trace
    from . import subagent as _subagent
    from . import subagent_jobs as _subagent_jobs
    from . import subagent_progress as _subagent_progress
    from . import subagent_usage as _subagent_usage
    from . import timers as _timers
    from . import todotool as _todotool
    from . import tool_dispatch as _tool_dispatch
    from . import tools_registry as _tools_registry
    from . import user_origins as _user_origins
except ImportError:                    # run as a script (container mode): its own directory holds the siblings
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import attachments as _attachments
    import atomicfile as _atomicfile  # noqa: E402
    import auth as _auth  # noqa: E402
    import bash_jobs as _bash_jobs
    import checkpoint_store as _checkpoint_store
    import checkpoint_summaries as _checkpoint_summaries
    import checkpointtool as _checkpointtool
    import cliff as _cliff
    import content as _content
    import context_updates as _context_updates
    import errors as _errors
    import filelock as _filelock  # noqa: E402
    import filetools as _filetools
    import keepalive as _keepalive  # noqa: E402
    import keepalive_request as _keepalive_request  # noqa: E402
    import prompt_cache as _prompt_cache  # noqa: E402
    import route_policy as _route_policy
    import legacy as _legacy
    import loop as _loop
    import manual_images as _manual_images
    import message_ids as _message_ids
    import model_pricing as _model_pricing
    import payload as _payload
    import providers as _providers  # noqa: E402
    import repetition as _repetition
    import rolling as _rolling
    import routes as _routes
    import compaction as _compaction  # noqa: E402
    import progress as _progress  # noqa: E402
    import session_history as _session_history
    import shellenv as _shellenv  # noqa: E402
    import winshell as _winshell  # noqa: E402
    import calltrace as _trace  # noqa: E402
    import subagent as _subagent  # noqa: E402
    import subagent_jobs as _subagent_jobs
    import subagent_progress as _subagent_progress
    import subagent_usage as _subagent_usage
    import timers as _timers
    import todotool as _todotool
    import tool_dispatch as _tool_dispatch
    import tools_registry as _tools_registry
    import user_origins as _user_origins

if os.name == "nt":
    if __package__:
        from . import winprocess as _winprocess
    else:
        import winprocess as _winprocess
# Re-exported: the stream helpers live with the providers.
StreamFailure, StreamInterrupted = _providers.StreamFailure, _providers.StreamInterrupted
iter_sse, read_stream = _providers.iter_sse, _providers.read_stream
image_mime = _providers.image_mime
# Re-exported registry and tool-call types keep the historical agent module surface.
COMMAND_TOOLS = _tools_registry.COMMAND_TOOLS
VANILLA_TOOLS = _tools_registry.VANILLA_TOOLS
apply_vanilla = _tools_registry.apply_vanilla
tool_specs = _tools_registry.tool_specs
_tool_specs = _tools_registry._tool_specs
TOOLS = _tools_registry.TOOLS
REQUIRED_ARGS = _tools_registry.REQUIRED_ARGS
NO_RESULT = _tools_registry.NO_RESULT
UNPAIRED = _tools_registry.UNPAIRED
invalid_arguments = _tools_registry.invalid_arguments
_ToolCall = _tool_dispatch._ToolCall
_Checkpoint = _tool_dispatch._Checkpoint

VERSION = "0.1.5"
H = Path(os.environ.get("FREEHAND_SESSION", "/freehand"))
RUNTIME_DIR = Path(__file__).resolve().parent
RETRY_DELAY_S = 0.2
CONNECTION_RETRY_DELAY_S = 5.0
OVERLOAD_DELAYS_S = (30, 90, 180)
OVERLOAD_BUDGET_S = 900
OVERLOAD_SIGNALS = _errors.OVERLOAD_SIGNALS
NETWORK_ERRORS = _errors.NETWORK_ERRORS
_ABORT_ERRORS = (OSError, StreamInterrupted, http.client.IncompleteRead)
NON_RETRYABLE_CODES = _errors.NON_RETRYABLE_CODES
USAGE_LIMIT_CODE = _errors.USAGE_LIMIT_CODE
HEADLESS_FAILURES = ("error", "stopped_usage_limit", "payload_too_large")
# * Pricing tables and model-name lookup live in model_pricing; names stay on this facade.
_per_million = _model_pricing._per_million
LONG_CONTEXT_ABOVE = _model_pricing.LONG_CONTEXT_ABOVE
KEEPALIVE_PRICE_HOSTS = _model_pricing.KEEPALIVE_PRICE_HOSTS
PRICING = _model_pricing.PRICING
cached_pricing = _model_pricing.cached_pricing
base_model = _model_pricing.base_model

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
    "subagent": json.loads(json.dumps(_subagent.DEFAULT_SUBAGENT)),
    "file_tools": dict(_filetools.DEFAULTS),
    "checkpoint_tool": dict(_checkpointtool.DEFAULTS),
    "todo_tool": dict(_todotool.DEFAULTS),
    "timer_tool": dict(_timers.DEFAULTS),
    "session_history": dict(_session_history.DEFAULTS),
    "retry_budget_s": None,
    "request_max_retries": 4,
    "stream_max_retries": 5,
    "overload_max_retries": len(OVERLOAD_DELAYS_S),
    "unbounded_connection_retries": True,
    "stream_idle_timeout_ms": 300000,
    "_doc": {
        "model": "logical model name sent to the API (the proxy at api_base maps it to deployments)",
        "api_base": "OpenAI-compatible Responses API base URL including the version; POST {api_base}/responses",
        "provider": "openai-responses | openai-chat: the API and the native format of transcript.json",
        "api_key_env": "environment variable holding the API key; unset = no key (e.g. behind a proxy)",
        "auth": "auto | chatgpt | api_key | none: auto uses the ChatGPT sign-in for OpenAI when available, "
                "otherwise the configured API key",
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
        "subagent": "optional AgentRelay delegation (enabled false, auto_background true). Unknown keys are kept",
        "file_tools": "enable UTF-8 file tools; read_tools controls root read_file, grep and glob (both default true)",
        "checkpoint_tool": "enable model-requested checkpoints that retain original user messages (default true)",
        "todo_tool": "enable a persistent plan for this session (default true)",
        "timer_tool": "enable one-shot reminders and deadlines during active turns (default true)",
        "session_history": "enable read-only searches and original message retrieval in this session (default true)",
    },
}




# ----------------------------------------------------------------------------------------------------------------- #
def now() -> float:
    return time.time()


def monotonic() -> float:
    return time.monotonic()


sha = _content.sha


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def json_bytes(data: Any) -> bytes:
    return (json.dumps(data, indent=1, ensure_ascii=False) + "\n").encode("utf-8")


def write_json(path: Path, data: Any, *, expected_sha: str | None = None) -> bytes:
    raw = json_bytes(data)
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


# * Image, transcript content and user-origin helpers live in content and user_origins.
image_part = _content.image_part
IMAGE_TOKENS_EST = _content.IMAGE_TOKENS_EST
text_size = _content.text_size
estimate_tokens = _content.estimate_tokens
estimate_from_sizes = _content.estimate_from_sizes
IMAGE_TYPES = _content.IMAGE_TYPES
TEXT_TYPES = _content.TEXT_TYPES
VIEW_LABEL_CHARS = _content.VIEW_LABEL_CHARS
_image_block = _content._image_block
image_payload = _content.image_payload
_image_identity = _content._image_identity
_classify_image = _content._classify_image
_sendable_items = _content._sendable_items
user_digest = _user_origins.user_digest
_user_counts = _user_origins._user_counts
user_origins = _user_origins.user_origins
_origin_status = _user_origins._origin_status


_image_parts = _content._image_parts
_images = _content._images
_added_images = _content._added_images
_image_report = _content._image_report
image_size = _content.image_size
_edit_tokens = _content._edit_tokens
viewed_images = _content.viewed_images
strip_image_parts = _content.strip_image_parts
strip_reasoning_items = _content.strip_reasoning_items
dev_message = _content.dev_message
user_message = _content.user_message
message_origin = _user_origins.message_origin
truncate_middle = _content.truncate_middle
_imagetool = _content._imagetool


def _unscaled_tokens(size: tuple[int, int]) -> int:
    """Estimate transcript tokens independently of prompt and tool overhead."""
    chars, images = size
    return (chars + 3) // 4 + images * IMAGE_TOKENS_EST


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
        self.stream_code = stream_code
        self.size_error = _errors.request_size(self)
        self.after_payload_retry = False
        signals = _error_signals(body)
        if isinstance(stream_code, str):
            signals.add(stream_code)
        self.terminal = self.payload_too_large or _non_retryable_code(self.code) or bool(signals & NON_RETRYABLE_CODES)
        self.policy_capacity = bool(signals & {"policy_capacity", "policy_capacity_unavailable"})
        self.overloaded = (not self.terminal and not self.policy_capacity and (status in (200, 429) or status >= 500)
                           and bool(signals & OVERLOAD_SIGNALS))
        self.retried_s = 0.0

    @property
    def payload_too_large(self) -> bool:
        # * A second 413 ends the media recovery even if the service changes its explanation.
        return self.size_error in ("payload", "media") or self.after_payload_retry and self.status == 413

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


# * Stateless error classifiers live in errors; retry delay and ModelError stay on this facade.
_non_retryable_code = _errors._non_retryable_code
image_input_error = _errors.image_input_error
_connection_problem = _errors._connection_problem
LOCAL_REFUSED_TRIES = _errors.LOCAL_REFUSED_TRIES
refused_here = _errors.refused_here
error_detail = _errors.error_detail
_innermost = _errors._innermost
connection_failure = _errors.connection_failure
network_error = _errors.network_error


def retry_delay(attempt: int) -> float:
    return RETRY_DELAY_S * 2 ** min(attempt, 32) * random.uniform(0.9, 1.1)


class Cancelled(Exception):
    """The person stopped the turn (Agent.cancel from another thread)."""


class SessionBusy(RuntimeError):
    """Another Freehand process is currently running a turn in this session directory."""


class SessionConfigError(ValueError):
    """The saved route cannot safely be used to append to the conversation."""


# ----------------------------------------------------------------------------------------------------------------- #
def plan_signs(cfg: dict[str, Any]) -> bool:
    """Explicit sign-in and automatic sign-in have the same provider and address restrictions."""
    if _legacy.unsupported(cfg) or not _providers.official_responses(cfg):
        return False
    mode = str(cfg.get("auth") or "auto")
    if mode != "auto":
        return mode == "chatgpt"
    env = cfg.get("api_key_env")
    if env and env != _providers.Responses.api_key_env and _providers.api_key(str(env)):
        return False
    return _auth.Store(_auth.home_path()).has_login()


cost_at_api_prices = _subagent_usage.cost_at_api_prices


def effective_command_shell(config: dict[str, Any]) -> str:
    """Resolve the actual command host even for snapshots shared between operating systems."""
    return config.get("command_shell", "bash") if os.name == "nt" else "bash"


def validate_session_config(data: dict[str, Any]) -> None:
    """Validate shared settings before migration and when loading a session snapshot."""
    _compaction.validate(data.get("compaction"))
    _imagetool.limits(data)
    if data.get("command_shell", "bash") not in ("bash", *_winshell.WINDOWS_COMMAND_SHELLS):
        raise ValueError("unknown command_shell")
    if "progress_updates" in data and type(data["progress_updates"]) is not bool:
        raise ValueError("progress_updates must be true or false")


def _session_flags(data: dict[str, Any]) -> dict[str, Any]:
    """Track only settings that another controller can commit between turns."""
    return {"next_question": data.get("next_question") is True,
            "progress_updates": data.get("progress_updates", DEFAULT_CONFIG["progress_updates"]),
            "compaction": data.get("compaction", DEFAULT_CONFIG["compaction"])}


class Agent:
    # Session metadata can retain an older version after an upgrade.
    user_agent = f"freehand/{VERSION}"

    def __init__(self, root: Path = H, *, keepalive_clock: Any = None, subagent_clock: Any = None) -> None:
        self.h = root
        self._run_started: float | None = None
        self._step_started: float | None = None
        self._resumed = False
        self._resume_timers_pending = False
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
                                    "timer_tool": dict(_timers.DEFAULTS),
                                    "session_history": dict(_session_history.DEFAULTS),
                                    "bash_jobs": dict(_bash_jobs.DEFAULTS)}
        apply_vanilla(self.cfg)
        self._stored_route = ""
        self._stored_flags = _session_flags(DEFAULT_CONFIG)
        self._config_stamp: tuple[int, int, int] | None = None
        self._config_loaded = False
        self._settings_models: str | None = None
        self._base_prompt = ""
        self._prompt_prefix = ""
        self._timer_prompt = False
        self.prompt: str = ""
        self.items: list[dict[str, Any]] = []
        self._first_image: dict[str, Any] | None = None
        self.transcript_sha: str = ""
        self.saved_len: int = 0             # number of items in the transcript.json we last wrote
        self.saved_bytes: int = 0           # its size
        self.edited_pending: bool = False   # an edited transcript has not yet been accepted by the API
        self._unverified_recovery = False
        self.context_est: int | None = None # the estimated context after an edit, until a request reports usage
        self.notes: list[str] = []          # harness notes queued for the next turn
        self.state_loaded = False           # start() has read the session's transcript and metadata
        self._saved_origins: dict[str, Any] | None = None
        # * A delegated session's directory UUID also identifies its metadata after an interrupted first turn.
        child_id = re.fullmatch(r"[0-9a-f]{32}", root.name) and (root / "session.json").is_file()
        self.meta: dict[str, Any] = {
            "user_origins": _user_origins.empty(complete=True),
            "turn": 0, "t0": now(), "status": "running", "finish_summary": None, "model_calls": 0,
            "input_tokens": 0, "cached_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0,
            "cost_usd": 0.0,
            "last_context_tokens": 0, "model_latency_s": 0.0, "throttle_waits": 0, "throttle_wait_s": 0.0,
            "ws_fallbacks": 0, "retry_waits": 0, "last_error_code": None, "last_error_status": None,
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
        self._journal_lock = threading.RLock()
        self._meta_lock = threading.Lock()
        self._keepalive_log_offset = 0
        self._keepalive_logged = ""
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
        self._checkpoint_id: str | None = None
        self.resume_context_change: tuple[str, str] | None = None
        self._prepared_retry: dict[str, Any] | None = None
        self._unreported_origins: str | None = None
        self._failed_request = False
        self._repetition = _loop.Repetition()
        self._turn_error: dict[str, str] = {}
        self._session_guard = threading.Lock()
        self._session_refs = 0
        self._session_stack = contextlib.ExitStack()
        self.subagent_jobs = _subagent_jobs.Manager(self, Cancelled, subagent_clock)
        self.bash_jobs = _bash_jobs.Manager(self)
        self.timers = _timers.Manager(self, lambda: now(), lambda: monotonic())
        self._steer: Any = None                        # while a steerable call runs: sends a message into it
        self.tools_gate: Any = None                    # an Event set once the files' snapshot is taken (see ui)
        self.steerable = False                         # set by an interface someone types into (see Responses)
        self._ws_off = False                           # the service refused WebSocket mode: HTTP for the session
        self._last_transport = "http"
        self._reasoning_items_in = 0
        self._continuation_reasoning: int | None = None
        self._retry_waited = 0.0
        self._pending_model_error: dict[str, Any] | None = None
        self._payload_retry = False
        self._inbox: list[tuple[str, list[dict[str, Any]]]] = []  # keep each message paired with its images
        self._inbox_meta: list[dict[str, Any]] = []
        self._returned_inbox: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []
        self._inbox_lock = threading.Lock()
        self.trace = _trace.Trace(_trace.trace_dir(root))   # what each call sent and got back; out of the model's view
        self._req: int | None = None                    # the request being sent in this attempt (trace number)
        self._summary = ""                              # the reasoning summary part being streamed
        self._compacting = False
        self._overload_waits: list[float] | None = None
        self._summary_request: Any = None
        self._main_usage: dict[str, Any] | None = None
        self.request_ends: list[int] = []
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
        self.read_only = False
        # * Process-scoped subagent policy, independent of legacy transcript-only read_only sessions.
        self.subagent_read_only = os.environ.get(_shellenv.ENV_SUBAGENT_READ_ONLY) == "1"
        depth = os.environ.get(_shellenv.ENV_SUBAGENT_DEPTH, "").strip()
        self._subagent_child = bool(re.fullmatch(r"[1-9][0-9]{0,8}", depth))
        self.keepalive = _keepalive.Manager(self.log_dir / "journal.jsonl", self.journal,
                                            lambda: self.observe("keepalive"), clock=keepalive_clock,
                                            on_ledger=self._sync_keepalive)
        self.keepalive_idle = False
        self._in_turn = False
        self._keepalive_wire: tuple[dict[str, Any], str, dict[str, str]] | None = None
        self._keepalive_policy: _keepalive.Policy | None = None
        self._keepalive_reply: tuple[int, float, str | None, str] | None = None

    @property
    def command_shell(self) -> str:
        return effective_command_shell(self.cfg)

    @property
    def command_tool(self) -> str:
        return "powershell" if self.command_shell in _winshell.POWERSHELLS else self.command_shell

    def _tool_allowed(self, name: str) -> bool:
        return _route_policy.tool_allowed(_route_policy.env_allowed_tools(), name, _tools_registry.COMMAND_TOOLS)

    @property
    def tools(self) -> list[dict[str, Any]]:
        if _subagent.tools_disabled():
            return []
        allow = _route_policy.env_allowed_tools()
        background = self.cfg["bash_jobs"]["enabled"] and self._tool_allowed("bash_jobs")
        subagent_specs = ([spec for spec in (_subagent.tool_spec(self), _subagent.jobs_spec())
                           if _route_policy.tool_allowed(allow, spec["name"])]
                          if _subagent.available(self) else None)
        return _tools_registry.compose_session_tools(
            self.user, self.command_shell, background_capable=background, subagent_specs=subagent_specs,
            file_tools=self.file_tool_names,
            checkpoint_tool=self.cfg["checkpoint_tool"]["enabled"] and self._tool_allowed("checkpoint"),
            todo_tool=self.todo_enabled,
            timer_tool=self.timer_enabled,
            session_history=self.history_enabled,
            allowed_tools=allow,
        )

    @property
    def file_tool_names(self) -> tuple[str, ...]:
        """Use the same policy for advertised tools and unsolicited calls."""
        settings = self.cfg["file_tools"]
        if not settings["enabled"] or _subagent.tools_disabled() or _shellenv.vanilla_enabled():
            names: tuple[str, ...] = ()
        elif self.subagent_read_only:
            names = _filetools.READ_NAMES
        elif self._subagent_child or settings["read_tools"]:
            names = _filetools.ALL_NAMES
        else:
            names = _filetools.NAMES
        allow = _route_policy.env_allowed_tools()
        if allow is None:
            return names
        return tuple(name for name in names
                     if _route_policy.tool_allowed(allow, name, _tools_registry.COMMAND_TOOLS))

    @property
    def checkpoint_enabled(self) -> bool:
        return (self.cfg["checkpoint_tool"]["enabled"] and not _subagent.tools_disabled()
                and not _shellenv.vanilla_enabled() and self._tool_allowed("checkpoint"))

    @property
    def history_enabled(self) -> bool:
        return (self.cfg["session_history"]["enabled"] and not _subagent.tools_disabled()
                and not _shellenv.vanilla_enabled() and self._tool_allowed("session_history"))

    @property
    def todo_enabled(self) -> bool:
        return (self.cfg["todo_tool"]["enabled"] and not _subagent.tools_disabled()
                and not _shellenv.vanilla_enabled() and self._tool_allowed("todo"))

    @property
    def timer_enabled(self) -> bool:
        return (self.cfg["timer_tool"]["enabled"] and not _subagent.tools_disabled()
                and not _shellenv.vanilla_enabled() and self._tool_allowed("timer"))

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
    def _harness_line(self, msg: str) -> str:
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        with open(self.log_dir / "harness.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")
        return line

    def log(self, msg: str) -> None:
        line = self._harness_line(msg)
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
        self.timers.stop()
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

    def has_pending_input(self) -> bool:
        """Include shared shell context and input awaiting return, not only messages that wake a wait."""
        with self._inbox_lock:
            return bool(self._inbox or self._returned_inbox)

    def has_pending_followup(self) -> bool:
        with self._inbox_lock:
            return any(not origin.get("context_only") for origin in self._inbox_meta)

    def _wake_waiters(self) -> None:
        # * Each wait checks the live inbox while holding its own condition. Never invert that lock order.
        for manager in (self.bash_jobs, self.subagent_jobs, self.timers):
            with manager.changed:
                manager.changed.notify_all()

    def wait_wake(self, *, complete: bool = False) -> tuple[str, list[dict[str, Any]]]:
        """Completed jobs still carry simultaneous timer events. An earlier wait can wake the entire batch."""
        if not complete and self.has_pending_followup():
            return "followup", []
        if self.timer_enabled:
            fired = self.timers.claim_due()
            if fired or self.timers.awakened:
                return ("" if complete else "timer"), fired
        return "", []

    def _message_receipt(self, received_at: float) -> _timers.MessageReceipt:
        # * A tool batch can advance activity before the input that woke it reaches the model.
        previous = self.meta.get("last_activity_at")
        if previous is None:
            previous = self.meta.get("t0", received_at) + self.meta.get("elapsed_s", 0)
        return _timers.MessageReceipt(received_at, previous)

    def queue_message(self, text: str, images: list[dict[str, Any]] | None = None, *,
                      meta: dict[str, Any] | None = None) -> None:
        """Keep a whole message for the next call. Only text-only messages use the live steering transport."""
        receipt = self._message_receipt(now())
        self.keepalive.invalidate()
        origin = {k: v for k, v in (meta or {}).items()
                  if k in ("display", "source", "preamble", "context_only") and v is not None}
        with self._inbox_lock:
            self._inbox.append((text, list(images or [])))
            self._inbox_meta.append(dict(origin, _receipt=receipt))
            # Do not let a later text steer overtake an image waiting for the next call.
            steer = self._steer if not any(parts for _, parts in self._inbox) else None
        if not origin.get("context_only"):
            self._wake_waiters()
        if steer is not None:
            if origin:
                steer(text, meta=origin)
            else:
                steer(text)

    def steer_receipt(self, consumed: int, text: str, meta: dict[str, Any]) -> _timers.MessageReceipt | None:
        """A late callback cannot overtake input already waiting for a full request."""
        with self._inbox_lock:
            if (consumed < len(self._inbox) and self._inbox[consumed] == (text, [])
                    and self._message_meta(self._inbox_meta[consumed]) == meta):
                return self._inbox_meta[consumed]["_receipt"]
            return None

    @staticmethod
    def _message_meta(origin: dict[str, Any]) -> dict[str, Any]:
        # * Receipt time is private to delivery. The WebSocket and controller match the original metadata.
        return {k: v for k, v in origin.items() if k != "_receipt"}

    def preview_steer(self, text: str, meta: dict[str, Any],
                      previous: dict[str, Any] | None) -> _context_updates.Delivery | None:
        """Prepare the actual WebSocket input without advancing the session until the service consumes it."""
        if meta.get("context_only"):
            return _context_updates.Delivery()
        if not _shellenv.vanilla_enabled():
            # * A continuation inherits the original response.create tools. Only a full request can
            # * advertise a changed route, alias or default before the model starts calling it.
            try:
                data = read_json(self.h / "config.json", None)
                if not isinstance(data, dict):
                    return None
                if data.get("subagent_source") == "settings":
                    local = _subagent.merge_config(data.get("subagent"))
                    resolved, models = self._resolve_subagent(data, local)
                    if resolved != self.cfg["subagent"] or models != self._settings_models:
                        return None
                elif self._settings_models is not None:
                    return None
            except (OSError, ValueError, RuntimeError, RecursionError):
                return None
        preamble = meta.get("preamble")
        if preamble is None:
            preamble = _context_updates.recover(text, meta.get("display", meta.get("source")))
        return _context_updates.prepare(self, text, preamble, previous=previous)

    def _deliver_prompt(self, text: str, images: list[dict[str, Any]] | None = None, *,
                        steering: list[dict[str, Any]] | None = None, preamble: dict[str, Any] | None = None,
                        preview: _context_updates.Delivery | None = None,
                        _receipt: _timers.MessageReceipt | None = None, handoff_mode: str | None = None,
                        **fields: Any) -> None:
        """Publish a prompt and its updates together, including in a pending edit's rollback."""
        changes = _context_updates.Delivery()
        if not fields.get("context_only"):
            if preamble is None:
                preamble = _context_updates.recover(text, fields.get("display", fields.get("source")))
            if fields.get("queued") and not fields.get("steered") and not _shellenv.vanilla_enabled():
                self._refresh_optional_tools(only="subagent")
            changes = preview or _context_updates.prepare(self, text, preamble)
            if not fields.get("steered"):
                changes.routes(self._settings_models)
        saved = changes if fields.get("context_only") else _context_updates.rollback(self, changes, text, preamble)
        updates = changes.items(self.provider)
        rollback = updates if saved is changes else saved.items(self.provider)
        accepted_at = preview.accepted_at if preview else None
        delivered = accepted_at if accepted_at is not None else now()
        arrival = ""
        prior_input = self.meta["user_origins"]["entries"] or self.meta["turn"] or (self._resumed and self.items)
        if not fields.get("context_only") and prior_input:
            # * The inbox holds steering, even when delayed. Only the controller defers a separate queued turn.
            arrival = self._arrival(_receipt or self._message_receipt(delivered), delivered,
                                    steering=handoff_mode == "steer" or bool(fields.get("queued")),
                                    queued=handoff_mode == "queue")
            if self.edited_pending:
                rollback = [*rollback, self.provider.note(arrival)]
        if self._checkpoint_id and not fields.get("queued") and not fields.get("context_only"):
            fields["checkpoint_id"] = self._checkpoint_id
        item = self._deliver_user(text, images, steering=steering, updates=rollback, **fields)
        self._repetition.reset()
        target = self.items if steering is None else steering
        target.append(item)
        target.extend(updates)
        changes.commit(self.meta["user_origins"])
        if self.edited_pending:
            saved.commit(self.meta["rollback_user_origins"])
        if arrival:
            self.append_note(arrival, target=steering)
            if self.edited_pending:
                _user_origins.note(self.meta["rollback_user_origins"], arrival)
        if not fields.get("context_only"):
            self._resumed = False
            self._resume_timers_pending = False
        # * Replaying an earlier WS confirmation must not overwrite a later one in the same chain.
        if accepted_at is None:
            self.meta["last_activity_at"] = delivered

    def _arrival(self, receipt: _timers.MessageReceipt, delivered: float, *, steering: bool,
                 queued: bool = False, suppress_resume: bool = False) -> str:
        received, previous = receipt
        stamp = _timers.local(received)
        if queued:
            text = "[harness] queued user message received " + stamp
        else:
            text = (_timers.STEERING if steering else "[harness] user message received ") + stamp
        if queued or delivered - received >= 60:
            text += f" | delivered {_timers.local(delivered)}"
        since = _timers.local(previous)
        idle = (self._resumed and not suppress_resume) or received - previous >= 60 or stamp[:10] != since[:10]
        if idle:
            text += f" | idle {_timers.duration(received - previous)} since {since}"
        if idle or not steering:
            text += self.timers.summary(delivered)
        return text

    def _deliver_user(self, text: str, images: list[dict[str, Any]] | None = None, *,
                      steering: list[dict[str, Any]] | None = None, updates: list[dict[str, Any]] | None = None,
                      **fields: Any) -> dict[str, Any]:
        """Assign identity at delivery so queued, withdrawn and later repeated inputs stay distinct."""
        if "display" not in fields and "source" not in fields:
            fields["verbatim"] = True
        if images is not None:
            fields["images"] = len(images)
        if not self.edited_pending and not images and (not fields.get("queued") or fields.get("steered")):
            msg_id = _message_ids.new_id()
            self.journal("user", msg_id=msg_id, text=text, **fields)
            return self._human_message(text, msg_id=msg_id, steering=steering, fields=fields)
        try:
            with _attachments.Delivery(self) as delivery:
                # * A text-only queue entry can precede an attachment in the same detached suffix.
                parts, refs = delivery.prepare(images) if images else ([], [])
                item = self.provider.user([{"type": "input_text", "text": text}, *parts])
                entry = _user_origins.original(item, self.provider.name, delivery.msg_id)
                entry["visible_proof"] = _user_origins.visible_proof(fields)
                if refs:
                    fields["attachments"] = entry["attachments"] = refs
                if "image_order" in entry:
                    fields["external_images"] = len(parts) - len(entry["images"])
                    fields["image_proof"] = _user_origins.image_proof(entry, text)
                rollback = self._prepare_human(item, updates)
                try:
                    delivery.publish("user", text=text, **fields)
                except (OSError, ValueError, RuntimeError):
                    if rollback is not None:
                        try:
                            write_json(self._last_good, rollback)
                        except OSError as exc:
                            raise _attachments.UncertainDelivery(
                                f"Cannot restore rollback history. Check the session before resending: {exc}"
                            ) from exc
                    raise
        except _attachments.DeliveryError:
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            raise _attachments.DeliveryError(f"Could not deliver the message: {exc}") from exc
        return self._register_human(text, item, entry, steering, rollback)

    def _human_message(self, text: str, images: list[dict[str, Any]] | None = None, *,
                       msg_id: str | None = None, steering: list[dict[str, Any]] | None = None,
                       fields: dict[str, Any] | None = None) -> dict[str, Any]:
        """Register only at delivery. A pending edit's rollback must keep subsequent human input too."""
        item = self.provider.user([{"type": "input_text", "text": text}, *(images or [])])
        entry = _user_origins.original(item, self.provider.name, msg_id)
        if fields is not None:
            entry["visible_proof"] = _user_origins.visible_proof(fields)
        return self._register_human(text, item, entry, steering, self._prepare_human(item))

    def _prepare_human(self, item: dict[str, Any],
                       updates: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
        """Keep the original baseline available until the journal confirms delivery."""
        if not self.edited_pending:
            return None
        self._snapshot_origins()
        rollback = self._pending_rollback()
        if (not isinstance(rollback, dict) or not isinstance(rollback.get("items"), list)
                or not all(isinstance(previous, dict) for previous in rollback["items"])):
            raise ValueError("Cannot preserve delivery in the saved rollback transcript.")
        write_json(self._last_good, {**rollback, "items": [*rollback["items"], item, *(updates or [])]})
        return rollback

    def _register_human(self, text: str, item: dict[str, Any], entry: dict[str, Any],
                        steering: list[dict[str, Any]] | None, rollback: dict[str, Any] | None) -> dict[str, Any]:
        if rollback is not None:
            _user_origins.delivered(self.meta["rollback_user_origins"], copy.deepcopy(entry),
                                    rollback["items"], self.provider.name, text,
                                    manual_images=bool(self.meta.get("rollback_manual_images")))
        history = self.items + steering if steering else self.items
        _user_origins.delivered(self.meta["user_origins"], entry, history, self.provider.name, text,
                                manual_images=bool(self.meta.get("manual_images")))
        return item

    def steered(self, texts: list[str], output: list[dict[str, Any]] | None = None,
                previews: list[_context_updates.Delivery] | None = None) -> list[dict[str, Any]]:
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
        cursor = 0
        for number, (text, meta) in enumerate(delivered):
            start = len(items)
            preview = previews[number] if isinstance(previews, list) and number < len(previews) else None
            if not isinstance(preview, _context_updates.Delivery):
                preview = None
            self._deliver_prompt(text, steering=items, preview=preview, queued=True, steered=True, **meta)
            if output is not None:
                # * The WebSocket adapter interleaves confirmed steering with assistant output. Preserve that order.
                for i in range(cursor, len(output)):
                    if output[i] == items[start]:
                        output[i + 1:i + 1] = items[start + 1:]
                        cursor = i + len(items) - start
                        break
            self.observe("delivered", text=text, steered=True)
        return items

    def _snapshot_origins(self) -> None:
        """Keep the accepted registry independent of all subsequent draft mutations."""
        self.meta.setdefault("rollback_user_origins", copy.deepcopy(self.meta["user_origins"]))
        self.meta.setdefault("rollback_manual_images", self.meta.get("manual_images", []))

    def _restore_origins(self) -> None:
        if "rollback_cards" in self.meta:
            # * A cold reader can encounter an invalid draft while another client owns this session.
            owned = self._foreground_owner == threading.get_ident()
            with contextlib.nullcontext() if owned else self._session_lock():
                _checkpoint_store.restore_cards(self.h, self.meta)
        self.meta["user_origins"] = self.meta.pop("rollback_user_origins", self.meta["user_origins"])
        _manual_images.rollback(self.meta)

    def _discard_card_backup(self) -> None:
        try:
            _checkpoint_store.discard_backup(self.h)
        except OSError:
            # * An unused backup has no authority after the committed metadata drops its binding.
            self.log("Cannot remove the previous checkpoint card backup.")

    def _omit_old_image(self, through: str | None, exc: ModelError) -> bool:
        """Publish one omission against the failed revision, never a concurrent edit or the rollback draft."""
        path = self.h / "transcript.json"
        try:
            with self._journal_lock:
                plan = _payload.prepare(self, through)
            if plan is None:
                return False
            self._check_cancel()
            if not self.transcript_sha and not path.exists():
                # * Direct run_turn callers can have journaled deliveries without a first transcript save.
                self.save_transcript()
            raw = path.read_bytes()
            if sha(raw) != self.transcript_sha:
                return False
            hints = self.meta.get("checkpoint_replies")
            if hints:
                hints = _checkpointtool.rebind_replies(self.items, plan.items, hints, plan.index,
                                                        self._pending_rollback())
        except (OSError, ValueError, RecursionError, TypeError):
            self.observe("log", message="Cannot verify an older image in this request. No image was omitted.")
            return False
        self._check_cancel()
        previous = self.items, self.transcript_sha, self.saved_bytes, self.saved_len
        meta = self.meta.copy()
        if self.edited_pending:
            self._snapshot_origins()
        if hints:
            self.meta["checkpoint_replies"] = hints
        self.items = plan.items
        self.meta["user_origins"] = plan.origins
        _manual_images.install(self.meta, plan.manual)
        self.meta.pop("compaction_usage", None)
        try:
            self.save_transcript(good=False, checkpoint=True)
            self._save_checkpoint_meta()
        except (OSError, ValueError, RecursionError):
            # * Only restore our own replacement, not an edit the person made during recovery.
            if self.transcript_sha != previous[1] and sha(path.read_bytes()) == self.transcript_sha:
                _atomicfile.write_bytes(path, raw)
            self.items, self.transcript_sha, self.saved_bytes, self.saved_len = previous
            self.meta.clear()
            self.meta.update(meta)
            self.observe("log", message="Cannot save the image omission. The request was not retried.")
            return False
        if not self.edited_pending:
            write_json(self._last_good, {"items": self.items})
        self.context_est = None
        self._intercept_model_error(exc)
        self._journal_diagnostic("image_eviction", reason="payload_too_large", removed=1,
                                 item_index=plan.index, part_index=plan.slot)
        return True

    def _strip_images(self) -> int:
        """Rekey only occurrences that actually lost a rejected attachment."""
        provider = self.provider.name
        items = [item for item in self.items if isinstance(item, dict)]
        registry = self.meta["user_origins"]
        positions = _user_origins.positions(registry, items, provider)
        manual = _manual_images.positions(self.meta.get("manual_images", []), items, provider)
        removed = self.provider.strip_images(items)
        if removed:
            if self.edited_pending:
                self._snapshot_origins()
            _manual_images.install(self.meta, _manual_images.project(items, provider, manual))
            for index, number in positions.items():
                _user_origins.transition(registry, number, items[index], provider)
            _user_origins.rebind_copies(registry, items, provider, positions)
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
                    break
            else:
                return False
        self._wake_waiters()
        return True

    def take_pending(self, limit: int | None = None) -> list[tuple[str, list[dict[str, Any]]]]:
        """Take queued messages with their image parts, in delivery order."""
        return [(text, images) for text, images, _ in self.take_pending_with_meta(limit)]

    def take_pending_with_meta(
        self, limit: int | None = None, *, for_delivery: bool = False, include_receipt: bool = False,
    ) -> list[tuple[str, list[dict[str, Any]], dict[str, Any]]]:
        """Take each message together with its own origin, even for identical expanded text."""
        with self._inbox_lock:
            returned = [] if for_delivery else self._returned_inbox[:limit]
            del self._returned_inbox[:len(returned)]
            if limit is not None:
                limit -= len(returned)
            taken = [(text, images, self._inbox_meta[i]) for i, (text, images) in enumerate(self._inbox[:limit])]
            del self._inbox[:limit]
            del self._inbox_meta[:limit]
            if for_delivery:
                return taken
            if include_receipt:
                return returned + taken
            return [(text, images, self._message_meta(origin)) for text, images, origin in returned + taken]

    def take_inbox(self) -> list[str]:
        """The terminal interface's text-only inbox."""
        return [text for text, _ in self.take_pending()]

    def _deliver_pending(self) -> str | None:
        """Return an unaccepted suffix to the inbox ahead of arrivals during image preparation."""
        pending = self.take_pending_with_meta(for_delivery=True)
        error = None
        for index, (text, images, meta) in enumerate(pending):
            try:
                self._deliver_prompt(text, images, queued=True, **meta)
            except _attachments.DeliveryError as exc:
                with self._inbox_lock:
                    if isinstance(exc, _attachments.UncertainDelivery):
                        # * Only an explicit take (including returning the composer draft) can recover these inputs.
                        self._returned_inbox.extend(pending[index:])
                    else:
                        self._inbox[:0] = [(t, parts) for t, parts, _ in pending[index:]]
                        self._inbox_meta[:0] = [origin for _, _, origin in pending[index:]]
                if not index:
                    return str(exc)
                error = str(exc)
                break
            refs = self.meta["user_origins"]["entries"][-1].get("attachments", [])
            self.observe("delivered", text=text, images=images, pictures=[Path(r["path"]).name for r in refs])
        if pending:
            # * A route read can fail at the inbox boundary, after the loop has flushed earlier notes.
            self.flush_notes()
            self.save_transcript()
            self.save_meta()
        return error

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
        if _message_ids.is_message(kind, fields) and "msg_id" not in fields:
            fields["msg_id"] = _message_ids.new_id()
        if kind == "assistant" and isinstance(fields.get("text"), str):
            # * The active reply can be absent when a later checkpoint requests the original by ID.
            fields["text_sha256"] = sha(fields["text"].encode("utf-8"))
        with self._journal_lock:
            rec = {"ts": round(now(), 3), "turn": self.meta["turn"], "kind": kind, **fields}
            path = self.log_dir / "journal.jsonl"
            boundary = _message_ids.prepare_append(path) or 0
            offset = None
            try:
                with open(path, "a", encoding="utf-8") as f:
                    row = json.dumps(rec, ensure_ascii=False)
                    offset = f.tell()
                    f.write(row + "\n")
            except OSError:
                if offset == boundary and kind in ("model_error", "model_retry_wait", "transport_fallback",
                                                    "image_eviction", _repetition.REASON):
                    # * A complete JSON object is readable even without LF. Only remove our own incomplete prefix.
                    expected = row.encode("utf-8")
                    with path.open("r+b") as stream:
                        stream.seek(boundary)
                        tail = stream.read(len(expected))
                        if (0 < len(tail) < len(expected) and expected.startswith(tail)
                                and stream.seek(0, 2) == boundary + len(tail)):
                            stream.truncate(boundary)
                raise
        if kind == "subagent_job" and fields.get("state") == "terminal":
            try:
                self.subagent_totals(persist=True)
            except (OSError, ValueError, RecursionError) as exc:
                # * The terminal offset remains valid for pending delivery even if the snapshot write failed.
                self.log(f"cannot save subagent usage: {type(exc).__name__}")
        return offset

    def load_config(self, *, require_snapshot: bool = False) -> None:
        p = self.h / "config.json"
        stamp = self._config_version()
        try:
            try:
                raw = p.read_bytes()
            except FileNotFoundError:
                # * Only standalone runtimes can bootstrap without a saved session route.
                if require_snapshot or self._config_loaded or (self.h / "session.json").is_file():
                    raise
                if not _shellenv.vanilla_enabled():
                    write_json(p, DEFAULT_CONFIG)
                data = copy.deepcopy(DEFAULT_CONFIG)
            else:
                data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("config.json must be a JSON object")
            validate_session_config(data)
        except (OSError, UnicodeError, RecursionError):
            if not self._config_loaded:
                raise SessionConfigError("Cannot read session config.json. Check the file and permissions.") from None
            self.notes.append("[harness] config.json could not be read; the previous settings stay in effect.")
            return
        except ValueError as exc:
            if not self._config_loaded:
                raise SessionConfigError(f"Invalid session config.json ({exc}).") from None
            self.notes.append(f"[harness] config.json is not valid JSON ({exc}); the previous settings stay in effect.")
            return
        try:
            local = _subagent.merge_config(data.get("subagent"))
        except ValueError:
            if not self._config_loaded:
                raise SessionConfigError("Invalid subagent settings in the session config.json.") from None
            self._subagent_config_note("session")
            return
        effective = self._effective_subagent(data, local)
        self._stored_route = _routes.signature(data)
        self._stored_flags = copy.deepcopy(_session_flags(data))
        # * Older Chat snapshots can omit the address. Never inherit the Responses destination.
        if data.get("provider") == _providers.CHAT:
            data.setdefault("api_base", _providers.Chat.api_base)
        self.cfg = {**DEFAULT_CONFIG, **data, "subagent": effective, "api_key_env": data.get("api_key_env"),
                    "file_tools": self._optional_settings(data, "file_tools", _filetools.settings),
                    "checkpoint_tool": self._optional_settings(data, "checkpoint_tool", _checkpointtool.settings),
                    "todo_tool": self._optional_settings(data, "todo_tool", _todotool.settings),
                    "timer_tool": self._optional_settings(data, "timer_tool", _timers.settings),
                    "session_history": self._optional_settings(data, "session_history", _session_history.settings),
                    "bash_jobs": self._optional_settings(data, "bash_jobs", _bash_jobs.settings)}
        self._config_stamp = stamp if stamp is not None else self._config_version()
        self._config_loaded = True

    def _optional_settings(self, session: dict[str, Any], name: str,
                           validate: Callable[[Any], dict[str, bool]]) -> dict[str, bool]:
        if _shellenv.vanilla_enabled():
            return dict(VANILLA_TOOLS[name])
        raw = None
        try:
            source = session
            if name not in session:
                home = _auth.home()
                if self.h.parent.resolve() == (home / "sessions").resolve() and (self.h / "session.json").is_file():
                    source = read_json(home / "config.json", {})
                    if not isinstance(source, dict):
                        raise ValueError("config.json must be a JSON object")
            raw = source.get(name, {})
            return validate(raw)
        except (OSError, ValueError, RecursionError):
            if name == "file_tools" and isinstance(raw, dict) and raw.get("enabled") is False:
                self.notes.append("[harness] Invalid file_tools.read_tools setting. File tools remain disabled.")
                return {**self.cfg[name], "enabled": False}
            self.notes.append(f"[harness] Invalid or unreadable {name} settings. Previous settings stay in effect.")
            return self.cfg[name]

    def _effective_subagent(self, session: dict[str, Any], local: dict[str, Any]) -> dict[str, Any]:
        self._settings_models = None
        try:
            resolved, self._settings_models = self._resolve_subagent(session, local)
        except (OSError, ValueError, RecursionError):
            self._subagent_config_note("home")
            resolved = self.cfg["subagent"] if self._config_loaded else local
        if _shellenv.vanilla_enabled():
            return {**resolved, "auto_background": False}
        return resolved

    def _resolve_subagent(self, session: dict[str, Any], local: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        """Read the candidate without installing it or publishing a settings digest."""
        source = session.get("subagent_source")
        raw = session.get("subagent")
        if source == "session" or ("subagent" in session and (source == "settings" or raw is None)):
            return local, None
        home = _auth.home_path()
        if self.h.parent.resolve() != (home / "sessions").resolve() or not (self.h / "session.json").is_file():
            return local, None
        settings = read_json(home / "config.json", {})
        if not isinstance(settings, dict):
            raise ValueError("config.json must be a JSON object")
        if isinstance(raw, dict):
            # * Only matching stored objects establish that a legacy section was copied from home settings.
            snapshot = settings.get(_subagent.LEGACY_SNAPSHOT)
            if not isinstance(snapshot, str) or snapshot != _subagent.snapshot_digest(raw):
                return local, None
        resolved = _subagent.merge_config(settings.get("subagent"))
        if source == "settings":
            # * JSON escapes can encode a lone surrogate that would make the next request impossible to send.
            json.dumps(resolved["models"], ensure_ascii=False).encode("utf-8")
            return resolved, _subagent.snapshot_digest(resolved["models"])
        return resolved, None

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
                                   ("checkpoint_tool", _checkpointtool.settings), ("todo_tool", _todotool.settings),
                                   ("timer_tool", _timers.settings),
                                   ("session_history", _session_history.settings)):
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
            if only is not None and (only != "subagent" or data.get("subagent_source") != "settings"):
                return
            local = _subagent.merge_config(data.get("subagent"))
        except (OSError, ValueError, RecursionError):
            self._subagent_config_note("session")
            return
        effective = self._effective_subagent(data, local)
        if effective != self.cfg["subagent"]:
            was_available = _subagent.available(self)
            self.cfg["subagent"] = effective
            self.request_ends = []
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
        allow = _route_policy.env_allowed_tools()
        specs = self.tools if not disabled and allow is not None else None
        advertised = {spec["name"] for spec in specs} if specs is not None else set()
        if disabled:
            tools = "Tools are disabled for this process."
        elif allow is None:
            tools = f"Tools: {self.command_tool}, view_image."
        else:
            names = [spec["name"] for spec in specs]
            tools = f"Tools: {', '.join(names)}." if names else "Tools: none."
        self.prompt = self.prompt.replace("Tools: bash, view_image.", tools, 1).replace("Tool: bash.", tools, 1)
        if disabled or (allow is not None and not self._tool_allowed("view_image")):
            self.prompt = self.prompt.replace("Using view_image or adding", "Adding")
            self.prompt = "".join(line for line in self.prompt.splitlines(keepends=True)
                                  if not line.startswith("Use view_image("))
        self._timer_prompt = self.timer_enabled
        if self._timer_prompt:
            bash_jobs_ok = "bash_jobs" in advertised if specs is not None else self._tool_allowed("bash_jobs")
            jobs_ok = ("subagent_jobs" in advertised if specs is not None
                       else self._tool_allowed("subagent_jobs"))
            self.prompt += _timers.prompt_note(bash_jobs_ok, jobs_ok)
        if _subagent.available(self):
            allow_jobs = "subagent_jobs" in advertised if specs is not None else self._tool_allowed("subagent_jobs")
            self.prompt += _subagent.prompt_note(allow_jobs=allow_jobs)
        if (not disabled and self.cfg["file_tools"]["enabled"] and not self.subagent_read_only
                and self._tool_allowed("write_file") and self._tool_allowed("edit_file")):
            self.prompt += _filetools.PROMPT_NOTE
        if not disabled and self.cfg["bash_jobs"]["enabled"] and self._tool_allowed("bash_jobs"):
            self.prompt += _bash_jobs.prompt_note(self.cfg["bash_jobs"]["auto_background"])
        if not disabled and self.cfg["checkpoint_tool"]["enabled"] and self._tool_allowed("checkpoint"):
            self.prompt += _checkpointtool.PROMPT_NOTE
        if self.cfg.get("progress_updates") is True:
            self.prompt += _progress.PROMPT
        self._prompt_prefix = self.prompt
        self._refresh_todo_prompt()

    def _refresh_todo_prompt(self, *, committed: list[dict[str, str]] | None = None, publish: bool = False) -> None:
        state = self.todo_state(committed=committed)
        if self._in_turn:
            self._repetition.plan(state["todos"])
        note = _todotool.prompt_note(state["todos"], preserved=state["todos_preserved"])
        prompt = self._prompt_prefix + note
        if prompt != self.prompt:
            self.request_ends = []
            self.prompt = prompt
        if publish:
            self.observe("todos", **state)

    def _config_version(self) -> tuple[int, int, int] | None:
        try:
            stat = (self.h / "config.json").stat()
            return stat.st_ino, stat.st_mtime_ns, stat.st_size
        except OSError:
            return None

    def route_changed(self) -> bool:
        """A configuration-only change need not append a journal row or change the transcript hash."""
        return not self.read_only and (self._config_stamp != self._config_version() or _routes.pending(self.h))

    def _prepare_route(self, disk: dict[str, Any], *, replace_route: bool = True) -> Agent:
        # * Check the target adapter and the format-dependent prompt before publishing any file or live state.
        _imagetool.limits(disk)
        target = copy.copy(self)
        target.cfg = self.cfg.copy()
        if replace_route:
            target._stored_route = _routes.signature(disk)
            target.provider = _providers.get(disk.get("provider"))
            route = {**_routes.snapshot(DEFAULT_CONFIG), "api_base": target.provider.api_base,
                     "api_key_env": None, **_routes.snapshot(disk)}
            target.cfg = _routes.replace(self.cfg, route)
        # * Unchanged disk values must not overwrite process-local choices.
        flags = _session_flags(disk)
        target._stored_flags = copy.deepcopy(flags)
        for key, value in flags.items():
            if value != self._stored_flags[key]:
                target.cfg[key] = value
        if target.provider.name != self.provider.name or target.cfg["progress_updates"] != self.cfg["progress_updates"]:
            target.load_prompt()
        return target

    def _install_route(self, target: Agent) -> None:
        route_changed = _routes.signature(target.cfg) != _routes.signature(self.cfg)
        if (route_changed or target.cfg["progress_updates"] != self.cfg["progress_updates"]
                or target.cfg.get("compaction") != self.cfg.get("compaction")):
            self.keepalive.invalidate()
            self._keepalive_reply = self._keepalive_wire = self._keepalive_policy = None
            self.request_ends = []
        if route_changed:
            self._ws_off = self._no_stream_options = False
        self._stored_route = target._stored_route
        self._stored_flags = target._stored_flags
        self._config_stamp = self._config_version()
        self.cfg, self.provider = target.cfg, target.provider
        self._base_prompt, self._prompt_prefix, self.prompt = target._base_prompt, target._prompt_prefix, target.prompt
        self._timer_prompt = target._timer_prompt

    def _sync_route(self, meta: dict[str, Any]) -> None:
        """Follow the entire saved route, even when both services offer the same model and dialect."""
        try:
            disk = read_json(self.h / "config.json", None)
        except (OSError, ValueError, RecursionError):
            disk = None
        if isinstance(disk, dict) and _legacy.unsupported(disk):
            raise SessionConfigError(_legacy.CONTINUE)
        current = self.provider.name
        provider = (disk.get("provider") or _providers.RESPONSES) if isinstance(disk, dict) else None
        model = disk.get("model", DEFAULT_CONFIG["model"]) if isinstance(disk, dict) else None
        if (not isinstance(provider, str) or provider not in _providers.PROVIDERS
                or not isinstance(model, str) or not model.strip()):
            if meta.get("transcript_provider", current) != current:
                raise SessionConfigError("Cannot load the saved API settings for this session.")
            return
        if meta.get("transcript_provider", provider) != provider:
            raise SessionConfigError("The saved API and transcript format disagree. Check the session settings.")
        # * Compare with the last disk snapshot so a process-only CLI override survives the lease handoff.
        same_route = provider == current and _routes.signature(disk) == self._stored_route
        if same_route and _session_flags(disk) == self._stored_flags:
            self._config_stamp = self._config_version()
            return
        saved = meta.get("transcript_sha")
        if provider != current and (self.items or saved):
            # * A configuration edit alone cannot establish that existing items were converted.
            if (not saved or saved == self.transcript_sha and "transcript_provider" not in meta
                    or sha((self.h / "transcript.json").read_bytes()) != saved):
                raise SessionConfigError("Cannot verify the converted conversation. Review it before continuing.")
        validate_session_config(disk)
        self._install_route(self._prepare_route(disk, replace_route=not same_route))

    @contextlib.contextmanager
    def configuring(self) -> Iterator[None]:
        """Keep route selection, transcript conversion and the configuration write under one lease."""
        with self._session_lock():
            self.sync()
            yield

    def switch_api(self, model: str, provider: str, **settings: Any) -> None:
        with self.configuring():
            changes = {"model": model, "provider": provider, **settings}
            if _routes.same_destination(self.cfg, changes):
                route = {**_routes.snapshot(self.cfg), **changes}
                _routes.apply_chat_overrides(route, changes)
            else:
                if not changes.get("api_base"):
                    raise SessionConfigError("Specify api_base when changing the connection, provider or auth mode.")
                route = changes
            self._switch_api_locked(**route)

    def _converted_history(self, provider: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        path = self.h / "transcript.json"
        if path.is_file():
            data = read_json(path, None)
            saved = data.get("items") if isinstance(data, dict) else data
            if not isinstance(saved, list) or not all(isinstance(item, dict) for item in saved):
                raise SessionConfigError("Cannot convert an invalid transcript. Check the edited file.")
            del saved, data
            self.load_transcript_if_edited(when="between turns")
        elif self.transcript_sha:
            raise SessionConfigError("Cannot convert a missing transcript.")
        old = self.provider.name
        items = _providers.convert(self.items, old, provider)
        if items is None:
            raise ValueError(f"a session cannot move from {old} to {provider}; start a new one with /new")
        # * Converting a draft cannot promote it to the last accepted history or discard job receipts.
        rollback = read_json(self._last_good, None)
        if rollback is None and not self.edited_pending:
            return items, {"items": items}
        if (not isinstance(rollback, dict) or not isinstance(rollback.get("items"), list)
                or not all(isinstance(item, dict) for item in rollback["items"])):
            raise SessionConfigError("Cannot convert the saved rollback transcript.")
        converted = items if rollback["items"] == self.items else _providers.convert(rollback["items"], old, provider)
        if converted is None:
            raise SessionConfigError("Cannot convert the saved rollback transcript.")
        return items, {**rollback, "items": converted}

    def _switch_api_locked(self, model: str, provider: str, **settings: Any) -> bool:
        """Replace a resolved session route. Return whether history changed dialect."""
        if self._foreground_owner != threading.get_ident():
            raise SessionBusy("API conversion requires the session lease")
        path = self.h / "config.json"
        disk = read_json(path, None)
        if not isinstance(disk, dict) or _routes.signature(disk) != self._stored_route:
            raise SessionConfigError("The saved route changed. Reload this conversation before switching.")
        route = _routes.snapshot({"model": model, "provider": provider, **settings})
        config = _routes.replace(disk, route)
        target = self._prepare_route(config)
        old, previous = self.provider.name, self.cfg.get("model")
        if provider == old:
            write_json(path, config)
            self._install_route(target)
            return False

        items, rollback = self._converted_history(provider)
        before = len(self.items)
        self.bash_jobs.confirm_before_conversion()
        if self.transcript_sha or before or self.edited_pending or "transcript_provider" in self.meta:
            # * Background usage can patch meta.json while this Agent retains the lease for a child.
            with self._meta_lock:
                with _routes.conversion(self.h):
                    raw = write_json(self.h / "transcript.json", {"items": items})
                    write_json(self._last_good, rollback)
                    meta = {**self.meta, "transcript_sha": sha(raw), "transcript_provider": provider,
                            "transcript_edit_pending": self.edited_pending}
                    self._write_meta_locked(meta)
                    write_json(path, config)
                self.meta.update(meta)
                self._saved_origins = copy.deepcopy(meta["user_origins"])
            self.items = items
            self.saved_bytes, self.saved_len, self.transcript_sha = len(raw), len(items), meta["transcript_sha"]
        else:
            write_json(path, config)
        self._install_route(target)
        if before:
            self.notes.append(f"[harness] the person switched the model from {previous} to {model}. "
                              f"{self.h / 'transcript.json'} was converted to the "
                              f"{_providers.FORMAT_NAMES.get(provider, provider)} API format; earlier reasoning could "
                              f"not be carried over.")
            try:
                self.journal("api_switch", model=model, before=old, after=provider, items_before=before,
                             items_after=len(items))
            except OSError:
                # * The committed format and snapshot are authoritative even if the activity log is unavailable.
                self.observe("log", message="Could not record the completed API switch in the journal.")
        return bool(before)

    def append_note(self, text: str, *, target: list[dict[str, Any]] | None = None) -> None:
        """Add a developer message for Responses or a user message for Chat Completions."""
        if target is None:
            self.provider.add_note(self, text)
        else:
            target.append(self.provider.note(text))
        _user_origins.note(self.meta["user_origins"], text)

    def _pending_rollback(self) -> dict[str, Any] | None:
        return read_json(self._last_good, None) if self.edited_pending else None

    def save_job_note(self, text: str, *, rollback_text: str | None = None, timer_events: bool = False) -> None:
        """Persist a background delivery in both possible histories before acknowledging the jobs."""
        self.append_note(text)
        self.save_transcript()
        if timer_events:
            # * Timer notes and tool results share the same idempotent rollback in timers.saving.
            return
        # * An unvalidated edit can outlive the turn and process. Only the generated note belongs in both histories.
        rollback = self._pending_rollback()
        if rollback is not None:
            self.save_job_rollback(rollback, [rollback_text if rollback_text is not None else text])

    def save_job_rollback(self, rollback: dict[str, Any], notes: list[str]) -> None:
        """Append provider-native notices without adding unpaired tool outputs to the rollback transcript."""
        context = SimpleNamespace(cfg=self.cfg, items=rollback["items"])
        for text in notes:
            self.provider.add_note(context, text)
        write_json(self._last_good, rollback)
        if "rollback_user_origins" in self.meta:
            for text in notes:
                _user_origins.note(self.meta["rollback_user_origins"], text)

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
        origins = self.meta["user_origins"]
        self.meta["user_origins"] = copy.deepcopy(origins)
        self.items = original.copy()
        try:
            self.append_note(self._edit_report(self.items, self.meta))
            yield
        except BaseException:
            self.items = original
            self.meta["user_origins"] = origins
            raise
        self.meta.pop("pending_edit_report", None)

    def _request_items(self, items: list[dict[str, Any]] | None = None,
                       meta: dict[str, Any] | None = None, *, main: bool = True) -> list[dict[str, Any]]:
        """Preview a request without consuming the pending edit report or one-shot nudge."""
        if items is None:
            items = self.items
        if meta is None:
            meta = self.meta
        if "pending_edit_report" in meta:
            items = [*items, self.provider.note(self._edit_report(items, meta))]
        if main and self._repetition.pending:
            items = [*items, self.provider.note(_repetition.NUDGE)]
        return items

    def _nudged_request(self) -> _compaction.SummaryRequest:
        """Use the normal provider projection and steering, but never install this suffix on the Agent."""
        request = _compaction.SummaryRequest(self)
        request.prompt, request.tools = self.prompt, self.tools
        note = self.provider.note(_repetition.NUDGE)
        request.items = [*self.items, note]
        if _compaction.has_messages_override(self):
            # * A static Chat replacement must not receive any local history or mutate the configured list.
            extra = request.cfg["request_extra"]
            if isinstance(extra["messages"], list):
                request.cfg["request_extra"] = {**extra, "messages": [*extra["messages"], note]}
        return request

    def _edit_report(self, items: list[dict[str, Any]], meta: dict[str, Any]) -> str:
        """Check the final main request after summaries, provider switches and further edits."""
        reports = meta["pending_edit_report"]
        lines = []
        images = {}
        if any(report["images"] for report in reports):
            for key, _, state in _images(items, self.provider.name):
                fingerprint = sha(key.encode("utf-8", "surrogatepass"))
                images.setdefault(fingerprint, []).append(state)
        for report in reports:
            lines.extend(report["lines"])
            added = []
            for key, info in zip(report["keys"], report["images"]):
                state = images[key].pop() if images.get(key) else "excluded"
                added.append({**info, "status": state})
            lines.extend(_image_report(added, report["total"]))
        status, _ = self._edit_origin_status(self.provider.name, items=items, meta=meta)
        lines.append(status if lines else "[harness] " + status)
        return "\n".join(lines)

    def _edit_origin_status(self, provider: str, *, items: list[dict[str, Any]] | None = None,
                            meta: dict[str, Any] | None = None) -> tuple[str, dict[str, Any]]:
        # * A newly encoded replacement cannot prove a human delivery, even if it encodes identically.
        if items is None:
            items = self.items
        if meta is None:
            meta = self.meta
        edited = _manual_images.owners(meta.get("manual_images", []), items, provider)
        return _origin_status(meta["user_origins"], items, provider, edited_images=edited)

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
        if not good and not checkpoint and (self.bash_jobs.staged or self.timers.pending):
            self.load_transcript_if_edited(when="mid-turn")
        self.meta["transcript_edit_pending"] = self.edited_pending
        with self.bash_jobs.saving(), self.timers.saving(good):
            path = self.h / "transcript.json"
            try:
                raw = write_json(path, {"items": self.items}, expected_sha=self.transcript_sha if checkpoint else None)
            except OSError:
                # * A close failure after replacement must not merge the same unsaved timer tail twice.
                if not self.timers.pending or not path.is_file():
                    raise
                raw = json_bytes({"items": self.items})
                if path.read_bytes() != raw:
                    raise
            self.saved_bytes = len(raw)
            self.transcript_sha = sha(raw)
            self.saved_len = len(self.items)
            self.meta["transcript_sha"] = self.transcript_sha
            self.meta.pop("model_retry", None)
            # * An edited transcript becomes "last good" only once the API has accepted it. A crashed turn never does.
            if good and not self.edited_pending:
                _atomicfile.write_bytes(self._last_good, raw)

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
            # * A pending cold recovery gets its note once, when the lease holder rechecks the draft.
            if not self.edited_pending or self._foreground_owner == threading.get_ident():
                self.notes.append(f"[harness] transcript.json was edited but could not be loaded ({exc}); "
                                  "the previous transcript is used.")
            self.transcript_sha = sha(raw)
            return False
        before = self.saved_len
        old = self.items[:before]
        pending = self.edited_pending
        previous_sha = self.transcript_sha
        provider = self._transcript_provider()
        if (self._foreground_owner != threading.get_ident()
                and (self.meta.get("manual_images") or any(_image_parts(items, provider)))):
            # * A cold reader must not race a foreground writer when accepting image files.
            with self._session_lock():
                disk = read_json(self.state_dir / "meta.json", {}) or {}
                if disk.get("transcript_sha") and disk["transcript_sha"] != self.meta.get("transcript_sha"):
                    raise SessionConfigError("The saved conversation changed. Reload it before adopting the edit.")
                return self.load_transcript_if_edited(when, baseline=baseline)
        # * Telemetry describes the source edit. Only the delivery keys follow the WebP substitutions.
        _manual_images.check_sizes(old, items, provider)
        size_before, size_after = text_size(old, provider), text_size(items, provider)
        added, keys = _added_images(old, items, provider)
        viewed = viewed_images(old, items) if when != "between turns" else None
        # * A new PNG can normalize to an existing human WebP. Only carry proofs present in the raw edit.
        proven = _user_origins.positions(self.meta["user_origins"], items + tail, provider) if added else {}
        revision = sha(f"{self.transcript_sha}:{sha(raw)}:{self.meta['transcript_edits']}".encode())
        try:
            bindings, new_images = _manual_images.adopt(self, old, items, provider, keys, revision,
                                                        from_rollback=bool(baseline))
        except (OSError, ValueError, RecursionError) as exc:
            # * Failure of an edit or tool during a running turn must never undo the initiating user message.
            raise SessionConfigError("Cannot accept the edited transcript images. Check the session files.") from exc
        # tokens: the context before the edit (the last request's real input, or the previous edit's estimate when
        # two edits come before the next request), and an estimate of the edited context until the next request
        t0 = self.context_est or int(self.meta.get("last_context_tokens") or 0)
        t1, i0, i1 = estimate_from_sizes(t0, size_before, size_after)
        if t1 is None:
            t1 = _unscaled_tokens(size_after)
        lines = [f"[harness] loaded your edited transcript.json ({baseline}items {before} -> {len(items)}, "
                 f"images {i0} -> {i1}, estimated ~{t1:,} input tokens for edited history)."]
        if tail:
            lines.append(f"Appended {len(tail)} unsaved items after edited history, excluded from the estimate.")
        sizes = self._edit_sizes(items, provider, pending=pending)
        if not baseline and old == items:
            sizes["history_unchanged"] = True
        elif baseline and pending and not sizes.get("restored_last_good"):
            # * On cold resume, only the saved digest identifies the draft including any partial response.
            try:
                if sha(json_bytes({"items": items})) == previous_sha:
                    sizes["history_unchanged"] = True
            except (ValueError, TypeError, RecursionError, OverflowError):
                # * Keep the size estimate when the draft bytes cannot be reconstructed.
                pass
        report = {"lines": lines, "images": added[:4], "keys": keys[:4], "total": len(added)}
        bytes_before = self.saved_bytes
        self._install_edit(raw, items, tail, report, bindings, new_images, proven)
        if old != items:
            self._repetition.reset()
        self.context_est = t1
        self.trace.edit(self.meta["turn"], when, old, items)
        _, fields = self._edit_origin_status(provider)
        self.journal("transcript_edit", when=when, items_before=before, items_after=len(items), tail=len(tail),
                     chars_before=size_before[0], chars_after=size_after[0],
                     bytes_before=bytes_before, bytes_after=len(raw), tokens_before=t0 or None, tokens_after_est=t1,
                     images_before=i0, images_after=i1, viewed=viewed, added_images=added, **fields, **sizes)
        self.observe("transcript_edit", when=when, before=before, after=len(items), bytes_before=bytes_before,
                     bytes_after=len(raw), tokens_before=t0 or None, tokens_after_est=t1, images_before=i0,
                     images_after=i1, viewed=viewed, added_images=added, tail=len(tail), **fields)
        return True

    def _install_edit(self, raw: bytes, items: list[dict[str, Any]], tail: list[dict[str, Any]],
                      report: dict[str, Any], bindings: list[dict[str, Any]], new_images: tuple[str, ...],
                      proven: dict[int, int]) -> None:
        """Publish the normalized draft under the session lease without replacing the accepted history."""
        previous = self.items, self.transcript_sha, self.saved_bytes, self.saved_len, self.edited_pending
        meta = self.meta.copy()
        self.items = items + tail
        self.transcript_sha, self.saved_bytes, self.saved_len = sha(raw), len(raw), len(items)
        self._snapshot_origins()
        _manual_images.install(self.meta, bindings, new_images)
        self.edited_pending = True
        self.meta["transcript_edits"] += 1
        self.meta["pending_edit_report"] = [*self.meta.get("pending_edit_report", ()), report]
        if not new_images:
            return
        try:
            if proven:
                provider = self._transcript_provider()
                registry = self.meta["user_origins"] = copy.deepcopy(self.meta["user_origins"])
                valid = {i: n for i, n in proven.items()
                         if _user_origins.user_digest(self.items[i], provider) == registry["digests"][n]}
                _user_origins.rebind_copies(registry, self.items, provider, valid)
            self.save_transcript(good=False, checkpoint=True)
            try:
                self.save_meta()
            except (OSError, ValueError, RecursionError):
                # * A failed close may still have published both files. Only undo our own exact replacement.
                if read_json(self.state_dir / "meta.json", None) == self.meta:
                    self._saved_origins = copy.deepcopy(self.meta["user_origins"])
                    return
                path = self.h / "transcript.json"
                if sha(path.read_bytes()) == self.transcript_sha:
                    _atomicfile.write_bytes(path, raw)
                raise
        except BaseException:
            self.items, self.transcript_sha, self.saved_bytes, self.saved_len, self.edited_pending = previous
            self.meta.clear()
            self.meta.update(meta)
            raise

    def sync(self) -> bool:
        """Between turns: take up what another Freehand process did with this session since this one last saved it
        (the terminal and the browser both open on it). That process saved its transcript and, with it, its hash in
        meta.json; a person's edit of transcript.json leaves meta.json as it was, and is taken up as an edit."""
        if self.read_only:
            return False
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
        if (self.cfg["bash_jobs"]["enabled"] and not _subagent.tools_disabled()
                and self._tool_allowed("bash_jobs")):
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
        if self._foreground_owner != threading.get_ident() and (
                self.route_changed() or isinstance(disk, dict)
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
        if foreground and self._unverified_recovery:
            # * A passive reader may have seen a transient invalid draft while its owner was awaiting a reply.
            self.keepalive.invalidate()
            return self.load_state()
        changed_origins = foreground and theirs and disk.get("user_origins") != self._saved_origins
        # * A retry can fail again without changing a single transcript item.
        changed_retry = theirs and disk.get("model_retry") != self.meta.get("model_retry")
        if not theirs or (theirs == self.transcript_sha and not changed_origins and not changed_retry):
            if isinstance(disk, dict):
                self._sync_keepalive(disk)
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

    def _sync_keepalive(self, saved: dict[str, Any] | None = None) -> None:
        """A billed ping can settle after the foreground writer has finished or changed."""
        with self._meta_lock:
            totals = self.keepalive.snapshot(saved if saved is not None else self.meta)
            self.meta.update(totals)
        if (self.read_only or not totals.get("keepalive_pings")
                or saved is not None and totals.items() <= saved.items()
                and self._keepalive_logged == self._keepalive_line(totals)):
            return
        try:
            self._retain_session(create_parents=False)
            try:
                with self._meta_lock:
                    disk = read_json(self.state_dir / "meta.json", None)
                    if (not isinstance(disk, dict) or disk.get("session_id") != self.meta["session_id"]
                            or _routes.pending(self.h)):
                        return
                    # * Never publish the foreground's unfinished root usage or replace a newer job snapshot.
                    totals = self.keepalive.snapshot(disk)
                    self.meta.update(totals)
                    if not totals.items() <= disk.items():
                        disk.update(totals)
                        write_json(self.state_dir / "meta.json", disk)
                    self._log_keepalive_locked(disk)
            finally:
                self._release_session()
        except SessionBusy:
            # * The current owner or the next resume can replay the journal without a competing meta write.
            return
        except (OSError, ValueError, RecursionError) as exc:
            self.observe("log", message=f"Cannot save keep-alive usage: {type(exc).__name__}")

    @staticmethod
    def _keepalive_line(meta: dict[str, Any]) -> str:
        fields = ("keepalive_cost_usd", "keepalive_cost_known", "keepalive_cost_lower_bound",
                  "keepalive_cost_at_api_prices", "keepalive_pings", "keepalive_unknown_pings")
        return " ".join(f"{key}={json.dumps(meta[key])}" for key in fields if key in meta)

    def _log_keepalive_locked(self, meta: dict[str, Any]) -> None:
        if self.read_only or not meta.get("keepalive_pings"):
            return
        message = self._keepalive_line(meta)
        if self._keepalive_logged == message:
            return
        try:
            self._retain_session(create_parents=False)
            try:
                # * A branch inherits metadata but not the harness. Check the log itself, including failed closes.
                try:
                    with (self.log_dir / "harness.log").open("rb") as stream:
                        stream.seek(self._keepalive_log_offset)
                        suffix = b" " + message.encode()
                        for line in stream:
                            if line.rstrip().endswith(suffix):
                                self._keepalive_logged = message
                        self._keepalive_log_offset = stream.tell()
                except FileNotFoundError:
                    self._keepalive_log_offset = 0
                if self._keepalive_logged != message:
                    self._harness_line(message)
                    self._keepalive_logged = message
            finally:
                self._release_session()
        except (OSError, SessionBusy) as exc:
            # * Metadata is already committed. A later save or replay can retry the diagnostic independently.
            self.observe("log", message=f"Cannot log keep-alive usage: {type(exc).__name__}")

    def _prepare_meta_locked(self, meta: dict[str, Any], disk: Any) -> None:
        if isinstance(disk, dict) and disk.get("user_origins") not in (self._saved_origins, meta["user_origins"]):
            raise SessionConfigError("Another client changed the conversation. Reload it before saving.")
        meta["session_id"] = self._saved_session_id(disk)
        meta["elapsed_s"] = round(now() - meta["t0"], 1)
        meta.update(self._delegations.snapshot())
        meta.update(self.keepalive.snapshot(disk))

    def _write_meta_locked(self, meta: dict[str, Any]) -> None:
        disk = read_json(self.state_dir / "meta.json", None)
        self._prepare_meta_locked(meta, disk)
        write_json(self.state_dir / "meta.json", meta)
        self._log_keepalive_locked(meta)
        if isinstance(disk, dict) and "rollback_cards" in disk and "rollback_cards" not in meta:
            self._discard_card_backup()

    def save_meta(self) -> None:
        with self._meta_lock:
            self._write_meta_locked(self.meta)
            self._saved_origins = copy.deepcopy(self.meta["user_origins"])

    def _save_checkpoint_meta(self) -> None:
        """A failed close after the exact draft became durable must not restore only part of the checkpoint."""
        try:
            self.save_meta()
        except (OSError, ValueError, RecursionError):
            if read_json(self.state_dir / "meta.json", None) != self.meta:
                raise
            self._saved_origins = copy.deepcopy(self.meta["user_origins"])

    def _recover_invalid_transcript(self) -> None:
        self._restore_origins()
        if self.edited_pending:
            if self._foreground_owner == threading.get_ident():
                self.journal("transcript_revert", reason="invalid_transcript")
            else:
                self._unverified_recovery = True
        self.edited_pending = self.meta["transcript_edit_pending"] = False
        self.meta.pop("pending_edit_report", None)

    def load_state(self) -> bool:
        """Resume after a restart. Returns True when a previous state existed."""
        meta = read_json(self.state_dir / "meta.json", None)
        if not meta:
            self.meta.update(self.keepalive.snapshot(None))
            return False
        self._saved_origins = meta.get("user_origins")
        self._main_usage = None
        self.meta.pop("context_notice", None)
        self.meta.pop("compaction_usage", None)
        self.meta.pop("pending_edit_report", None)
        self.meta.pop("model_retry", None)
        for key in ("manual_images", "pending_manual_images", "rollback_manual_images", "rollback_cards"):
            self.meta.pop(key, None)
        self.meta.update(meta, session_id=self._saved_session_id(meta))
        if meta.get("model_calls"):
            # * Preserve a legacy plan charge before a later request replaces the last authentication kind.
            self.meta["cost_at_api_prices"] = cost_at_api_prices(meta)
            if meta.get("run_cost_usd") is not None:
                self.meta["run_cost_at_api_prices"] = cost_at_api_prices(meta, run=True)
        try:
            _manual_images.check_pending(self)
            self.meta["user_origins"] = user_origins(meta)
            self.meta.pop("rollback_user_origins", None)
            if "rollback_user_origins" in meta:
                self.meta["rollback_user_origins"] = user_origins({"user_origins": meta["rollback_user_origins"]})
        except (OSError, ValueError, RecursionError) as exc:
            raise SessionConfigError("Cannot verify saved message or image bindings. Check the session files.") from exc
        for key in ("user_origins", "rollback_user_origins"):
            if key in self.meta:
                try:
                    registry = self.meta[key]
                    journal = self.log_dir / "journal.jsonl"
                    _user_origins.bind_legacy(registry, journal)
                    if (registry["entries"] and not _shellenv.vanilla_enabled()
                            and "files" not in _context_updates.baseline(registry)):
                        _context_updates.inherit(registry, _message_ids.visible_users(journal))
                except (OSError, ValueError, RecursionError):
                    # * Unreadable legacy journals cannot prove an ID. Digest checks still apply.
                    self.log("Cannot verify legacy user message IDs against the journal.")
        self.subagent_totals()
        self._sync_keepalive(meta)
        self.edited_pending = bool(self.meta.get("transcript_edit_pending"))
        self._unverified_recovery = False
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
                if not self.load_transcript_if_edited(when="between turns", baseline=baseline):
                    # * A malformed replacement leaves the accepted items in use, including their representation.
                    self._recover_invalid_transcript()
                return True
            try:
                data = json.loads(raw.decode("utf-8"))
                self.items = data["items"] if isinstance(data, dict) else data
                if not isinstance(self.items, list) or not all(isinstance(i, dict) for i in self.items):
                    raise ValueError("invalid transcript items")
                self.transcript_sha = sha(raw)
            except Exception:  # noqa: BLE001
                self.items = json.loads(self._last_good.read_text(encoding="utf-8"))["items"]
                self._recover_invalid_transcript()
                self.transcript_sha = ""
            self.saved_len = len(self.items)
            self.saved_bytes = len(raw)
            _, fields = self._edit_origin_status(self._transcript_provider())
            if fields["original_users_missing"] or not fields["original_users_complete"]:
                self.meta.setdefault("pending_edit_report", [])
                self.journal("user_origin_check", **fields)
        return True

    # * Model
    def ensure_route_policy(self) -> None:
        """Fail fast with SessionConfigError before startup I/O when child deny_providers blocks this route."""
        try:
            _providers.child_policy_guard(self.cfg)
        except _providers.HTTPStatusError as exc:
            raise SessionConfigError(error_detail(exc.body)) from None

    def credentials(self, force_refresh: bool = False) -> tuple[str | None, str]:
        """The secret for the next call and its credential type."""
        _providers.child_policy_guard(self.cfg)
        if _legacy.unsupported(self.cfg):
            raise _auth.NeedLogin(_legacy.CONTINUE)
        mode = str(self.cfg.get("auth") or "auto")
        if plan_signs(self.cfg):
            return _auth.Store().access_token(force_refresh), "chatgpt"
        if mode == "chatgpt":
            raise _auth.NeedLogin(_providers.CHATGPT_ENDPOINT_ERROR)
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

    def _model_route(self) -> dict[str, str]:
        auth = self.meta.get("auth")
        return dict(transport="websocket" if self._last_transport == "websocket" else "http",
                    auth_kind=auth if auth in ("api_key", "chatgpt") else "none")

    def _journal_diagnostic(self, kind: str, **fields: Any) -> None:
        try:
            self.journal(kind, **fields)
        except (OSError, ValueError, RecursionError):
            # * A diagnostic write must not change the retry budget or mask a provider failure.
            self.observe("log", message=f"Cannot record {kind} in the session journal.")

    def _model_error_context(self) -> dict[str, Any]:
        tokens = self.meta.get("last_context_tokens")
        return dict(**self._model_route(), input_tokens_last=tokens if type(tokens) is int else 0,
                    retried_s=round(self._retry_waited, 2))

    def _take_model_error(self, exc: BaseException | None = None) -> dict[str, Any]:
        """Consume one attempt before a recovery (possibly a nested summary request) changes its context."""
        fields, self._pending_model_error = self._pending_model_error, None
        if fields is None:
            if exc is None:
                return {}
            fields = _errors.failure_fields(exc)
        fields.update(self._model_error_context())
        if isinstance(exc, ModelError) and exc.payload_too_large:
            # * Keep the original transport and exception kind but not a conflicting gateway code or message.
            message = f"{fields['error_type']} HTTP {fields['status']} (payload_too_large)"
            fields.update(code="payload_too_large", message=message)
        if fields["error_type"] in ("AuthError", "NeedLogin"):
            fields.update(transport="http", auth_kind="chatgpt")
        return fields

    def _journal_model_error(self, failure: dict[str, Any], *, terminal: bool) -> None:
        self.meta.update(last_error_code=failure["code"], last_error_status=failure["status"])
        self._journal_diagnostic("model_error", terminal=terminal, **failure)

    def _intercept_model_error(self, exc: BaseException | None = None) -> dict[str, Any]:
        failure = self._take_model_error(exc)
        if failure:
            self._journal_model_error(failure, terminal=False)
        return failure

    def _journal_retry_wait(self, layer: str, attempt: int, status: int | None, wait: float,
                            failure: dict[str, Any]) -> None:
        self.meta["retry_waits"] += 1
        self._journal_diagnostic("model_retry_wait", layer=layer, attempt=attempt,
                                 status=status if type(status) is int and 100 <= status <= 599 else None,
                                 code=failure.get("code"), wait_s=round(wait, 2),
                                 reason=failure.get("message", "Model request failed")[:300])

    def _backoff(self, wait: float, reason: str, attempt: int, status: int | None = None, detail: str = "",
                 *, layer: str = "stream", max_retries: int | None = None) -> bool:
        # An explicitly configured legacy budget remains an additional cap on waits, not a request deadline.
        budget = self.cfg.get("retry_budget_s")
        if budget is not None and self._retry_waited + wait > float(budget):
            return False
        self._journal_retry_wait(layer, attempt + 1, status, wait, self._intercept_model_error())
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

    def fallback_http(self, detail: str, *, error: Exception | None = None) -> None:
        self._ws_off = True
        self._continuation_reasoning = None
        failure = self._intercept_model_error(error)
        self.meta["ws_fallbacks"] += 1
        self._journal_diagnostic("transport_fallback", from_transport="websocket", to_transport="http",
                                 detail=failure.get("message", "WebSocket retries exhausted")[:300])
        message = "Falling back from WebSockets to HTTPS transport."
        self.log(f"{message} {detail}")
        self.observe("transport_fallback", message=message, detail=detail[:2000])

    def _send_once(self, token: str | None, kind: str) -> dict[str, Any]:
        self._req, self._summary = None, ""
        self._pending_summaries = []
        self._response_started = False
        self._response_retry_after: float | None = None
        self._last_transport = "http"
        self._reasoning_items_in = 0
        self._continuation_reasoning = None
        self._keepalive_reply = self._keepalive_wire = None
        self._keepalive_policy = None
        generation = self.keepalive.invalidate()
        request = self._summary_request or self
        if self._in_turn and not self._compacting:
            if self._repetition.pending:
                # * Warming this exact prefix would replay a one-shot instruction.
                request = self._nudged_request()
            elif not self.keepalive.closed:
                self._keepalive_policy = self.keepalive_policy()
        t1 = now()
        try:
            out = self.provider.send(request, token, kind)
        except _providers.CliffUnavailable:
            # * No request went out, so there is no transport outcome to record.
            raise
        except BaseException as exc:
            aborted = self._cancel.is_set() and isinstance(exc, _ABORT_ERRORS)
            if isinstance(exc, Exception) and not isinstance(exc, Cancelled) and not aborted:
                self._pending_model_error = _errors.failure_fields(exc)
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
                if (exc.status < 500 or err.terminal or err.size_error or attempt == limit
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
        if exc.payload_too_large:
            # * This summary is also journaled. Gateways can echo private input or whole data URLs.
            return (f"The request is too large for {host} (HTTP {exc.status}). Reduce the size of the request "
                    "or its attachments. The text history was not shortened to address this error.")
        detail = error_detail(exc.body) if exc.status else exc.body
        # a sentence ends with a full stop, unless it ends with a link, which the stop would break when clicked
        detail = detail if detail.endswith((".", "!", "?")) or re.search(r"https?://\S+$", detail) else detail + "."
        chatgpt = self.meta.get("auth") == "chatgpt"
        env = _providers.key_env(self.cfg, self.provider)
        retried = f", still after retrying for {exc.retried_s:.0f}s" if exc.retried_s else ""
        status = exc.status
        if status == 0:
            return f"No answer from {host}{retried}: {detail}"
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
        self._pending_model_error = None
        self._retry_waited = 0.0
        try:
            return self._call_model()
        except Cancelled as exc:
            # * Stop can race the transport exception before the retry handler checks cancellation.
            if isinstance(exc.__context__, _ABORT_ERRORS):
                self._pending_model_error = None
            else:
                self._intercept_model_error()
            raise
        except Exception as exc:
            # * Only the caller knows whether a rejected history can be repaired or summarized.
            recoverable = isinstance(exc, (ModelError, _auth.NeedLogin))
            if recoverable and (self._in_turn or self._compacting):
                raise
            if recoverable or self._pending_model_error is not None:
                self._journal_model_error(self._take_model_error(exc), terminal=not self._compacting)
            raise

    def _call_model(self) -> dict[str, Any]:
        force_refresh = refreshed = False
        # * A media recovery or cliff call has one send and no nested retry budget.
        cliff = getattr(self._summary_request, "cliff", False)
        delayed = self._payload_retry or cliff
        waits = self._overload_waits if self._overload_waits is not None else []
        overload_limit = 0 if self._compacting or self._payload_retry else self._retry_limit("overload_max_retries")
        unreadable = retries = connection_retries = 0
        limit = self._retry_limit("stream_max_retries")
        last: Exception | None = None
        while True:
            self._check_cancel()
            retry_after, status, detail = None, None, ""
            self._req = None
            try:
                token, kind = self.credentials(force_refresh)
            except _providers.HTTPStatusError as exc:
                # * Policy guard denials from credentials() are non-retryable ModelErrors (HTTP 403).
                raise ModelError(exc.status, exc.body) from None
            except _auth.NeedLogin:
                raise
            except _auth.AuthError as exc:
                self._pending_model_error = _errors.failure_fields(exc)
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
            except _imagetool.ImageLimitError as exc:
                raise ModelError(0, str(exc)) from exc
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
                if last.size_error or cliff:
                    raise last from None
                if exc.status == 401 and kind == "chatgpt" and not refreshed and not delayed:
                    self._intercept_model_error()
                    refreshed = force_refresh = True
                    continue
                if last.terminal or (last.policy_capacity and exc.retry_after is None):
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
                if (cliff or last.terminal or image_input_error(exc.body) or last.size_error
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

    def sending(self, body: dict[str, Any], key: str) -> None:
        """Capture the exact request, including any cache breakpoints on Chat message parts."""
        self._reasoning_items_in = _providers.reasoning_items(body.get(key), messages=key == "messages")
        self._req = self.trace.request(body, key, self.meta["turn"])

    def _prompt_cache_block(self) -> dict[str, Any]:
        home = read_json(_auth.home() / "config.json", {})
        shared = home.get("prompt_cache", {}) if isinstance(home, dict) else {}
        local = self.cfg.get("prompt_cache", {})
        _prompt_cache.profiles(shared)
        _prompt_cache.profiles(local)
        return {key: {**local.get(key, {}), **shared.get(key, {})} for key in ("profiles", "keepalive")}

    def keepalive_policy(self) -> _keepalive.Policy | None:
        if self.read_only:
            return None
        try:
            policy = _keepalive.Policy.resolve(self._prompt_cache_block(), self.cfg)
            return policy if policy and (policy.options.auto_tools or self.keepalive_idle) else None
        except (OSError, UnicodeError, ValueError, TypeError, KeyError, RecursionError):
            return None

    def keepalive_profile_notice(self) -> dict[str, Any]:
        """Expose only the TTL decision, without route identifiers or request settings."""
        if self.read_only:
            return {}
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

    def _pricing_route(self) -> tuple[str, bool]:
        model = self.cfg.get("model")
        coding = _providers.kimi_coding(self.cfg)
        extra = self.cfg.get("request_extra")
        if coding and isinstance(extra, dict):
            model = extra.get("model", model)
        return str(model), coding

    def _keepalive_prices(self, endpoint: str, body: dict[str, Any]) -> dict[str, Any]:
        override = self.cfg.get("pricing_per_token")
        # * A host-only entry would also price unrelated paths on api.kimi.ai.
        if _providers.kimi_coding({"api_base": _keepalive_request.chat_base(endpoint)}):
            if isinstance(override, dict) and override:
                return {"input": 0, "cached_input": 0, "output": 0, **copy.deepcopy(override)}
            return _model_pricing.kimi_coding_pricing(str(body.get("model"))) or {}
        if isinstance(override, dict):
            return copy.deepcopy(override)
        host = urllib.parse.urlsplit(endpoint).hostname
        direct = KEEPALIVE_PRICE_HOSTS.get(host)
        if not direct or body.get("service_tier") not in (None, "default"):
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
        if auth == "chatgpt":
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
        model, coding = self._pricing_route()
        if request is not None:
            model = str(request.body.get("model") or model)
        override = coding and bool(self.cfg.get("pricing_per_token"))
        prefix = _keepalive.Prefix(policy, request, mode, ended, tokens, model, self.meta["turn"], prices, reason,
                                   pricing_override=override)
        self.keepalive.retain(generation, prefix)
        if reason and mode == "tools":
            try:
                self.journal("keepalive", mode=mode, reason=reason, dispatched=False, model=model)
            except OSError:
                pass
            self.observe("keepalive")

    def _outcome(self, ok: bool, **fields: Any) -> None:
        if self._req is not None:
            self.trace.response(self._req, ok, **fields)

    def account(self, resp: dict[str, Any]) -> None:
        u = resp.get("usage") or {}
        inp, cached, written, out, reasoning = _providers.token_counts(u)
        priced, coding = self._pricing_route()
        if getattr(self._summary_request, "cliff", False):
            priced = str(self._summary_request.cfg["model"])
        pr = self.cfg.get("pricing_per_token")
        reported_cost = _providers.reported_cost(u) if coding else _providers.usd_amount(u.get("cost_usd"))
        if not pr and reported_cost is None:
            pr = (_model_pricing.kimi_coding_pricing(priced) if coding
                  else PRICING.get(base_model(priced)) or cached_pricing(priced))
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
        # * Config can change without another call. Mixed usage cannot be attributed to the last selected model.
        m["cost_model"] = priced if not m["model_calls"] or m.get("cost_model") == priced else None
        at_api_prices = has_cost and (coding or m.get("auth") == "chatgpt")
        m["cost_at_api_prices"] = m.get("cost_at_api_prices") is True or at_api_prices
        m["model_calls"] += 1
        m["input_tokens"] += inp
        m["cached_tokens"] += cached
        m["cache_write_tokens"] = m.get("cache_write_tokens", 0) + written
        m["output_tokens"] += out
        m["reasoning_tokens"] += reasoning
        m["cost_usd"] = round(m["cost_usd"] + cost, 6)
        if m.get("run_cost_usd") is not None:
            m["run_cost_at_api_prices"] = m.get("run_cost_at_api_prices") is True or at_api_prices
            m["run_cost_usd"] = round(m["run_cost_usd"] + cost, 6) if has_cost else None
        m["last_context_tokens"] = inp
        self.context_est = None
        m["model_latency_s"] = round(m["model_latency_s"] + float(resp.get("_latency_s") or 0), 1)
        # * Intermediate WebSocket responses can be accounted before the main request commits its draft.
        committed = not self._compacting and not self.edited_pending
        accepted = m.get("pending_manual_images") if committed else None
        continuation = self._continuation_reasoning
        self.journal("model_call", request=self._req, model=resp.get("model"), request_model=priced,
                     **self._model_route(), **({"ws_continuation": True} if continuation is not None else {}),
                     reasoning_items_in=self._reasoning_items_in if continuation is None else 0,
                     reasoning_items_out=(_providers.reasoning_items(resp.get("output")) if continuation is None
                                          else continuation),
                     **({"accepted_images": accepted} if accepted else {}),
                     **({"purpose": "compaction"} if self._compacting else {}),
                     status=resp.get("status"), input_tokens=inp, cached_tokens=cached,
                     cache_write_tokens=written,
                     output_tokens=out, reasoning_tokens=reasoning, cost_usd=round(cost, 6) if has_cost else None,
                     latency_s=round(float(resp.get("_latency_s") or 0), 1), incomplete=resp.get("incomplete_details"))
        if committed:
            m.pop("pending_manual_images", None)
            m.pop("rollback_manual_images", None)
        if not self._compacting:
            self.observe("usage")

    def compaction_event(self, kind: str, **fields: Any) -> None:
        self.journal(kind, **fields)
        self.observe(kind, **fields)

    def compact_context(self, *, force: bool = False) -> bool:
        if _compaction.has_messages_override(self):
            self.compaction_event("compaction_failed", error="request_extra.messages replaces the local history")
            return False
        opts = _compaction.settings(self.cfg)
        view = self.items if _shellenv.vanilla_enabled() else self._request_items()
        before = _compaction.context_tokens(self, view)
        # Off, compaction is still a last resort at the window's edge: a turn that overflows is lost anyway, and a
        # model that keeps its own context short never gets there. The person's start point is for opting in.
        limit = _compaction.threshold(self.cfg, opts if opts["enabled"] else {**opts, "threshold_tokens": None})
        if not force and (limit is None or before <= limit):
            return False
        registry = self.meta["user_origins"]
        journal = self.log_dir / "journal.jsonl"
        try:
            with self._journal_lock:
                prior = _rolling.locate(self.items, registry, self.provider.name, journal, cutting=True)
                prepared = _compaction.prepare(self.items, opts["keep_recent_tokens"],
                                               use_previous=prior is not None and prior.index == 0)
                if prepared is not None and prior and prior.index >= prepared["cut"]:
                    # * A manual move left the previous summary in the native suffix.
                    return False
        except (OSError, ValueError, RecursionError):
            self.compaction_event("compaction_failed", error="cannot identify the previous summary")
            return False
        if prepared is None:
            return False
        anchors = _checkpoint_summaries.rolling_anchors(self, prepared["cut"])
        if prior:
            anchors.discard(prior.index)
        elif _compaction.wrapper_text(self.items[0]):
            anchors.add(0)
        if len(anchors) == prepared["cut"]:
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
                self._check_cancel()
                limit = original_cfg.get("max_cost_usd")
                if parts and limit and self.meta["cost_usd"] >= float(limit):
                    raise ValueError("the cost limit prevents finishing the summary")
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
            self._check_cancel()
            if isinstance(exc, ModelError) and exc.payload_too_large:
                # * The summary request contains no images. Do not evict unrelated attachments or send a main call.
                self.compaction_event("compaction_failed", error=self.failure_text(exc))
                raise
            # Keep the error out of model context; the person's original history remains authoritative.
            if isinstance(exc, (ModelError, _auth.NeedLogin)):
                self._intercept_model_error(exc)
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
        wrapped = _compaction.PREFIX + summary + _compaction.SUFFIX
        wrapper = self.provider.user([{"type": "input_text", "text": wrapped}])
        replacement = [wrapper, *(original[i] for i in sorted(anchors)), *prepared["kept"]]
        if (not summary or
                _compaction.estimate_history(self, replacement) >= _compaction.estimate_history(self, original)):
            self.compaction_event("compaction_failed", error="the summary would not reduce the context")
            return False
        # * A concurrent transcript edit must win over the summary of the old version.
        if self.transcript_sha != original_sha:
            self.compaction_event("compaction_failed", error="the transcript changed while summarizing; kept the edit")
            return False
        try:
            with self._journal_lock:
                binding = _rolling.bind(journal, registry, original, self.provider.name,
                                        prepared["cut"], prior, wrapped)
            self.bash_jobs.confirm_before_conversion()
        except (OSError, ValueError, RecursionError) as exc:
            self.compaction_event("compaction_failed", error=str(exc))
            return False
        self._check_cancel()
        archive = self.out_dir / f"compaction-{self.meta['turn']:04d}-{uuid.uuid4().hex[:8]}.json"
        write_json(archive, {"items": original})
        self.trace.edit(self.meta["turn"], "compaction", original, replacement)
        self.items = replacement
        self._snapshot_origins()
        _manual_images.retain(self.meta, original, replacement, self.provider.name)
        self.meta["user_origins"] = user_origins(self.meta, prepared["kept"], provider=self.provider.name,
                                                 before_compaction=original, retained_anchors=anchors)
        updated = self.meta["user_origins"]
        updated["rolling_summary"] = binding
        if user_digest(wrapper, self.provider.name) in updated["digests"]:
            # * Inserting a service wrapper can shift the rank of an identical literal already in the suffix.
            matches = _user_origins.positions(updated, replacement[1:], self.provider.name)
            shifted = {i + 1: n for i, n in matches.items()}
            _user_origins.rebind_copies(updated, replacement, self.provider.name, shifted)
        self.request_ends = []
        self.meta.pop("compaction_usage", None)
        self._main_usage = None
        self.context_est = _compaction.context_tokens(self)
        self.edited_pending = True
        self.compact_anchor()
        _cliff.reset_notice(self, _compaction.context_tokens(self, self._request_items()))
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
        if (options["enabled"] and self._tool_allowed("bash_jobs")
                and (args.get("background") or options.get("auto_background"))):
            return self.bash_jobs.reserve()
        return None

    @staticmethod
    def _check_cmd_directory(directory: Path) -> None:
        # * CMD can silently fall back to the Windows directory for UNC working directories.
        if directory.drive.startswith("\\\\") and not re.fullmatch(r"\\\\[?.]\\[A-Za-z]:", directory.drive):
            raise ValueError("CMD does not support a UNC working directory")

    def tool_bash(self, args: dict[str, Any], k: int) -> str:
        call = getattr(self._shell_call, "current", None)
        call_id = call.call_id if call else None

        def reject(message: str, error_kind: str = "invalid_args") -> str:
            if call_id is not None:
                self.journal("tool_error", tool=self.command_tool, error=message[:3000], call_id=call_id,
                             error_kind=error_kind)
            return message

        if _subagent.tools_disabled():
            return reject(f"{self.command_tool}: tools are disabled for this process; nothing was run", "disabled")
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
        explicit_cwd = "cwd" in args
        if explicit_cwd:
            requested = args["cwd"]
            if not isinstance(requested, str) or not requested.strip():
                return reject(f"{tool_name}: cwd must be a non-empty directory path; nothing was run")
            try:
                path = Path(requested)
                if windows and not path.root and re.fullmatch(r"[A-Za-z]:", path.drive):
                    raise ValueError("drive-relative paths are not supported")
                directory = Path(cwd) / path
                if windows and tool_name == "cmd":
                    self._check_cmd_directory(directory)
                directory = directory.resolve(strict=True)
                if windows and tool_name == "cmd":
                    self._check_cmd_directory(directory)
                    if directory.drive.startswith("\\\\"):
                        local = Path(str(directory)[4:])
                        if not local.samefile(directory):
                            raise ValueError("CMD needs an equivalent drive-letter path")
                        directory = local
                is_directory = directory.is_dir()
            except (OSError, ValueError, RuntimeError) as exc:
                return reject(f"{tool_name}: invalid cwd ({exc}); nothing was run")
            if not is_directory:
                return reject(f"{tool_name}: cwd is not a directory; nothing was run")
            cwd = str(directory)
        job = call.job if call else self._plan_bash(args)
        if job is None and not explicit_cwd:
            Path(cwd).mkdir(parents=True, exist_ok=True)
        outfile = self.out_path(k)
        env = _shellenv.filter_env(dict(os.environ), self.cfg.get("shell_environment_policy"))
        _subagent_progress.mark_shell_inheritance(env)
        env["FREEHAND_SESSION"] = str(self.h)
        if windows:
            env.pop("FREEHAND_UPDATE_TURN", None)
            if cursor := self.update_cursor():
                env["FREEHAND_UPDATE_TURN"] = cursor
        if self.pre_bash_hook:
            blocked = self.pre_bash_hook(cmd)
            if blocked:
                return reject(f"{tool_name}: blocked by hook: {blocked}", "disabled")
        if job and not explicit_cwd:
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
            header = f.write(f"$ {cmd}\n".encode())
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
                    rc = self.bash_jobs.wait_for_handoff(job, p, f, header, timeout, background=background,
                                                         activity=activity, resources=shell_args)
                    if rc is None:
                        receipt = self.bash_jobs.start(
                            job, p, shell_args, f, activity=activity, parent=call_id or str(k), command=cmd,
                            description=args.get("description"), cwd=cwd, started=t1)
                        self.meta["bash_calls"] += 1
                        self.journal("tool_result", call_id=call_id or str(k), background=True,
                                     output=receipt["output_log"], **receipt)
                        self._check_cancel()
                        if call is not None:
                            call.outcome = (receipt["status"], receipt["bytes_written"], receipt["tail"])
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
                head = f.read(2_000_000)
                f.seek(size - 2_000_000)
                end = f.read()
                marker = f"\n…[{size - 4_000_000} bytes omitted here; full output: {outfile}]…\n".encode()
                raw = head + marker + end
                if call is not None:
                    call.outcome = (rc, killed, size, sha(head), sha(end))
        text = raw.decode("utf-8", errors="replace")
        prefix = f"$ {cmd}\n"
        text = text[len(prefix):] if text.startswith(prefix) else text
        self.meta["bash_calls"] += 1
        shown = truncate_middle(text, int(self.cfg.get("tool_output_max_chars") or 40000), str(outfile))
        if call is not None and shown != text and call.outcome is None:
            # * Changes in omitted text count, the generated log path does not.
            call.outcome = (rc, killed, sha(raw))
        tail = f"[killed after {timeout}s timeout]" if killed else f"[exit {rc}, {dur:.1f}s]"
        result = (shown.rstrip("\n") + "\n" if shown.strip() else "") + tail
        self.journal("tool_result", tool=tool_name, exit_code=rc, killed=killed, duration_s=round(dur, 1),
                     chars=len(text), output=str(outfile), call_id=call_id or str(k), text=result)
        return result

    def update_cursor(self) -> str | None:
        """A stale child command cannot bind a later submission in the same session directory."""
        if not self.steerable or not self._in_turn:
            return None
        turn = self._checkpoint_id
        if self._prepared_retry and not self._prepared_retry.get("headless"):
            turn = self._prepared_retry["id"]
        entries = self.meta["user_origins"]["entries"]
        if turn and entries and (user := entries[-1].get("msg_id")):
            return f"{turn}:{user}"
        return None

    def _retain_session(self, *, create_parents: bool = True) -> None:
        # * The last child can outlive its submitting thread. Keep the same OS lock across that handoff.
        with self._session_guard:
            if not self._session_refs:
                path = _filelock.session_lock_path(self.h)
                if create_parents and os.name != "nt":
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
        if self.read_only:
            raise SessionConfigError(_legacy.CONTINUE)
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
                self.timers.reopen()
                try:
                    with self._meta_lock:
                        _routes.recover(self.h)
                except (OSError, ValueError, RecursionError) as exc:
                    raise SessionConfigError("Cannot recover the interrupted API switch. "
                                             "Check the session files and retry.") from exc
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
    def submission(self, *, cold_start: bool = False, retry_id: str | None = None,
                   checkpoint_id: str | None = None) -> Iterator[None]:
        """Keep message preparation, submit and checkpoint finalization under one foreground lease."""
        with self._session_lock():
            if cold_start:
                # * Loading between another writer's transcript and metadata saves can journal a false edit.
                self.start()
                if self.read_only:
                    raise SessionConfigError(_legacy.CONTINUE)
            if retry_id is not None and retry_id != self.model_retry_id(verify_items=True):
                raise SessionConfigError("This failed request is no longer current. Reload the conversation.")
            # * Reject a stale or unusable route before the interface persists attachments or a checkpoint.
            self.sync()
            self._prepared_submit = threading.get_ident()
            self._checkpoint_id = checkpoint_id
            self._prepared_retry = self.meta["model_retry"] if retry_id is not None else None
            try:
                yield
            finally:
                self._prepared_submit = None
                self._checkpoint_id = None
                self._prepared_retry = None

    # * Loop
    def _clock_line(self, wall: float, tick: float) -> str:
        run = tick - self._run_started if self._run_started is not None else 0
        session = wall - self.meta["t0"]
        return f"{_timers.local(wall)} | run {_timers.duration(run)} (session {_timers.duration(session)})"

    def compact_anchor(self) -> None:
        self.append_note(self._compact_anchor_text(self.context_est))

    def _compact_anchor_text(self, estimate: int) -> str:
        """A new tail anchor replaces the clocks discarded with the compacted history."""
        wall = now()
        return (f"[harness] compacted | est. ~{estimate:,} tokens | "
                + self._clock_line(wall, monotonic()) + self.timers.summary(wall))

    def status_line(self) -> str:
        m = self.meta
        cost = f" | ${m['cost_usd']:.2f}" if m.get("cost_known", True) else ""
        window = f"/{int(self.cfg['context_window']):,}" if self.cfg.get("context_window") else ""
        edited = ""
        if self.edited_pending:
            estimate = f"; est. ~{self.context_est:,} tokens" if self.context_est is not None else ""
            edited = f" (transcript edited since{estimate})"
        wall, tick = now(), monotonic()
        line = (f"[harness] turn {m['turn']} | prev request: {m['last_context_tokens']:,}{window} input tokens{edited}"
                f" | total in {m['input_tokens']:,} (cached {m['cached_tokens']:,}) out {m['output_tokens']:,}{cost}"
                f" | {self._clock_line(wall, tick)}")
        if self._step_started is not None and tick - self._step_started >= 60:
            line += f" | step +{_timers.duration(tick - self._step_started)}"
        count = m.get("subagents_count") or 0
        if count > 0:
            duration_min = (m.get("subagents_duration_s") or 0.0) / 60.0
            price = _subagent_usage.delegation_cost(m)
            line += f" | subagents {count} ({duration_min:.1f}m, {price})"
        return line

    def _save_stopped_tail(self) -> None:
        # * A noop checkpoint can leave a completed tool pair outside the last save. There is no retry receipt.
        # * Otherwise leave the rejected revision intact, including a newer on-disk edit awaiting adoption.
        if len(self.items) > self.saved_len or self.transcript_sha != self.meta["transcript_sha"]:
            self.load_transcript_if_edited(when="mid-turn")
            self.save_transcript(checkpoint=bool(self.transcript_sha))

    def _write_result(self, status: str, summary: str) -> None:
        (self.log_dir / "result.md").write_text(f"# {status}\n\n{summary}\n", encoding="utf-8")

    def finish(self, status: str, summary: str) -> None:
        self.meta["status"] = status
        self.meta["finish_summary"] = summary
        self._write_result(status, summary)
        self.journal("finish", status=status, summary=summary[:2000], **self._turn_error)
        if status == "payload_too_large" or self._turn_error:
            self._save_stopped_tail()
        else:
            self.save_transcript()
        self.save_meta()
        cost = f"${self.meta['cost_usd']:.2f}" if self.meta.get("cost_known", True) else "cost unknown"
        self.log(f"finished: {status} after {self.meta['turn']} turns, {cost}")

    def start(self) -> bool:
        """Load state, config and prompt. Returns whether an earlier run of this session was resumed."""
        if self._foreground_owner != threading.get_ident() and _routes.pending(self.h):
            with self._session_lock():
                return self.start()
        self.load_config()
        self.ensure_route_policy()
        meta = read_json(self.state_dir / "meta.json", {}) or {}
        name = meta.get("transcript_provider") or self.cfg.get("provider") or _providers.RESPONSES
        self.read_only = _legacy.unsupported(self.cfg) or name in (_legacy.ANTHROPIC, _legacy.COPILOT)
        if self.read_only:
            # * Viewing a retired route cannot repair history, restore jobs or trigger network activity.
            self.provider = _legacy.Transcript(name)
            self.cfg.update(provider=name, next_question=False)
            self.meta.update(meta)
            self.items, self.legacy_recovered = _legacy.view_items(self.h)
            self.state_loaded = True
            return bool(meta or self.items)
        resumed = self.load_state()
        self._resumed = resumed
        self._resume_timers_pending = resumed
        self.timers.reopen()
        self.state_loaded = True
        self._restore_bash_jobs()
        previous = getattr(self, "provider", None)
        if hasattr(previous, "close"):
            previous.close()
        self.provider = _providers.get(self.cfg.get("provider"))
        self.load_prompt()
        self.meta["src_hash"] = src_hash(RUNTIME_DIR)   # the code running now is what is on disk
        if resumed and self._foreground_owner is None and self.items and _context_updates.baseline(
                self.meta["user_origins"]):
            try:
                self.resume_context()
            except SessionBusy:
                # * A second controller may only observe the current owner. Its next submit checks again.
                pass
        return resumed

    def resume_context(self) -> None:
        """A session can resume without delivering another prompt. Only a lease holder can publish its updates."""
        if self.read_only or not self.items or _shellenv.vanilla_enabled():
            return
        if self._foreground_owner != threading.get_ident():
            with self.configuring():
                self.resume_context()
            return
        registry = self.meta["user_origins"]
        if not registry["entries"] or not self.transcript_sha:
            return
        if self.meta.get("transcript_sha"):
            if self.meta["transcript_sha"] != self.transcript_sha:
                return
        elif (not registry["complete"] or not any(e.get("preamble", {}).get("base") for e in registry["entries"])
              or len(_user_origins.positions(registry, self.items, self.provider.name)) != len(registry["entries"])):
            # * A legacy snapshot can lack a file revision. Require the full bound sequence in that case.
            return
        changes = _context_updates.prepare(self)
        changes.routes(self._settings_models)
        saved = _context_updates.rollback(self, changes)
        if not changes.notices and not saved.notices:
            backup = self.meta.get("rollback_user_origins")
            if (changes.state != _context_updates.baseline(registry)
                    or backup and saved.state != _context_updates.baseline(backup)):
                changes.commit(registry)
                if backup:
                    saved.commit(backup)
                self.save_meta()
            return
        # * Do not replace a competing transcript edit or insert a user message inside an unfinished tool group.
        if (self.provider.open_calls(self.items)
                or sha((self.h / "transcript.json").read_bytes()) != self.transcript_sha):
            return
        updates = changes.items(self.provider)
        if self.edited_pending:
            self._snapshot_origins()
            rollback = self._pending_rollback()
            if (not isinstance(rollback, dict) or not isinstance(rollback.get("items"), list)
                    or not all(isinstance(item, dict) for item in rollback["items"])):
                raise SessionConfigError("Cannot preserve context updates in the saved rollback history.")
            write_json(self._last_good, {**rollback, "items": [*rollback["items"], *saved.items(self.provider)]})
            saved.commit(self.meta["rollback_user_origins"])
        self.keepalive.invalidate()
        previous = self.transcript_sha
        self.items.extend(updates)
        changes.commit(self.meta["user_origins"])
        self.save_transcript()
        self.save_meta()
        # * Only a successful refresh by this lease holder can explain a changed hash on cold Desktop startup.
        self.resume_context_change = previous, self.transcript_sha

    def run(self, on_cancel: Callable[[], None] | None = None, *, task_display: str | None = None,
            preamble: dict[str, Any] | None = None) -> int:
        """Run task.md. An optional cancellation handler owns cleanup of the active turn under its lease."""
        with self._session_lock():
            resumed = self.start()
            if self.read_only:
                self.log(_legacy.CONTINUE)
                return 2
            self._run_started = monotonic()
            if not resumed:
                tf = self.h / "task.md"
                task = tf.read_text(encoding="utf-8") if tf.exists() else "No task given."
                self.items = []
                self._deliver_prompt(task, preamble=preamble, headless=True, **message_origin(task_display, None))
                self.save_transcript()
                self.save_meta()
                self.log(f"start: model={self.cfg['model']} effort={self.cfg['reasoning_effort']} "
                         f"api={self.cfg['api_base']}")
            else:
                self.repair_tool_pairs()
                self.resume_context()
                self.log(f"resumed at turn {self.meta['turn']} ({len(self.items)} items)")
            # * Only the initialized turn belongs to this caller. Never retry a partially completed finish.
            try:
                status, summary = self.run_turn(interactive=False)
            except (Cancelled, KeyboardInterrupt):
                if on_cancel is not None:
                    on_cancel()
                raise
            self.finish(status, summary)
            return 1 if status in HEADLESS_FAILURES else 0

    def add_user_context(self, text: str) -> None:
        """Interactive, between turns: something the person shares without asking for a turn (e.g. `!command`).
        Raises SessionBusy while another Freehand process runs a turn of this session."""
        self.keepalive.invalidate()
        with self._session_lock():
            self.sync()
            self.load_transcript_if_edited(when="between turns")
            self.items.append(self._deliver_user(text, context_only=True))
            self.meta["last_activity_at"] = now()
            self.save_transcript()
            self.save_meta()

    def submit(self, text: str | None, images: list[dict[str, Any]] | None = None, clear_cancel: bool = True,
               on_cancel: Callable[[], None] | None = None, *, follow_up: bool = False,
               interactive: bool = True, display: str | None = None, source: str | None = None,
               preamble: dict[str, Any] | None = None, context_only: bool = False,
               _handoff: tuple[_timers.MessageReceipt, bool] | None = None) -> tuple[str, str]:
        """Add the person's message or continue a validated failed request (text=None). Return (status, summary or
        reply text). A turn the person stops is tidied here (*on_cancel*, by default interrupted()) before Cancelled or
        KeyboardInterrupt goes on to the caller."""
        received_at = now()
        prepared = self._prepared_submit == threading.get_ident()
        if (text is None) != (prepared and self._prepared_retry is not None):
            raise SessionConfigError("A retry requires a current failed request.")
        self.keepalive.invalidate()
        with self._session_lock(submitting=True):
            if not prepared:
                self.sync()
            # * Direct input uses the latest lease owner's activity. Queued input already has its snapshot.
            if follow_up and _handoff:
                receipt, steer = _handoff
                handoff_mode = "steer" if steer else "queue"
            else:
                receipt, handoff_mode = self._message_receipt(received_at), None
            turn_started = False
            try:
                if text is not None and not follow_up and not context_only:
                    self.meta.update(run_cost_usd=0.0, run_cost_at_api_prices=False)
                    self._run_started = monotonic()
                if clear_cancel:
                    self.reset_cancel()
                self._check_cancel()
                if not context_only:
                    self._refresh_optional_tools()
                if self._timer_prompt != self.timer_enabled:
                    self._apply_prompt_notes()
                if text is not None:
                    try:
                        self.load_transcript_if_edited(when="between turns")
                    except (OSError, ValueError, RecursionError) as exc:
                        if not images:
                            raise
                        # * No receipt for this input exists yet, even if adoption of an earlier edit failed.
                        raise _attachments.DeliveryError(
                            "Cannot accept the edited transcript before delivery.") from exc
                    self.repair_tool_pairs()
                    self.flush_notes()
                    fields: dict[str, Any] = message_origin(display, source)
                    if not interactive:
                        fields["headless"] = True
                    if context_only:
                        fields["context_only"] = True
                    self._deliver_prompt(text, images or [], preamble=preamble, _receipt=receipt,
                                         handoff_mode=handoff_mode, **fields)
                    if not context_only:
                        refs = self.meta["user_origins"]["entries"][-1].get("attachments", []) if images else []
                        self.observe("user_delivered", pictures=[Path(r["path"]).name for r in refs])
                else:
                    # * Another window watches the journal for a lease handoff, even before any output arrives.
                    self.journal("model_retry", retry_id=self.meta["model_retry"]["id"])
                turn_started = True
                self.meta["status"] = "running"
                if text is not None:
                    self.save_transcript()
                else:
                    self.meta.pop("model_retry", None)
                self.save_meta()
                status, summary = self.run_turn(interactive=interactive)
            except (Cancelled, KeyboardInterrupt):
                self.drain_background_jobs(cancel=True)
                # * A UI may already own a checkpoint. Headless must not finalize the previous turn during setup.
                if on_cancel is None:
                    self.interrupted()
                elif interactive or turn_started:
                    on_cancel()
                raise
            self.meta["status"] = "idle" if status in ("replied", "done") else status
            self.meta["finish_summary"] = None if status in ("replied", "done") else summary
            if status == "payload_too_large" or self._turn_error:
                self._save_stopped_tail()
            if self._turn_error and not interactive:
                self._write_result(status, summary)
            if status in ("error", "payload_too_large"):
                retry = self._retry_receipt() if self._failed_request and self._req is not None else None
                # * A Web continuation of a headless turn still has no message checkpoint of its own.
                previous = self._prepared_retry
                headless = not interactive if previous is None else previous.get("headless") is True
                if retry and headless:
                    retry["headless"] = True
                offset = self.journal("turn_end", status=status, summary=summary, **self._turn_error,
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
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            self.log(f"Cannot preserve the failed request for retry: {type(exc).__name__}")
            return None
        return {"id": uuid.uuid4().hex, "session": self.h.name, "turn": self.meta["turn"],
                "sha": self.transcript_sha, "unreported_origins": self._unreported_origins}

    def interrupted(self) -> None:
        """The person stopped the turn. Close tool calls left without a result so the transcript stays valid.
        submit() calls this itself, under the session lock; call it only for a turn that did not go through it."""
        if self.bash_jobs.staged or self.timers.pending:
            self.load_transcript_if_edited(when="mid-turn")
        self._close_interrupted_calls()
        self._turn_error = {}
        self.notes.append("[harness] the user interrupted your previous turn.")
        self.journal("interrupt")
        self.meta["status"] = "idle"
        self.meta["last_activity_at"] = now()
        self.timers.idle()
        self._cancel.clear()
        self.save_transcript()
        self.save_meta()

    def _read_tool_call(self, number: int, call: dict[str, Any]) -> _ToolCall:
        return _tool_dispatch.read_tool_call(self, number, call, self._tool_deps())

    def _parallel_subagent(self, call: _ToolCall) -> bool:
        return _tool_dispatch.parallel_subagent(self, call)

    def _tool_start(self, call: _ToolCall) -> None:
        _tool_dispatch.tool_start(self, call)

    def _tool_end(self, call: _ToolCall, result: str, *, cancelled: bool = False,
                  append_result: bool = True, **metadata: Any) -> str:
        return _tool_dispatch.tool_end(self, call, result, cancelled=cancelled,
                                       append_result=append_result, **metadata)

    def _insert_result(self, item: dict[str, Any], image: dict[str, Any] | None = None) -> None:
        _tool_dispatch.insert_result(self, item, image)

    def _close_interrupted_calls(self) -> None:
        _tool_dispatch.close_interrupted_calls(self)

    def _run_image_tool(self, call: _ToolCall) -> None:
        _tool_dispatch.run_image_tool(self, call, self._tool_deps())

    def _run_file_tool(self, call: _ToolCall) -> BaseException | None:
        return _tool_dispatch.run_file_tool(self, call, self._tool_deps())

    def _checkpoint_end(self, call: _ToolCall, details: dict[str, Any], *, append_result: bool = True,
                        **sizes: int | None) -> None:
        _tool_dispatch.checkpoint_end(self, call, details, append_result=append_result, **sizes)

    def _run_checkpoint_tool(self, call: _ToolCall) -> _Checkpoint | None:
        return _tool_dispatch.run_checkpoint_tool(self, call, self._tool_deps())

    def _turn_notes(self) -> None:
        _tool_dispatch.turn_notes(self)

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

    def _apply_checkpoint(self, plan: _Checkpoint, before: int) -> bool:
        return _tool_dispatch.apply_checkpoint(self, plan, before, self._tool_deps())

    def _apply_cliff(self, response: dict[str, Any], threshold: int) -> bool:
        return _tool_dispatch.apply_cliff(self, response, threshold, self._tool_deps())

    def _run_todo_tool(self, call: _ToolCall) -> None:
        _tool_dispatch.run_todo_tool(self, call, self._tool_deps())

    def _run_tool(self, call: _ToolCall) -> BaseException | _Checkpoint | None:
        return _tool_dispatch.run_tool(self, call, self._tool_deps())

    def _run_subagent_wave(self, wave: list[_ToolCall]) -> BaseException | None:
        return _tool_dispatch.run_subagent_wave(self, wave, self._tool_deps())

    def _run_tools(self, calls: list[dict[str, Any]]) -> _Checkpoint | None:
        return _tool_dispatch.run_tools(self, calls, self._tool_deps())

    def _run_tool_series(self, calls: list[dict[str, Any]]) -> _Checkpoint | None:
        return _tool_dispatch.run_tool_series(self, calls, self._tool_deps())

    def _tool_deps(self) -> _tool_dispatch.ToolDependencies:
        return _tool_dispatch.ToolDependencies(
            cancelled=Cancelled,
            session_busy=SessionBusy,
            invalid_arguments=invalid_arguments,
            truncate_middle=truncate_middle,
            sha=sha,
            write_json=write_json,
        )

    def _loop_deps(self) -> _loop.LoopDependencies:
        return _loop.LoopDependencies(
            monotonic=monotonic,
            retry_delay_s=lambda: RETRY_DELAY_S,
            write_json=write_json,
            model_error=ModelError,
            unpaired=UNPAIRED,
            image_input_error=image_input_error,
            usage_limit_code=USAGE_LIMIT_CODE,
            continue_text=_legacy.CONTINUE,
            auth=_auth,
            compaction=_compaction,
            progress=_progress,
            subagent=_subagent,
        )

    def run_turn(self, interactive: bool = False) -> tuple[str, str]:
        """Call the model and run its tools until the turn ends; returns (status, summary). A turn ends when the model
        replies without a tool call (summary = the reply; status "done" headless, "replied" interactive) or a stop
        condition is reached."""
        if self._run_started is None:
            # * A cold retry has no earlier monotonic baseline in this process.
            self._run_started = monotonic()
        return _loop.run_turn(self, interactive, self._loop_deps())

    def _run_turn(self, interactive: bool) -> tuple[str, str]:
        return _loop.run_turn_loop(self, interactive, self._loop_deps())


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
