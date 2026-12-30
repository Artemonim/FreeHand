"""Tool call parsing, execution and result accounting for the runtime's Agent host."""
from __future__ import annotations

import contextlib
import json
import os
import stat
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

try:
    from . import attachments as _attachments
    from . import atomicfile as _atomicfile
    from . import bash_jobs as _bash_jobs
    from . import checkpoint_store as _checkpoint_store
    from . import checkpoint_summaries as _checkpoint_summaries
    from . import checkpointtool as _checkpointtool
    from . import cliff as _cliff
    from . import compaction as _compaction
    from . import context_updates as _context_updates
    from . import fileread as _fileread
    from . import filetools as _filetools
    from . import imagetool as _imagetool
    from . import manual_images as _manual_images
    from . import rolling as _rolling
    from . import route_policy as _route_policy
    from . import session_history as _session_history
    from . import subagent as _subagent
    from . import todotool as _todotool
    from . import tools_registry as _tools_registry
    from . import user_origins as _user_origins
except ImportError:
    import attachments as _attachments
    import atomicfile as _atomicfile
    import bash_jobs as _bash_jobs
    import checkpoint_store as _checkpoint_store
    import checkpoint_summaries as _checkpoint_summaries
    import checkpointtool as _checkpointtool
    import cliff as _cliff
    import compaction as _compaction
    import context_updates as _context_updates
    import fileread as _fileread
    import filetools as _filetools
    import imagetool as _imagetool
    import manual_images as _manual_images
    import rolling as _rolling
    import route_policy as _route_policy
    import session_history as _session_history
    import subagent as _subagent
    import todotool as _todotool
    import tools_registry as _tools_registry
    import user_origins as _user_origins


@dataclass(frozen=True)
class ToolDependencies:
    """Runtime helpers owned by the Agent facade and used by tool dispatch."""

    cancelled: type[Exception]
    session_busy: type[Exception]
    invalid_arguments: Callable[..., str | None]
    truncate_middle: Callable[[str, int, str | None], str]
    sha: Callable[[bytes], str]
    write_json: Callable[..., bytes]


@dataclass
class _ToolCall:
    number: int
    provider_id: Any
    name: str | None
    args: Any
    error: str | None
    prepared: list[_subagent._Call] | None = None
    job: _bash_jobs._Job | None = None
    error_kind: str | None = None
    outcome: Any = None

    @property
    def display_args(self) -> dict[str, Any]:
        if self.name == "session_history":
            if self.error:
                return {}
            return {"action": "search"} if "query" in self.args else self.args
        if self.name == "view_image" and self.error:
            return {}
        if self.name in _filetools.ALL_NAMES:
            return _filetools.display_args(self.name, self.args)
        if self.name == "todo":
            # * Only committed items belong in the display. A proposal can be invalid or fail to save.
            action = self.args.get("action") if isinstance(self.args, dict) else None
            return {"action": action} if action in _todotool.ACTIONS else {}
        if self.name == "timer":
            return {"action": self.args["action"]} if not self.error else {}
        if self.name == "checkpoint":
            # * A failed proposal must not appear as committed memory in the display.
            keep = self.args.get("keep_recent_turns") if isinstance(self.args, dict) else None
            action = self.args.get("action") if isinstance(self.args, dict) else None
            visible = {"keep_recent_turns": keep} if type(keep) is int else {}
            if action in _checkpointtool.ACTIONS:
                visible["action"] = action
            return visible
        return self.args if isinstance(self.args, dict) else {}

    @property
    def call_id(self) -> str:
        return str(self.provider_id or self.number)


@dataclass
class _Checkpoint:
    call: _ToolCall
    block_edit: bool


def _tool_allowed(name: Any) -> bool:
    return _route_policy.tool_allowed(_route_policy.env_allowed_tools(), name)


def read_tool_call(agent: Any, number: int, call: dict[str, Any], deps: ToolDependencies) -> _ToolCall:
    name = call.get("name")
    allow = _route_policy.env_allowed_tools()
    policy_allowed = _route_policy.tool_allowed(allow, name)
    bash_jobs_allowed = _route_policy.tool_allowed(allow, "bash_jobs")
    background_capable = agent.cfg["bash_jobs"]["enabled"] and bash_jobs_allowed
    try:
        reject_duplicates = name in ("todo", "checkpoint", "session_history", "timer")
        args = json.loads(call.get("arguments") or "{}",
                          object_pairs_hook=_todotool.unique_fields if reject_duplicates else None)
    except (ValueError, TypeError, RecursionError) as exc:
        args, error = {}, f"{name}: arguments are not valid JSON ({exc})"
        error_kind = "invalid_json"
    else:
        if policy_allowed:
            needs_model = _subagent.validation_model_required(agent, args) if name == "subagent" else True
            error = call.get("invalid") or deps.invalid_arguments(
                name, args, subagent_model_required=needs_model,
                background_capable=background_capable)
            error_kind = "invalid_args" if error else None
        else:
            args, error, error_kind = {}, None, None
    if not policy_allowed:
        args = {}
        error = f"{name}: tool is not allowed by allowed_tools policy; nothing was run"
        error_kind = "disabled"
    elif (allow is not None and name in _tools_registry.COMMAND_TOOLS and not bash_jobs_allowed
          and isinstance(args, dict)):
        if "background" in args and type(args["background"]) is not bool:
            error, error_kind = f"{name}: background must be true or false; nothing was run", "invalid_args"
        elif args.get("background") is True:
            error = f"{name}: background requires bash_jobs which is not allowed by policy; nothing was run"
            error_kind = "invalid_args"
    elif (allow is not None and name == "subagent" and isinstance(args, dict)
          and args.get("background") is True
          and not _route_policy.tool_allowed(allow, "subagent_jobs")):
        error = "subagent: background requires subagent_jobs which is not allowed by policy; nothing was run"
        error_kind = "invalid_args"
    parsed = _ToolCall(number, call.get("call_id"), name, args, error, error_kind=error_kind)
    if name == agent.command_tool and error is None and not _subagent.tools_disabled():
        parsed.job = agent._plan_bash(args)
    return parsed


