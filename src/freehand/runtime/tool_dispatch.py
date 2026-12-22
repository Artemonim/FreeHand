"""Tool call parsing, execution and result accounting for the runtime's Agent host."""
from __future__ import annotations

import contextlib
import json
import os
import threading
import uuid
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

try:
    from . import atomicfile as _atomicfile
    from . import bash_jobs as _bash_jobs
    from . import checkpointtool as _checkpointtool
    from . import compaction as _compaction
    from . import filetools as _filetools
    from . import imagetool as _imagetool
    from . import subagent as _subagent
    from . import todotool as _todotool
except ImportError:
    import atomicfile as _atomicfile
    import bash_jobs as _bash_jobs
    import checkpointtool as _checkpointtool
    import compaction as _compaction
    import filetools as _filetools
    import imagetool as _imagetool
    import subagent as _subagent
    import todotool as _todotool


@dataclass(frozen=True)
class ToolDependencies:
    """Runtime helpers owned by the Agent facade and used by tool dispatch."""

    cancelled: type[Exception]
    session_busy: type[Exception]
    invalid_arguments: Callable[..., str | None]
    truncate_middle: Callable[[str, int, str | None], str]
    image_part: Callable[[bytes], dict[str, Any] | None]
    sha: Callable[[bytes], str]
    write_json: Callable[..., bytes]
    user_digest: Callable[[dict[str, Any], str | None], str]
    user_counts: Callable[[list[dict[str, Any]], str | None], Counter]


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


def read_tool_call(agent: Any, number: int, call: dict[str, Any], deps: ToolDependencies) -> _ToolCall:
    name = call.get("name")
    try:
        args = json.loads(call.get("arguments") or "{}",
                          object_pairs_hook=_todotool.unique_fields if name == "todo" else None)
    except (ValueError, TypeError, RecursionError) as exc:
        args, error = {}, f"{name}: arguments are not valid JSON ({exc})"
    else:
        needs_model = _subagent.model_required(agent) if name == "subagent" else True
        error = call.get("invalid") or deps.invalid_arguments(
            name, args, subagent_model_required=needs_model,
            background_capable=agent.cfg["bash_jobs"]["enabled"])
    parsed = _ToolCall(number, call.get("call_id"), name, args, error)
    if name == agent.command_tool and error is None and not _subagent.tools_disabled():
        parsed.job = agent._plan_bash(args)
    return parsed


def parallel_subagent(agent: Any, call: _ToolCall) -> bool:
    if (call.name != "subagent" or call.error or call.args.get("background")
            or call.args.get("execution") != "parallel"):
        return False
    agent._check_cancel()
    call.prepared = _subagent.prepare(agent, call.args)
    return not call.prepared[0].reason


def tool_start(agent: Any, call: _ToolCall) -> None:
    agent.meta["tool_calls"] += 1
    args = call.display_args
    logged = args if call.name in (*_filetools.NAMES, "view_image", "checkpoint", "todo") else call.args
    agent.journal("tool_call", tool=call.name, args=json.dumps(logged, ensure_ascii=False), call_id=call.call_id)
    output = None
    if call.name == agent.command_tool and call.error is None:
        output = str(call.job.log_path if call.job else agent.out_path(call.number))
    agent.observe("tool_start", name=call.name, args=args, output=output, call_id=call.call_id)


def tool_end(agent: Any, call: _ToolCall, result: str, *, cancelled: bool = False,
             append_result: bool = True, **metadata: Any) -> str:
    if call.name in ("subagent", "subagent_jobs", "bash_jobs"):
        result, structured = _subagent.pair_result(result)
        if (call.name == "subagent" and call.prepared and len(call.prepared) == 1
                and not call.prepared[0].background):
            # * Display and replay see usage without adding telemetry to the provider tool result.
            metadata["usage"] = call.prepared[0].usage
            structured = dict(structured, usage=metadata["usage"])
        agent.journal("tool_result", tool=call.name, result=structured, call_id=call.call_id)
    if append_result:
        item = agent.provider.tool_result(call.provider_id, result)
        if call.name == "bash_jobs":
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
    if not error:
        try:
            cwd = agent.cfg.get("workdir") or (os.getcwd() if os.name == "nt" else "/app")
            path = call.args["path"]
            limit = int(agent.cfg.get("image_max_bytes") or 4_000_000)
            data, metadata = _imagetool.read(Path(cwd) / path, limit)
            part = deps.image_part(data)
            if part is None:
                raise ValueError("unsupported image format")
            image = agent.provider.user([{"type": "input_text", "text": f"[harness] view_image {path}"}, part])
            result = _imagetool.summary(path, metadata)
        except (OSError, ValueError, TypeError, OverflowError) as exc:
            error = f"view_image: {exc}"
    if error:
        agent.journal("tool_error", tool=call.name, error=error[:3000], call_id=call.call_id)
        agent._tool_end(call, error, ok=False)
        return
    agent._insert_result(agent.provider.tool_result(call.provider_id, result), image)
    agent.journal("tool_result", tool=call.name, ok=True, call_id=call.call_id, **metadata)
    agent._tool_end(call, result, append_result=False, ok=True)