def parallel_subagent(agent: Any, call: _ToolCall) -> bool:
    if (not _tool_allowed(call.name) or call.name != "subagent" or call.error or call.args.get("background")
            or call.args.get("execution") != "parallel"):
        return False
    agent._check_cancel()
    call.prepared = _subagent.prepare(agent, call.args)
    return not call.prepared[0].reason


def tool_start(agent: Any, call: _ToolCall) -> None:
    agent.meta["tool_calls"] += 1
    args = call.display_args
    private = (*_filetools.ALL_NAMES, "view_image", "checkpoint", "todo", "session_history", "timer")
    logged = args if call.name in private else call.args
    # * Keep the original checkpoint proposal available after a later merge or drop, outside display arguments.
    original = {}
    if call.name == "checkpoint" and not call.error:
        original["text"] = json.dumps(call.args, ensure_ascii=False)
    agent.journal("tool_call", tool=call.name, args=json.dumps(logged, ensure_ascii=False), call_id=call.call_id,
                  **original)
    output = None
    if call.name == agent.command_tool and call.error is None:
        output = str(call.job.log_path if call.job else agent.out_path(call.number))
    agent.observe("tool_start", name=call.name, args=args, output=output, call_id=call.call_id)


def _runtime_error_kind(exc: Exception) -> str:
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
        return "timeout"
    if isinstance(exc, InterruptedError):
        return "interrupted"
    return "runtime_error"


def _journal_tool(agent: Any, call: _ToolCall, failed: bool, **fields: Any) -> None:
    if failed:
        fields["error_kind"] = call.error_kind or "unknown"
    agent.journal("tool_error" if failed else "tool_result", tool=call.name, call_id=call.call_id, **fields)


def tool_end(agent: Any, call: _ToolCall, result: str, *, cancelled: bool = False,
             append_result: bool = True, **metadata: Any) -> str:
    structured = None
    if call.name in ("subagent", "subagent_jobs", "bash_jobs"):
        result, structured = _subagent.pair_result(result)
        if (call.name == "subagent" and call.prepared and len(call.prepared) == 1
                and not call.prepared[0].background):
            # * Display and replay see usage without adding telemetry to the provider tool result.
            metadata["usage"] = call.prepared[0].usage
            structured = dict(structured, usage=metadata["usage"])
        if call.name == "bash_jobs":
            # * Neither a wait deadline nor an inner command failure means the query itself failed.
            status = structured["status"]
            if status == "cancelled":
                call.error_kind = "interrupted"
            elif status == "error" and not call.error_kind:
                call.error_kind = "runtime_error"
        _journal_tool(agent, call, call.name == "bash_jobs" and call.error_kind is not None, result=structured)
    elif call.name == "timer":
        structured = json.loads(result)
    agent._repetition.record(call, result, structured)
    if append_result:
        item = agent.provider.tool_result(call.provider_id, result)
        if call.name == "bash_jobs" and structured.get("reason") not in ("followup", "timer"):
            agent.bash_jobs.stage(call.display_args.get("action"), structured, item)
        agent._insert_result(item)
    agent.observe("tool_end", name=call.name, args=call.display_args, result=result, call_id=call.call_id,
                  cancelled=cancelled, **metadata)
    return result


def insert_result(agent: Any, item: dict[str, Any], image: dict[str, Any] | None = None) -> None:
    # * Keep every result in the call group contiguous, even across mid-turn transcript edits.
    index = len(agent.items)
    if agent._first_image is not None:
        index = next((i for i in range(index - 1, -1, -1) if agent.items[i] is agent._first_image), index)
    if image is None:
        agent.items.insert(index, item)
    else:
        if agent._first_image is None:
            agent._first_image = image
        # * A single slice publishes the confirmation and its image together.
        agent.items[index:] = [item, *agent.items[index:], image]


def close_interrupted_calls(agent: Any) -> None:
    for call_id in agent.provider.open_calls(agent.items):
        agent._insert_result(agent.provider.tool_result(call_id, "[interrupted by the user before this finished]"))


def run_image_tool(agent: Any, call: _ToolCall, deps: ToolDependencies) -> None:
    error = call.error
    if _subagent.tools_disabled():
        error = "view_image: tools are disabled for this process; nothing was run"
        call.error_kind = "disabled"
    if not error:
        try:
            cwd = agent.cfg.get("workdir") or (os.getcwd() if os.name == "nt" else "/app")
            path = call.args["path"]
            limit = int(agent.cfg.get("image_max_bytes") or 4_000_000)
            data, metadata = _imagetool.read(Path(cwd) / path, limit)
            with _attachments.Delivery(agent) as delivery:
                parts, refs = delivery.prepare([data])
                caption = f"[harness] view_image {path}"
                image = agent.provider.user([{"type": "input_text", "text": caption}, *parts])
                result = _imagetool.summary(path, metadata)
                if refs:
                    metadata.update(attachments=refs, caption=caption)
                    result += _attachments.reference(refs[0])
                delivery.publish("tool_result", tool=call.name, ok=True, call_id=call.call_id, text=result,
                                 **metadata)
        except _attachments.UncertainDelivery as exc:
            # * The initiating user message was already delivered. It must not be returned to the composer.
            raise RuntimeError(str(exc)) from exc
        except (OSError, ValueError, TypeError, OverflowError) as exc:
            error = f"view_image: {exc}"
            call.error_kind = _runtime_error_kind(exc)
    if error:
        _journal_tool(agent, call, True, error=error[:3000])
        agent._tool_end(call, error, ok=False)
        return
    # * A fresh attachment receipt is not a new picture.
    call.outcome = deps.sha(data)
    agent._insert_result(agent.provider.tool_result(call.provider_id, result), image)
    _user_origins.tool_image(agent.meta["user_origins"], image, agent.provider.name)
    agent._tool_end(call, result, append_result=False, ok=True)


def run_history_tool(agent: Any, call: _ToolCall) -> None:
    error = call.error
    if not agent.history_enabled:
        error = "session_history is disabled"
        call.error_kind = "disabled"
    parts = []
    if not error:
        try:
            result, parts = _session_history.run(agent.h, call.args, journal_lock=agent._journal_lock)
            response = json.dumps({"status": "ok", **result}, ensure_ascii=False, separators=(",", ":"))
            response.encode("utf-8")
        except _session_history.HistoryError as exc:
            error = str(exc)
            call.error_kind = "runtime_error"
        except (OSError, ValueError, TypeError, RecursionError, OverflowError) as exc:
            error = "session history is damaged or unavailable"
            call.error_kind = _runtime_error_kind(exc)
    image = None
    binding = {}
    if error:
        receipt = {"status": "error", "error": error[:500]}
        response = json.dumps(receipt, ensure_ascii=False)
    else:
        receipt = {"status": "ok", "count": len(result["messages"]), "images": len(parts)}
        unavailable = result.get("unavailable", 0) + sum(
            1 for row in result["messages"] if row.get("unavailable") or row.get("images_unavailable"))
        if unavailable:
            receipt["unavailable"] = unavailable
        if parts:
            # * The native caption associates this delivery with its own tool result even for repeated reads.
            anchor, reference = call.args["msg_id"], uuid.uuid4().hex
            caption = _attachments.replay_caption(anchor, reference)
            image = agent.provider.user([{"type": "input_text", "text": caption}, *parts])
            binding = {"msg_id": reference, "anchor": anchor}
    # * Keep a receipt in the journal. Indexing the lookup's text again would replay stale copies recursively.
    details = {"ok": not error, "summary": json.dumps(receipt, ensure_ascii=False), **receipt}
    _journal_tool(agent, call, bool(error), **binding, **details)
    agent._insert_result(agent.provider.tool_result(call.provider_id, response), image)
    if image is not None:
        _user_origins.tool_image(agent.meta["user_origins"], image, agent.provider.name)
    agent._tool_end(call, response, append_result=False, **details)


def _write_changes(path: Path, args: dict[str, Any]) -> bool:
    """A successful overwrite reports bytes written even when the existing contents are identical."""
    if args.get("mode") == "append":
        return bool(args["content"])
    try:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode):
            return False
        data = args["content"].encode("utf-8")
        if info.st_size != len(data):
            return True
        with path.open("rb") as source:
            return source.read(len(data) + 1) != data
    except OSError:
        # * Missing or unreadable files do not prove progress. The committed result identifies new files.
        return False