def run_file_tool(agent: Any, call: _ToolCall, deps: ToolDependencies) -> BaseException | None:
    stop = None
    error = call.error
    if _subagent.tools_disabled():
        error = f"{call.name}: tools are disabled for this process; nothing was run"
    elif not agent.cfg["file_tools"]["enabled"]:
        error = f"{call.name}: file tools are disabled; nothing was run"
    if not error:
        try:
            limit = int(agent.cfg.get("tool_output_max_chars") or 40000)
            gate = agent.tools_gate
            while gate is not None and not gate.wait(0.2):
                agent._check_cancel()
            agent._check_cancel()
            cwd = agent.cfg.get("workdir") or (os.getcwd() if os.name == "nt" else "/app")
            with agent.subagent_activity(Path(cwd) / call.args["path"]):
                details = _filetools.run(call.name, call.args, Path(cwd), agent._check_cancel)
        except (deps.cancelled, KeyboardInterrupt) as exc:
            error, stop = f"{call.name}: interrupted", exc
        except (ValueError, OSError, RuntimeError, TypeError, OverflowError) as exc:
            error = f"{call.name}: {exc}"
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
    agent.journal("tool_error" if error else "tool_result", tool=call.name, call_id=call.call_id, **details)
    agent._tool_end(call, result, cancelled=stop is not None, **details)
    return stop


def checkpoint_end(agent: Any, call: _ToolCall, details: dict[str, Any], *, append_result: bool = True) -> None:
    ok = details["status"] != "error"
    agent.journal("tool_result" if ok else "tool_error", tool=call.name, call_id=call.call_id, ok=ok, **details)
    agent._tool_end(call, details["summary"], append_result=append_result, ok=ok, **details)


def run_checkpoint_tool(agent: Any, call: _ToolCall, deps: ToolDependencies) -> _Checkpoint | None:
    error = call.error
    if _subagent.tools_disabled() or not agent.cfg["checkpoint_tool"]["enabled"]:
        error = "checkpoint is disabled"
    elif agent.edited_pending:
        error = "the API must accept the pending transcript edit before checkpointing"
    if not error:
        try:
            provider = agent.provider.name
            origins = agent.meta["user_origins"]
            needed = Counter(origins["digests"])
            # * A steered user message can already be registered while still in the unsaved tail.
            if needed - deps.user_counts(agent.items, provider):
                raise ValueError("original user messages are missing or changed")
            prefix = _checkpointtool.build_prefix(
                agent.items[:agent.saved_len], call.args.get("keep_recent_turns", 0),
                complete=origins["complete"],
                is_original=lambda item: deps.user_digest(item, provider) in needed)
            tail = agent.items[agent.saved_len:]
            _checkpointtool.validate_pairs([*tail, agent.provider.tool_result(call.provider_id, "")])
            if needed - deps.user_counts(prefix + tail, provider):
                raise ValueError("checkpoint would lose original user messages")
            return _Checkpoint(call, prefix)
        except (ValueError, TypeError, RecursionError) as exc:
            error = str(exc)
    agent._checkpoint_end(call, _checkpointtool.receipt(error=error))
    return None


def turn_notes(agent: Any, *, checkpoint: bool = False) -> None:
    agent.flush_notes()
    if checkpoint:
        agent.context_est = _compaction.context_tokens(agent)
    if agent.cfg.get("status_line", True):
        agent.append_note(agent.status_line())


def apply_checkpoint(agent: Any, plan: _Checkpoint, deps: ToolDependencies) -> bool:
    """Publish the shorter history and the current pair together, or leave the saved prefix intact."""
    before = agent.saved_len
    removed = before - len(plan.prefix)
    try:
        # * Check the actual bytes before replacement. The normal edit loader adopts a competing edit on failure.
        raw = (agent.h / "transcript.json").read_bytes()
        if deps.sha(raw) != agent.transcript_sha or agent.edited_pending:
            raise ValueError("checkpoint aborted because a concurrent manual edit to transcript.json took priority")
        if removed:
            agent.bash_jobs.confirm_before_conversion()
            if not agent._last_good.exists():
                deps.write_json(agent._last_good, {"items": agent.items[:before]})
    except (OSError, ValueError, RecursionError) as exc:
        agent._checkpoint_end(plan.call, _checkpointtool.receipt(error=str(exc)))
        return False
    details = _checkpointtool.receipt(removed)
    if not removed:
        agent._checkpoint_end(plan.call, details)
        return False
    agent.keepalive.invalidate()
    original, notes, estimate = agent.items, agent.notes, agent.context_est
    agent.items = plan.prefix + original[before:]
    agent._insert_result(agent.provider.tool_result(plan.call.provider_id, details["summary"]))
    agent.edited_pending = True
    agent._snapshot_origins()
    try:
        agent._turn_notes(checkpoint=True)
        agent.save_transcript(good=False, checkpoint=True)
    except (OSError, ValueError, RecursionError) as exc:
        # * A failed atomic replacement must not leak the draft into a later ordinary save.
        agent.items, agent.notes, agent.context_est = original, notes, estimate
        agent.edited_pending = agent.meta["transcript_edit_pending"] = False
        agent.meta.pop("rollback_user_origins", None)
        agent._checkpoint_end(plan.call, _checkpointtool.receipt(error=str(exc)))
        return False
    agent.request_ends = []
    agent.meta.pop("compaction_usage", None)
    agent.save_meta()
    agent.trace.edit(agent.meta["turn"], "checkpoint", original[:before], plan.prefix)
    agent._checkpoint_end(plan.call, details, append_result=False)
    return True