def run_file_tool(agent: Any, call: _ToolCall, deps: ToolDependencies) -> BaseException | None:
    started = time.monotonic()
    stop = None
    error = call.error
    reading = call.name in _filetools.READ_NAMES
    if call.name not in agent.file_tool_names:
        if _subagent.tools_disabled():
            reason = "tools are disabled for this process"
        elif agent.subagent_read_only and not reading:
            reason = "write and edit file tools are disabled in a read_only subagent"
        else:
            reason = "file reading tools are disabled" if reading else "file tools are disabled"
        error = f"{call.name}: {reason}; nothing was run"
        call.error_kind = "disabled"
    try:
        limit = int(agent.cfg.get("tool_output_max_chars") or 40000)
    except (ValueError, TypeError, OverflowError) as exc:
        limit = 0
        if not error:
            error = f"{call.name}: {exc}"
            call.error_kind = _filetools.error_kind(exc)
    if not error:
        try:
            cwd = Path(agent.cfg.get("workdir") or (os.getcwd() if os.name == "nt" else "/app"))
            if reading:
                result = _fileread.run(call.name, call.args, cwd, agent._check_cancel, limit)
            else:
                # * Only writes can change a pending snapshot or a concurrent workspace audit.
                gate = agent.tools_gate
                while gate is not None and not gate.wait(0.2):
                    agent._check_cancel()
                agent._check_cancel()
                path = cwd / call.args["path"]
                with agent.subagent_activity(path):
                    changed = call.name == "write_file" and _write_changes(path, call.args)
                    details = _filetools.run(call.name, call.args, cwd, agent._check_cancel,
                                             written=lambda path, data: _context_updates.written(agent, path, data))
                    if changed or details.get("created") or details["diff"]:
                        agent._repetition.reset()
        except (deps.cancelled, KeyboardInterrupt) as exc:
            error, stop = f"{call.name}: interrupted", exc
            call.error_kind = "interrupted"
        except (ValueError, OSError, RuntimeError, TypeError, OverflowError) as exc:
            error = f"{call.name}: {exc}"
            call.error_kind = _filetools.error_kind(exc)
    if reading:
        if error:
            result = error[:min(limit, 3000) if limit > 0 else 3000]
        status = "cancelled" if stop is not None else "error" if error else "ok"
        fields = {"error": result} if error else {"text": result}
        _journal_tool(agent, call, bool(error), status=status, **fields,
                      duration_s=round(time.monotonic() - started, 3))
        agent._tool_end(call, result, cancelled=stop is not None, ok=not error, status=status)
        return stop
    if error:
        details = dict(path=call.display_args.get("path", ""), added=0, removed=0, diff="", summary=error,
                       status="cancelled" if stop is not None else "error", error=error)
    elif details["diff"] and 0 < limit < len(details["summary"]) + 1 + len(details["diff"]):
        # * Keep the summary visible, even when the configured limit is shorter than the path.
        limit = max(1, limit - len(details["summary"]) - 1)
        output = agent.out_dir / f"edit-{uuid.uuid4().hex}.txt"
        try:
            with agent.subagent_jobs.workspace.artifact(output):
                _atomicfile.write_bytes(output, (details["summary"] + "\n" + details["diff"]).encode("utf-8"))
        except OSError:
            # * The edit has already committed. A logging failure must not invite a retry.
            details["summary"] += " (could not save full diff)"
            details["diff"] = deps.truncate_middle(details["diff"], limit, None)
        else:
            details["diff"] = deps.truncate_middle(details["diff"], limit, str(output))
    result = details["summary"] + ("\n" + details["diff"] if details["diff"] else "")
    journal = {**details, **_filetools.payload_sizes(call.name, call.args)}
    _journal_tool(agent, call, bool(error), duration_s=round(time.monotonic() - started, 3), **journal)
    agent._tool_end(call, result, cancelled=stop is not None, **details)
    return stop


def checkpoint_end(agent: Any, call: _ToolCall, details: dict[str, Any], *,
                   append_result: bool = True, **sizes: int | None) -> None:
    ok = details["status"] != "error"
    if ok and call.args.get("action", "compact") == "compact":
        # * Compaction can remove different numbers of notes on each pass without advancing the task.
        call.outcome = "compact"
    logged = details.pop("journal_summary", details["summary"])
    journal = {**details, "summary": logged, **sizes}
    _journal_tool(agent, call, not ok, ok=ok, **journal)
    agent._tool_end(call, details["summary"], append_result=append_result, ok=ok, **details)


def run_checkpoint_tool(agent: Any, call: _ToolCall, deps: ToolDependencies) -> _Checkpoint | None:
    error = call.error
    if _subagent.tools_disabled() or not agent.cfg["checkpoint_tool"]["enabled"]:
        error = "checkpoint is disabled"
        call.error_kind = "disabled"
    elif agent.edited_pending and not error and call.args.get("action", "compact") == "compact":
        error = "the API must accept the pending transcript edit before checkpointing"
        call.error_kind = "runtime_error"
    if not error:
        try:
            if call.args.get("action", "compact") == "compact":
                return _Checkpoint(call, block_edit=False)
            owned = agent._foreground_owner == threading.get_ident()
            with contextlib.nullcontext() if owned else agent._session_lock():
                saved = _checkpoint_store.edit(agent.h, call.args)
        except (OSError, ValueError, RecursionError, deps.session_busy) as exc:
            error = str(exc)
            call.error_kind = _runtime_error_kind(exc)
        else:
            agent._checkpoint_end(call, _checkpointtool.receipt(**saved))
            return _Checkpoint(call, block_edit=True)
    agent._checkpoint_end(call, _checkpointtool.receipt(error=error))
    return None


def turn_notes(agent: Any) -> None:
    agent.flush_notes()
    if agent.cfg.get("status_line", True):
        agent.append_note(agent.status_line())


@dataclass
class _Draft:
    raw: bytes
    items: list[dict[str, Any]]
    prefix_size: int
    origins: dict[str, Any]
    manual: list[dict[str, Any]]
    hints: list[dict[str, Any]]
    memory: dict[str, Any]
    changes: _checkpoint_summaries.Proposal
    details: dict[str, Any]
    estimate: int
    tokens: int


def _prepare_checkpoint(agent: Any, call: _ToolCall, before: int, deps: ToolDependencies,
                        reply: list[dict[str, Any]] | None) -> _Draft:
    """Build a closed candidate without publishing items, proofs, receipts or memory changes."""
    provider = agent.provider.name
    origins = agent.meta["user_origins"]
    if call.args.get("refresh_context") and any(e.get("ambiguous_context") for e in origins["entries"]):
        raise ValueError("cannot verify the initial context boundary of this legacy request")
    memory = _checkpoint_store.read(agent.h)
    # * Ordinary replies already belong to the live tail, including interleaved WebSocket steering.
    items = agent.items if reply is None else [*agent.items, *reply]
    history = items[:before]
    pending_from = None
    if reply is not None:
        pending_from = before
        while pending_from and history[pending_from - 1].get("role") in ("user", "developer", "system"):
            pending_from -= 1
    with agent._journal_lock:
        matched, protected, continuations = _user_origins.protected(
            origins, items, provider, agent.log_dir / "journal.jsonl")
        images = _attachments.CheckpointImages.collect(agent, history, matched, protected)
        replays = _attachments.folded_replays(agent, history, protected.union(images.manual),
                                               call.args.get("fold_users", []))
        summary = _rolling.locate(items, origins, provider, agent.log_dir / "journal.jsonl")
    updates = _context_updates.notices(origins, items, protected)
    previous = _checkpointtool.bound_replies(history, agent.meta.get("checkpoint_replies"))
    continuations = continuations.union(updates, images.views, images.manual, images.labels)
    selected = _checkpointtool.build_prefix(
        history, call.args.get("keep_recent_turns", 0),
        complete=origins["complete"], originals=protected, continuations=continuations,
        boundaries=frozenset(previous["starts"]) if previous else frozenset(),
        images=images, summary_index=summary.index if summary else None, pending_from=pending_from)
    for index in replays:
        selected.pop(index, None)
    tail = items[before:]
    _checkpointtool.validate_pairs([*tail, agent.provider.tool_result(call.provider_id, "")])
    if (call.args.keys() & {"summarize", "fold_users"}
            and deps.sha((agent.h / "transcript.json").read_bytes()) != agent.transcript_sha):
        raise ValueError("checkpoint aborted because a manual edit to transcript.json took priority")
    changes = _checkpoint_summaries.prepare(agent, call.args, memory, history, selected, matched)
    changed_images = images.users.keys() | images.views.keys() | images.manual.keys()
    updated = {i for i, item in selected.items() if item is not history[i] and i in changed_images}
    selected.update(enumerate(tail, before))
    draft = _user_origins.subset(origins, items, provider, set(selected), keep_missing=True, matched=matched)
    rewritten, context_receipt = _context_updates.compact(agent, call.args, selected, matched, draft, updates)
    kept = list(selected.values())
    prefix_size = sum(i < before for i in selected)
    if "rolling_summary" in origins and (not summary or summary.index in selected):
        draft["rolling_summary"] = origins["rolling_summary"]
    for index in updated | changes.folded | rewritten:
        if index in matched:
            state = "folded_ref" if index in changes.folded else None
            _user_origins.transition(draft, matched[index], selected[index], provider, state=state)
    if updated or changes.folded or rewritten or updates:
        retained = {j: matched[i] for j, i in enumerate(selected) if i in matched}
        _user_origins.rebind_copies(draft, kept, provider, retained)
    details = _checkpointtool.receipt(len(items) - len(kept), blocks=memory["blocks"], **changes.receipt(),
                                      **context_receipt, **({"updated_images": len(updated)} if updated else {}))
    hints = _checkpointtool.reply_hints(history, selected, continuations, previous)
    kept.append(agent.provider.tool_result(call.provider_id, details["summary"]))

    def note(text: str) -> None:
        kept.append(agent.provider.note(text))
        _user_origins.note(draft, text)

    if agent.notes:
        note("\n".join(agent.notes))
    estimate = _compaction.estimate_context(agent, kept)
    note(agent._compact_anchor_text(estimate))
    _checkpointtool.validate_pairs(kept)
    if (len(draft["entries"]) != len(origins["entries"])
            or len(_user_origins.positions(draft, kept, provider)) != len(origins["entries"])):
        raise ValueError("checkpoint would lose original user messages")
    manual = _manual_images.project(kept, provider, _manual_images.positions(
        agent.meta.get("manual_images", []), items, provider))
    meta = dict(agent.meta, user_origins=draft, manual_images=manual)
    tokens = _compaction.estimate_context(agent, agent._request_items(kept, meta))
    raw = (agent.h / "transcript.json").read_bytes()
    if deps.sha(raw) != agent.transcript_sha or agent.edited_pending:
        raise ValueError("checkpoint aborted because a concurrent manual edit to transcript.json took priority")
    return _Draft(raw, kept, prefix_size, draft, manual, hints, memory, changes, details, estimate, tokens)