def run_todo_tool(agent: Any, call: _ToolCall, deps: ToolDependencies) -> None:
    error = call.error if agent.todo_enabled else "todo is disabled"
    if not error:
        try:
            owned = agent._foreground_owner == threading.get_ident()
            with contextlib.nullcontext() if owned else agent._session_lock():
                todos = _todotool.run(agent.h, call.args)
        except (OSError, ValueError, deps.session_busy) as exc:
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
            agent.keepalive.invalidate()
            agent.meta["todos_preserved"] = False
            agent._refresh_todo_prompt(committed=todos, publish=True)
            result = receipt
    details = {"ok": not error, "summary": json.dumps(receipt, ensure_ascii=False), **receipt}
    agent.journal("tool_error" if error else "tool_result", tool=call.name, call_id=call.call_id, **details)
    agent._tool_end(call, json.dumps(result, ensure_ascii=False), **details)


def run_tool(agent: Any, call: _ToolCall, deps: ToolDependencies) -> BaseException | _Checkpoint | None:
    agent._tool_start(call)
    if call.name == "todo":
        agent._run_todo_tool(call)
        return None
    if call.name == "checkpoint":
        return agent._run_checkpoint_tool(call)
    if call.name == "view_image":
        agent._run_image_tool(call)
        return None
    if call.name in _filetools.NAMES:
        return agent._run_file_tool(call)
    result = error = call.error
    stop = None
    if result is None:
        warming = None
        try:
            if _subagent.tools_disabled() and call.name not in ("subagent", "subagent_jobs"):
                result = error = f"{call.name}: tools are disabled for this process; nothing was run"
            elif call.name == agent.command_tool:
                warming = agent.keepalive.start_tools()
                try:
                    agent._shell_call.current = call
                    result = agent.tool_bash(call.args, call.number)
                finally:
                    agent._shell_call.current = None
            elif call.name == "subagent":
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
            elif call.name == "bash_jobs":
                if not agent.cfg["bash_jobs"]["enabled"]:
                    result = error = "bash_jobs is disabled for this session"
                else:
                    if call.args["action"] == "wait" and call.args.get("timeout_s") != 0:
                        warming = agent.keepalive.start_tools()
                    result = agent.bash_jobs.tool(call.args, defer=True)
                    if agent._cancel.is_set():
                        stop = deps.cancelled()
            else:
                result = error = f"unknown tool {call.name}"
        except _subagent.Interrupted as exc:
            result, stop = exc.result, exc.stop
        except (deps.cancelled, KeyboardInterrupt):
            # A shell stop stays an open call. A synthetic result would replay as finished and hide crash repair.
            raise
        except Exception as exc:
            result = error = f"{call.name}: the tool call failed ({exc.__class__.__name__}: {exc})"
        finally:
            agent.keepalive.stop_tools(warming)
    if error is not None and call.name == "bash_jobs":
        result = json.dumps({"status": "error", "reason": str(error)[:3000]}, ensure_ascii=False)
    elif error is not None and call.name not in ("subagent", "subagent_jobs"):
        agent.journal("tool_error", tool=call.name, error=error[:3000], call_id=call.call_id)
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
    cursor = 0
    barrier = -1
    while cursor < len(calls):
        agent._check_cancel()
        first = agent._read_tool_call(cursor + 1, calls[cursor])
        if first.name == "checkpoint" and len(calls) != 1:
            first.error = "invoke checkpoint alone, without any other tool calls in the same response"
        cursor += 1
        wave = [first]
        if first.number - 1 != barrier and agent._parallel_subagent(first):
            while cursor < len(calls):
                next_call = agent._read_tool_call(cursor + 1, calls[cursor])
                if not agent._parallel_subagent(next_call):
                    barrier = cursor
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