def apply_cliff(agent: Any, response: dict[str, Any], threshold: int, deps: ToolDependencies) -> bool:
    """Validate the provider-decoded call without executing any other tool or appending a rejected proposal."""
    if (not agent.checkpoint_enabled or response.get("status") != "completed" or response.get("refusal") is not None
            or response.get("stop_reason") == "refusal" or response.get("_steered")):
        return False
    try:
        reply, calls, _ = agent.provider.digest(response, bool(agent.cfg.get("keep_reasoning_items", True)))
        if len(calls) != 1 or calls[0].get("name") != "checkpoint":
            return False
        # * A preface before a valid native or DSML call is not an answer to the user. Keep the pair and reasoning.
        if agent.provider.name == "openai-chat":
            msg = reply[0]
            if (msg.get("role") != "assistant" or msg.get("refusal")
                    or msg["tool_calls"][0].get("type", "function") != "function"):
                return False
            reply = [dict(msg, content="")]
        else:
            for item in reply:
                if item.get("type") in ("function_call", "reasoning"):
                    continue
                if (item.get("type") != "message" or item.get("role") != "assistant"
                        or any(p.get("type") != "output_text" for p in item.get("content") or [])):
                    return False
            reply = [item for item in reply if item.get("type") != "message"]
        call = agent._read_tool_call(1, calls[0])
        if call.error or call.args.keys() != {"action", "summary"} or call.args["action"] != "compact":
            return False
    except (KeyError, IndexError, AttributeError, ValueError, TypeError, RecursionError):
        # * Malformed provider envelopes are not authority to execute tools or store an assistant reply.
        return False
    return apply_checkpoint(agent, _Checkpoint(call, False), len(agent.items), deps,
                            reply=reply, threshold=threshold)


def apply_checkpoint(agent: Any, plan: _Checkpoint, before: int, deps: ToolDependencies, *,
                     reply: list[dict[str, Any]] | None = None, threshold: int | None = None) -> bool:
    """Only an accepted emergency candidate can become a visible tool exchange."""
    try:
        draft = _prepare_checkpoint(agent, plan.call, before, deps, reply)
        if draft.details["status"] == "noop":
            if reply is None:
                agent._checkpoint_end(plan.call, draft.details)
            return False
        if threshold is not None:
            original_size = _compaction.estimate_context(agent, agent._request_items())
            if draft.tokens >= min(original_size, threshold):
                return False
        cards_changed = draft.changes.cards != draft.memory.get("cards", [])
        agent._check_cancel()
        agent.bash_jobs.confirm_before_conversion()
        if (reply is not None or draft.changes.folded and not cards_changed) and (
                _checkpoint_store.read(agent.h) != draft.memory):
            raise ValueError("checkpoint memory changed during compaction")
        if not agent._last_good.exists():
            deps.write_json(agent._last_good, {"items": agent.items[:before]})
        agent._check_cancel()
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        if reply is None:
            plan.call.error_kind = _runtime_error_kind(exc)
            agent._checkpoint_end(plan.call, _checkpointtool.receipt(error=str(exc)))
        return False
    if reply is not None:
        agent._tool_start(plan.call)
        agent._check_cancel()
    agent.keepalive.invalidate()
    original, notes, estimate = agent.items, agent.notes, agent.context_est
    old_length, old_sha = agent.saved_len, agent.transcript_sha
    old_hints = agent.meta.get("checkpoint_replies")
    notice = agent.meta.get("context_notice")
    usage = agent.meta.pop("compaction_usage", None)
    agent.items, agent.notes, agent.context_est = draft.items, [], draft.estimate
    agent.edited_pending = True
    agent._snapshot_origins()
    agent.meta["user_origins"] = draft.origins
    try:
        if draft.hints:
            agent.meta["checkpoint_replies"] = draft.hints
        else:
            agent.meta.pop("checkpoint_replies", None)
        _manual_images.install(agent.meta, draft.manual)
        _cliff.reset_notice(agent, draft.tokens)
        agent.save_transcript(good=False, checkpoint=True)
        if cards_changed:
            _checkpoint_store.stage_cards(agent.h, agent.meta, draft.memory, draft.changes.cards, draft.changes.jobs)
        agent._save_checkpoint_meta()
    except (OSError, ValueError, RecursionError) as exc:
        # * A failed atomic replacement must not leak the draft into a later ordinary save.
        agent.items, agent.notes, agent.context_est = original, notes, estimate
        agent.edited_pending = agent.meta["transcript_edit_pending"] = False
        agent._restore_origins()
        if old_hints is None:
            agent.meta.pop("checkpoint_replies", None)
        else:
            agent.meta["checkpoint_replies"] = old_hints
        if cards_changed and agent.transcript_sha != old_sha:
            agent._discard_card_backup()
        if usage is not None:
            agent.meta["compaction_usage"] = usage
        if notice is None:
            agent.meta.pop("context_notice", None)
        else:
            agent.meta["context_notice"] = notice
        if agent.transcript_sha != old_sha:
            # * Metadata failed after publication. Restore only our own revision, never a newer manual edit.
            path = agent.h / "transcript.json"
            if deps.sha(path.read_bytes()) == agent.transcript_sha:
                _atomicfile.write_bytes(path, draft.raw)
            agent.saved_len, agent.saved_bytes = old_length, len(draft.raw)
            agent.meta["transcript_sha"] = agent.transcript_sha = old_sha
        plan.call.error_kind = _runtime_error_kind(exc)
        agent._checkpoint_end(plan.call, _checkpointtool.receipt(error=str(exc)), append_result=reply is None)
        return False
    agent._main_usage = None
    agent.request_ends = []
    agent.trace.edit(agent.meta["turn"], "checkpoint", original[:before], draft.items[:draft.prefix_size])
    sizes = agent._checkpoint_sizes(original, before, draft.prefix_size)
    agent._checkpoint_end(plan.call, draft.details, append_result=False, **sizes)
    return True


def run_todo_tool(agent: Any, call: _ToolCall, deps: ToolDependencies) -> None:
    error = call.error
    if not agent.todo_enabled:
        error = "todo is disabled"
        call.error_kind = "disabled"
    if not error:
        try:
            owned = agent._foreground_owner == threading.get_ident()
            with contextlib.nullcontext() if owned else agent._session_lock():
                todos = _todotool.run(agent.h, call.args)
        except (OSError, ValueError, deps.session_busy) as exc:
            error = f"todo: {exc}"
            call.error_kind = _runtime_error_kind(exc)
    if error:
        receipt = {"status": "error", "error": error[:3000]}
        result = receipt
    else:
        receipt = {"status": "ok", "count": len(todos)}
        if call.args["action"] in ("read", "list"):
            result = {**receipt, "todos": todos}
        else:
            # * A subsequent tool in the same reply must not warm the old plan's prefix.
            agent.keepalive.invalidate()
            agent.meta["todos_preserved"] = False
            agent._refresh_todo_prompt(committed=todos, publish=True)
            result = receipt
    details = {"ok": not error, "summary": json.dumps(receipt, ensure_ascii=False), **receipt}
    response = json.dumps(result, ensure_ascii=False)
    _journal_tool(agent, call, bool(error), text=response, **details)
    agent._tool_end(call, response, **details)


def run_tool(agent: Any, call: _ToolCall, deps: ToolDependencies) -> BaseException | _Checkpoint | None:
    agent._tool_start(call)
    policy_blocked = not _tool_allowed(call.name)
    if policy_blocked:
        call.error = f"{call.name}: tool is not allowed by allowed_tools policy; nothing was run"
        call.error_kind = "disabled"
    elif call.name == "session_history":
        run_history_tool(agent, call)
        return None
    elif call.name == "todo":
        agent._run_todo_tool(call)
        return None
    elif call.name == "checkpoint":
        return agent._run_checkpoint_tool(call)
    elif call.name == "view_image":
        agent._run_image_tool(call)
        return None
    elif call.name in _filetools.ALL_NAMES:
        return agent._run_file_tool(call)
    result = error = call.error
    stop = None
    if not policy_blocked and result is None:
        warming = None
        try:
            if _subagent.tools_disabled() and call.name not in ("subagent", "subagent_jobs"):
                result = error = f"{call.name}: tools are disabled for this process; nothing was run"
                call.error_kind = "disabled"
            elif call.name == agent.command_tool:
                warming = agent.keepalive.start_tools()
                try:
                    agent._shell_call.current = call
                    result = agent.tool_bash(call.args, call.number)
                finally:
                    agent._shell_call.current = None
            elif call.name == "subagent":
                if (call.args.get("background") is True
                        and not _route_policy.tool_allowed(_route_policy.env_allowed_tools(), "subagent_jobs")):
                    result = error = "subagent: background requires subagent_jobs which is not allowed by policy"
                    call.error_kind = "invalid_args"
                else:
                    if not call.args.get("background"):
                        warming = agent.keepalive.start_tools()
                    if call.prepared is None:
                        call.prepared = _subagent.prepare(agent, call.args)
                    result = _subagent.run(agent, call.args, call.call_id, deps.cancelled, prepared=call.prepared)
            elif call.name == "subagent_jobs":
                if call.args["action"] == "wait" and call.args.get("timeout_s") != 0:
                    warming = agent.keepalive.start_tools()
                result = agent.subagent_jobs.tool(call.args)
                if agent._cancel.is_set():
                    stop = deps.cancelled()
            elif call.name == "timer":
                if not agent.timer_enabled:
                    call.error_kind = "disabled"
                    raise ValueError("timer is disabled for this session")
                if call.args["action"] == "wait" and call.args.get("timeout_s") != 0:
                    warming = agent.keepalive.start_tools()
                owned = agent._foreground_owner == threading.get_ident()
                with contextlib.nullcontext() if owned else agent._session_lock():
                    result = agent.timers.tool(call.args)
                if agent._cancel.is_set():
                    stop = deps.cancelled()
            elif call.name == "bash_jobs":
                if not agent.cfg["bash_jobs"]["enabled"]:
                    result = error = "bash_jobs is disabled for this session"
                    call.error_kind = "disabled"
                else:
                    if call.args["action"] == "wait" and call.args.get("timeout_s") != 0:
                        warming = agent.keepalive.start_tools()
                    result = agent.bash_jobs.tool(call.args, defer=True)
                    if agent._cancel.is_set():
                        stop = deps.cancelled()
            else:
                result = error = f"unknown tool {call.name}"
                call.error_kind = "unknown_tool"
        except _subagent.Interrupted as exc:
            result, stop = exc.result, exc.stop
        except (deps.cancelled, KeyboardInterrupt):
            # A shell stop stays an open call. A synthetic result would replay as finished and hide crash repair.
            raise
        except Exception as exc:
            result = error = f"{call.name}: the tool call failed ({exc.__class__.__name__}: {exc})"
            call.error_kind = call.error_kind or _runtime_error_kind(exc)
        finally:
            agent.keepalive.stop_tools(warming)
    if call.name == "timer":
        if error is not None:
            result = json.dumps({"status": "error", "reason": str(error)[:3000]})
        _journal_tool(agent, call, error is not None, result=json.loads(result))
    elif error is not None and call.name == "bash_jobs":
        result = json.dumps({"status": "error", "reason": str(error)[:3000]}, ensure_ascii=False)
    elif error is not None and call.name not in ("subagent", "subagent_jobs"):
        _journal_tool(agent, call, True, error=error[:3000])
    agent._tool_end(call, result, cancelled=stop is not None)
    return stop


def run_subagent_wave(agent: Any, wave: list[_ToolCall], deps: ToolDependencies) -> BaseException | None:
    for call in wave:
        agent._tool_start(call)
    requests = [(call.call_id, call.args, call.prepared) for call in wave if call.prepared is not None]
    assert len(requests) == len(wave)
    results: dict[int, str] = {}

    def publish(index: int, result: str, cancelled: bool) -> None:
        results[index] = agent._tool_end(wave[index], result, cancelled=cancelled, append_result=False)

    warming = agent.keepalive.start_tools()
    try:
        stop = agent.subagent_jobs.foreground(requests, publish)
    finally:
        agent.keepalive.stop_tools(warming)
    # * Live ends can arrive in completion order. Provider tool results follow the request order.
    for i, call in enumerate(wave):
        agent._insert_result(agent.provider.tool_result(call.provider_id, results[i]))
    return stop


def run_tools(agent: Any, calls: list[dict[str, Any]], deps: ToolDependencies) -> _Checkpoint | None:
    try:
        with agent.timers.batch():
            return agent._run_tool_series(calls)
    except (deps.cancelled, KeyboardInterrupt):
        if agent._first_image is not None:
            agent.load_transcript_if_edited(when="mid-turn")
            agent._close_interrupted_calls()
            agent.flush_notes()
            agent.save_transcript()
            agent.save_meta()
        raise
    except BaseException:
        if agent._first_image is not None:
            agent.load_transcript_if_edited(when="mid-turn")
            agent.save_transcript(good=False)
            agent.save_meta()
        raise
    finally:
        agent._first_image = None


def run_tool_series(agent: Any, calls: list[dict[str, Any]], deps: ToolDependencies) -> _Checkpoint | None:
    # * Reject the whole response before any command or parallel wave can start, even if checkpoint comes last.
    # * The normal error paths still pair every provider call with a result.
    mixed_checkpoint = len(calls) > 1 and any(call.get("name") == "checkpoint" for call in calls)
    cursor = 0
    barrier = -1
    rejected: _ToolCall | None = None
    while cursor < len(calls):
        agent._check_cancel()
        first = rejected or agent._read_tool_call(cursor + 1, calls[cursor])
        rejected = None
        if mixed_checkpoint:
            first.error = _checkpointtool.SOLO_ERROR
            first.error_kind = "invalid_args"
        cursor += 1
        wave = [first]
        if first.number - 1 != barrier and agent._parallel_subagent(first):
            while cursor < len(calls):
                next_call = agent._read_tool_call(cursor + 1, calls[cursor])
                if not agent._parallel_subagent(next_call):
                    barrier = cursor
                    # * A failed lookahead must not retry the checkpoint selection against a newer revision.
                    if next_call.prepared and next_call.args.get("include_checkpoints"):
                        rejected = next_call
                    break
                wave.append(next_call)
                cursor += 1
        if len(wave) == 1:
            stop = agent._run_tool(first)
            if isinstance(stop, _Checkpoint):
                return stop
        else:
            stop = agent._run_subagent_wave(wave)
        if stop is not None:
            if agent._first_image is not None:
                raise stop
            agent.load_transcript_if_edited(when="mid-turn")
            agent.flush_notes()
            agent.save_transcript()
            agent.save_meta()
            raise stop
    return None
